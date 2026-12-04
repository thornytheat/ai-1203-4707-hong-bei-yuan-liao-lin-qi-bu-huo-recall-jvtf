"""M8 调拨清单规划与回执裁定服务。

输入是 M6 融合后的排序候选（``CandidateChoice``）与批次实存快照，
输出库房可照单拣货的 ``TransferReceipt``。核心裁决规则：

1. 按召回排序逐行贪心分配，跨批次可拆量；任何写入都由
   ``TransferAllocationStore`` 在 ``BEGIN IMMEDIATE`` 事务内复核容量。
2. 同一缺口单 ``(order_id, demand_digest)`` 已存在当前回执时直接回放，
   并发首写由 SQLite 守卫表兜底，重试绝不重复占货。
3. 争抢同一批次时：
   - 持有方回执已 ``PICKING/PICKED`` -> 批次数量冻结，裁定 ``KEEP_ORIGINAL``；
   - 持有方 ``ISSUED`` 且存在可行替代批、而竞争单除该批外无法满足需求
     -> 裁定 ``SWITCH_BATCH``：持有方原子换批、旧回执作废并指向新回执，
        争议批释放给竞争单；
   - 其余情形（持有方无替代 / 竞争单自身有替代 / 双方均无出路）
     -> ``KEEP_ORIGINAL`` 或 ``NO_FEASIBLE_RESOLUTION``，由调用方按冲突处理。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Callable, Mapping, Sequence

from .allocation_store import TransferAllocationStore
from .dto import (
    ZERO_QTY,
    AdjudicationDecision,
    AllocationError,
    AllocationErrorCode,
    AllocationOutcome,
    AllocationRequest,
    BatchStock,
    CandidateChoice,
    ContentionPolicy,
    LineDemand,
    OrderAlreadyAllocatedError,
    PickLine,
    ReceiptStatus,
    SwitchMove,
    TransferReceipt,
    AlternativeConsideration,
    VerdictKind,
    canonical_json,
    new_allocation_id,
    new_receipt_id,
    now_iso,
    quantize_qty,
    qty_to_text,
    sha256_text,
)

POLICY_VERSION = "transfer-allocation-v1"

#: 裁定原因码（写入裁定记录与事件，便于审计与库房提示）。
REASON_HOLDER_PICK_LOCKED = "HOLDER_PICK_LOCKED"
REASON_HOLDER_NO_ALTERNATIVE = "HOLDER_NO_FEASIBLE_ALTERNATIVE"
REASON_INCOMING_HAS_ALTERNATIVE = "INCOMING_HAS_ALTERNATIVE"
REASON_SUBSTITUTABLE_SWITCH = "SUBSTITUTABLE_HOLDER_SWITCHES_TO_ALTERNATIVE"
REASON_MANUAL_SWITCH = "MANUAL_OPERATOR_BATCH_SWITCH"
REASON_NO_CONTESTATION = "NO_ACTIVE_HOLDER_ON_BATCH"


@dataclass(frozen=True, slots=True)
class AllocationPolicy:
    contention_policy: ContentionPolicy = ContentionPolicy.ADJUDICATE
    max_resolution_rounds: int = 4
    strict_full_coverage: bool = True

    def policy_hash(self) -> str:
        payload = {
            "version": POLICY_VERSION,
            "contention_policy": self.contention_policy.value,
            "max_resolution_rounds": int(self.max_resolution_rounds),
            "strict_full_coverage": bool(self.strict_full_coverage),
            "greedy_order": "candidate_rank_asc_then_batch",
            "pick_sequence": "fefo_shelf_hours_asc_then_batch",
            "adjudication": "holder_issued_and_switchable_and_incoming_indispensable",
        }
        return sha256_text(canonical_json(payload))[:16]


@dataclass(frozen=True, slots=True)
class _Segment:
    line_no: int
    candidate: CandidateChoice
    qty: Decimal
    unit: str


@dataclass(frozen=True, slots=True)
class _UnmetLine:
    line: LineDemand
    remaining: Decimal


StockProvider = Mapping[str, BatchStock] | Callable[[], Mapping[str, BatchStock]]


class TransferAllocationService:
    def __init__(
        self,
        store: TransferAllocationStore,
        stock_provider: StockProvider,
        *,
        policy: AllocationPolicy | None = None,
    ) -> None:
        self.store = store
        self._stock_provider = stock_provider
        self.policy = policy or AllocationPolicy()
        self.policy_hash = self.policy.policy_hash()

    # ------------------------------------------------------------------ 库存

    def stock_map(self) -> Mapping[str, BatchStock]:
        if callable(self._stock_provider):
            return dict(self._stock_provider())
        return dict(self._stock_provider)

    # ------------------------------------------------------------------ 规划

    @staticmethod
    def _validate_against_catalog(
        request: AllocationRequest, stock: Mapping[str, BatchStock]
    ) -> None:
        """候选与实存目录的一致性预检。

        * 合格候选必须存在于当前实存目录，否则是快照不一致（UNKNOWN_BATCH）；
        * 候选声明单位必须与批次主数据单位一致，否则是量纲契约破坏。

        注意：召回排序可能混入跨量纲候选（如质量需求行里出现体积批次），
        那属于规划期按 ``line.unit`` 过滤的正常情形，不在此硬拒。
        """
        for line in request.lines:
            for cand in line.candidates:
                if not cand.eligible:
                    continue
                stock_item = stock.get(cand.batch_id)
                if stock_item is None:
                    raise AllocationError(
                        AllocationErrorCode.UNKNOWN_BATCH,
                        f"Ranked candidate batch {cand.batch_id} is absent from the stock catalog",
                        details={"batch_id": cand.batch_id, "line_no": line.line_no},
                        http_status=400,
                    )
                if (
                    cand.unit
                    and stock_item.unit
                    and cand.unit != stock_item.unit
                ):
                    raise AllocationError(
                        AllocationErrorCode.ALLOCATION_UNIT_MISMATCH,
                        f"Candidate {cand.batch_id} declares unit {cand.unit} but stock "
                        f"master unit is {stock_item.unit}",
                        details={
                            "batch_id": cand.batch_id,
                            "candidate_unit": cand.unit,
                            "stock_unit": stock_item.unit,
                            "line_no": line.line_no,
                        },
                        http_status=400,
                    )

    @staticmethod
    def _eligible_choices(line: LineDemand) -> list[CandidateChoice]:
        choices = [c for c in line.candidates if c.eligible]
        return sorted(
            choices,
            key=lambda c: (c.rank if c.rank and c.rank > 0 else 10**9, c.batch_id),
        )

    def _plan_quantity(
        self,
        line: LineDemand,
        need: Decimal,
        *,
        exclude_batches: frozenset[str] | set[str],
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> tuple[list[_Segment], Decimal]:
        """按排序贪心把 ``need`` 分配到候选批次，返回分段与未满足余量。"""
        remaining = quantize_qty(need)
        segments: list[_Segment] = []
        for cand in self._eligible_choices(line):
            if remaining <= ZERO_QTY:
                break
            if cand.batch_id in exclude_batches:
                continue
            if cand.unit and line.unit and cand.unit != line.unit:
                continue
            stock_item = stock.get(cand.batch_id)
            if stock_item is None:
                continue
            if stock_item.unit and cand.unit and stock_item.unit != stock_item.unit:
                continue
            free = stock_item.available_qty - occupancy.get(cand.batch_id, ZERO_QTY)
            if free <= ZERO_QTY:
                continue
            take = min(remaining, free)
            segments.append(_Segment(line.line_no, cand, take, line.unit))
            remaining -= take
        return segments, remaining

    def _plan_request(
        self,
        request: AllocationRequest,
        *,
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> tuple[list[_Segment], list[_UnmetLine]]:
        segments: list[_Segment] = []
        unmet: list[_UnmetLine] = []
        # 同一回执内多行可能抢同一批次：把本单已规划分段累计进有效占用，
        # 保证规划阶段就满足“本单各行合计 + 外部占用 <= 实存”。
        effective_occupancy: dict[str, Decimal] = dict(occupancy)
        for line in sorted(request.lines, key=lambda item: item.line_no):
            line_segments, remaining = self._plan_quantity(
                line,
                line.quantity,
                exclude_batches=frozenset(),
                stock=stock,
                occupancy=effective_occupancy,
            )
            segments.extend(line_segments)
            for seg in line_segments:
                effective_occupancy[seg.candidate.batch_id] = (
                    effective_occupancy.get(seg.candidate.batch_id, ZERO_QTY) + seg.qty
                )
            if remaining > ZERO_QTY:
                unmet.append(_UnmetLine(line=line, remaining=remaining))
        return segments, unmet

    def _build_receipt(
        self,
        request: AllocationRequest,
        segments: Sequence[_Segment],
        *,
        version: int,
        supersedes_receipt_id: str = "",
        adjudication: AdjudicationDecision | None = None,
    ) -> TransferReceipt:
        receipt_id = new_receipt_id()
        ts = now_iso()
        stock = self.stock_map()
        drafts: list[PickLine] = []
        for seg in segments:
            cand = seg.candidate
            stock_item = stock.get(cand.batch_id)
            drafts.append(
                PickLine(
                    allocation_id=new_allocation_id(),
                    receipt_id=receipt_id,
                    line_no=seg.line_no,
                    pick_seq=0,
                    sku_id=cand.sku_id or (stock_item.sku_id if stock_item else ""),
                    batch_id=cand.batch_id,
                    name=cand.name or (stock_item.name if stock_item else cand.batch_id),
                    unit=seg.unit or cand.unit or (stock_item.unit if stock_item else ""),
                    qty=seg.qty,
                    rank=cand.rank,
                    score=cand.score,
                    remaining_shelf_hours=(
                        cand.remaining_shelf_hours
                        or (stock_item.remaining_shelf_hours if stock_item else 0)
                    ),
                    storage_zone=cand.storage_zone or (stock_item.storage_zone if stock_item else ""),
                    state="RESERVED",
                )
            )
        ordered = sorted(
            drafts,
            key=lambda pl: (pl.remaining_shelf_hours, pl.storage_zone, pl.batch_id, pl.line_no),
        )
        final_lines = tuple(
            _replace_pick_seq(line, seq) for seq, line in enumerate(ordered, start=1)
        )
        return TransferReceipt(
            receipt_id=receipt_id,
            order_id=request.order_id,
            store_id=request.store_id,
            demand_digest=request.demand_digest,
            receipt_version=version,
            status=ReceiptStatus.ISSUED.value,
            created_at=ts,
            updated_at=ts,
            lines=final_lines,
            idempotency_key=request.idempotency_key,
            source_dispatch_id=request.source_dispatch_id,
            blacklist_revision=request.blacklist_revision,
            policy_hash=request.policy_hash or self.policy_hash,
            supersedes_receipt_id=supersedes_receipt_id,
            adjudication=adjudication,
        )

    # ------------------------------------------------------------------ 签发

    def allocate(
        self,
        request: AllocationRequest,
        *,
        contention_policy: ContentionPolicy | str | None = None,
    ) -> AllocationOutcome:
        policy = self.policy.contention_policy
        if contention_policy is not None:
            policy = (
                contention_policy
                if isinstance(contention_policy, ContentionPolicy)
                else ContentionPolicy(str(contention_policy))
            )

        # 幂等快路径：同一缺口单重试直接回放当前回执，不触碰占用。
        current = self.store.find_current(request.order_id, request.demand_digest)
        if current is not None and current.status != ReceiptStatus.CANCELLED.value:
            return AllocationOutcome(receipt=current, replayed=True)
        if request.idempotency_key:
            by_key = self.store.find_by_idempotency_key(request.idempotency_key)
            if by_key is not None and by_key.status != ReceiptStatus.CANCELLED.value:
                return AllocationOutcome(receipt=by_key, replayed=True)

        last_verdict: AdjudicationDecision | None = None
        last_report: dict[str, object] = {}
        max_attempts = self.policy.max_resolution_rounds + 2

        initial_stock = self.stock_map()
        self._validate_against_catalog(request, initial_stock)

        for attempt in range(1, max_attempts + 1):
            stock = self.stock_map()
            occupancy = self.store.active_occupancy_map()
            segments, unmet = self._plan_request(request, stock=stock, occupancy=occupancy)

            if not unmet:
                receipt = self._build_receipt(request, segments, version=1)
                try:
                    saved = self.store.create_receipt(
                        receipt=receipt, request=request, stock=stock
                    )
                except OrderAlreadyAllocatedError:
                    current = self.store.find_current(request.order_id, request.demand_digest)
                    if current is not None:
                        return AllocationOutcome(receipt=current, replayed=True)
                    last_report = {"idempotent_guard": "guard exists without active pointer"}
                    continue
                except AllocationError as exc:
                    if exc.error_code is AllocationErrorCode.INSUFFICIENT_STOCK:
                        # 并发事务在规划后抢走了容量：用最新占用重排。
                        last_report = {"reason": "concurrent_capacity_change", **exc.details}
                        continue
                    raise
                return AllocationOutcome(
                    receipt=saved,
                    replayed=False,
                    adjudication=last_verdict,
                    contention_report=last_report,
                )

            # 存在未满足量：进入争抢裁定。
            shortfall_report = self._shortfall_report(request, unmet, stock, occupancy)
            if policy is ContentionPolicy.REJECT:
                raise self._conflict_error(request, unmet, shortfall_report)

            verdict = self._resolve_contention(
                request, unmet, stock, occupancy
            )
            if verdict is None:
                raise self._conflict_error(
                    request, unmet, {**shortfall_report, "resolution": "no_active_holder"}
                )
            last_verdict = verdict
            last_report = {"verdict": verdict.to_dict(), **shortfall_report}
            if verdict.verdict == VerdictKind.SWITCH_BATCH.value:
                # 换批已原子提交，带着最新占用重新规划竞争单。
                continue
            # KEEP_ORIGINAL / NO_FEASIBLE_RESOLUTION：裁定保留，竞争单失败。
            raise self._conflict_error(
                request,
                unmet,
                {**shortfall_report, "verdict": verdict.to_dict()},
                verdict=verdict,
            )

        raise AllocationError(
            AllocationErrorCode.ADJUDICATION_BLOCKED,
            f"Allocation for order {request.order_id} did not converge after {max_attempts} rounds",
            details={"last_report": last_report},
            http_status=409,
        )

    # ------------------------------------------------------------------ 裁定

    def _shortfall_report(
        self,
        request: AllocationRequest,
        unmet: Sequence[_UnmetLine],
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> dict[str, object]:
        lines_report = []
        for um in unmet:
            candidates_report = []
            for cand in self._eligible_choices(um.line):
                item = stock.get(cand.batch_id)
                available = item.available_qty if item is not None else ZERO_QTY
                occupied = occupancy.get(cand.batch_id, ZERO_QTY)
                candidates_report.append(
                    {
                        "batch_id": cand.batch_id,
                        "rank": cand.rank,
                        "available_qty": qty_to_text(available),
                        "occupied_qty": qty_to_text(occupied),
                        "free_qty": qty_to_text(max(ZERO_QTY, available - occupied)),
                        "known_stock": item is not None,
                    }
                )
            lines_report.append(
                {
                    "line_no": um.line.line_no,
                    "query_text": um.line.query_text,
                    "unmet_qty": qty_to_text(um.remaining),
                    "unit": um.line.unit,
                    "candidates": candidates_report,
                }
            )
        return {"order_id": request.order_id, "shortfalls": lines_report}

    def _resolve_contention(
        self,
        request: AllocationRequest,
        unmet: Sequence[_UnmetLine],
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> AdjudicationDecision | None:
        """遍历未满足行的候选争议批，尝试找到可执行的换批裁定。"""
        first_keep: AdjudicationDecision | None = None
        for um in unmet:
            line = um.line
            for cand in self._eligible_choices(line):
                contested = cand.batch_id
                holders = self.store.holders_on_batch(contested)
                active_holders = [
                    h for h in holders if h.receipt_status in (
                        ReceiptStatus.ISSUED.value,
                        ReceiptStatus.PICKING.value,
                        ReceiptStatus.PICKED.value,
                    )
                ]
                if not active_holders:
                    continue  # 纯实存不足，没有可裁定的持有回执

                switchable = [
                    h for h in active_holders
                    if h.receipt_status == ReceiptStatus.ISSUED.value
                ]
                locked = [
                    h for h in active_holders
                    if h.receipt_status in (
                        ReceiptStatus.PICKING.value, ReceiptStatus.PICKED.value
                    )
                ]

                # 竞争单脱离该争议批后是否仍能满足？能 -> 无需动持有方。
                _segs, incoming_remaining = self._plan_quantity(
                    line,
                    line.quantity,
                    exclude_batches=frozenset({contested}),
                    stock=stock,
                    occupancy=occupancy,
                )
                incoming_needs_batch = incoming_remaining > ZERO_QTY

                if locked and not switchable:
                    verdict = self._keep_verdict(
                        contested=contested,
                        holder=locked[0],
                        incoming_order_id=request.order_id,
                        incoming_line_no=line.line_no,
                        reason_code=REASON_HOLDER_PICK_LOCKED,
                        explanation=(
                            f"批次 {contested} 的持有回执 {locked[0].receipt_id} "
                            f"已进入 {locked[0].receipt_status}，库房开始拣货后批次与数量冻结，"
                            f"裁定原回执保留，竞争单 {request.order_id} 不得转用该批。"
                        ),
                        stock=stock,
                        occupancy=occupancy,
                        holder_receipt=None,
                    )
                    if first_keep is None:
                        first_keep = verdict
                    continue

                for holder in switchable:
                    holder_receipt = self.store.get_receipt(holder.receipt_id)
                    holder_request = self.store.get_request(holder.receipt_id)
                    if holder_receipt is None or holder_request is None:
                        continue
                    switch_plan = self._build_switch_plan(
                        holder_receipt, holder_request, contested, stock, occupancy
                    )
                    if switch_plan is None:
                        verdict = self._keep_verdict(
                            contested=contested,
                            holder=holder,
                            incoming_order_id=request.order_id,
                            incoming_line_no=line.line_no,
                            reason_code=REASON_HOLDER_NO_ALTERNATIVE,
                            explanation=(
                                f"持有方 {holder.order_id} 的回执 {holder.receipt_id} "
                                f"在批次 {contested} 上的占用无可行替代批次（单位/容量/禁配约束），"
                                f"裁定原回执保留。"
                            ),
                            stock=stock,
                            occupancy=occupancy,
                            holder_receipt=holder_receipt,
                        )
                        if first_keep is None:
                            first_keep = verdict
                        continue

                    if not incoming_needs_batch:
                        verdict = self._keep_verdict(
                            contested=contested,
                            holder=holder,
                            incoming_order_id=request.order_id,
                            incoming_line_no=line.line_no,
                            reason_code=REASON_INCOMING_HAS_ALTERNATIVE,
                            explanation=(
                                f"竞争单 {request.order_id} 脱离批次 {contested} 后仍有可行来源，"
                                f"按先到先得保留持有方回执 {holder.receipt_id}，竞争单改走其替代候选。"
                            ),
                            stock=stock,
                            occupancy=occupancy,
                            holder_receipt=holder_receipt,
                        )
                        if first_keep is None:
                            first_keep = verdict
                        continue

                    # 关键裁定：持有方可换批且竞争单只能靠该批 -> 执行 SWITCH。
                    verdict, _new_receipt = self._execute_switch(
                        holder_receipt=holder_receipt,
                        holder_request=holder_request,
                        contested=contested,
                        switch_plan=switch_plan,
                        reason_code=REASON_SUBSTITUTABLE_SWITCH,
                        explanation=(
                            f"订单 {holder.order_id} 的回执 {holder.receipt_id} 已签发但库房尚未拣货，"
                            f"其在批次 {contested}（临期/唯一争议货源）上的 {qty_to_text(holder.qty)} "
                            f"可改配至 {self._describe_targets(switch_plan)} 且不影响开工；"
                            f"竞争单 {request.order_id} 除 {contested} 外无可行批次。"
                            f"为避免可替代单占死唯一货源，裁定原回执 {holder.receipt_id} 作废、"
                            f"换批签发新回执，并将 {contested} 释放给竞争单。"
                        ),
                        incoming_order_id=request.order_id,
                        incoming_line_no=line.line_no,
                        operator=request.operator,
                    )
                    return verdict

        return first_keep

    def _build_switch_plan(
        self,
        holder_receipt: TransferReceipt,
        holder_request: AllocationRequest,
        contested: str,
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> dict[int, list[_Segment]] | None:
        """为持有回执在争议批上的每个行段寻找等量替代分配；任一一行无法覆盖则 None。"""
        x_lines = [
            line
            for line in holder_receipt.lines
            if line.batch_id == contested and line.state == "RESERVED"
        ]
        if not x_lines:
            return None
        groups: dict[int, list[PickLine]] = {}
        for line in x_lines:
            groups.setdefault(line.line_no, []).append(line)

        plan: dict[int, list[_Segment]] = {}
        for line_no, group_lines in groups.items():
            need = sum((line.qty for line in group_lines), ZERO_QTY)
            orig_line = next(
                (ln for ln in holder_request.lines if ln.line_no == line_no), None
            )
            if orig_line is None:
                return None
            segments, remaining = self._plan_quantity(
                orig_line,
                need,
                exclude_batches=frozenset({contested}),
                stock=stock,
                occupancy=occupancy,
            )
            if remaining > ZERO_QTY:
                return None
            plan[line_no] = segments
        return plan

    def _alternatives_scan(
        self,
        holder_request: AllocationRequest,
        contested: str,
        need_by_line: Mapping[int, Decimal],
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
    ) -> tuple[AlternativeConsideration, ...]:
        seen: set[str] = set()
        result: list[AlternativeConsideration] = []
        for line in sorted(holder_request.lines, key=lambda item: item.line_no):
            if line.line_no not in need_by_line:
                continue
            need = need_by_line[line.line_no]
            for cand in self._eligible_choices(line):
                if cand.batch_id == contested or cand.batch_id in seen:
                    continue
                seen.add(cand.batch_id)
                stock_item = stock.get(cand.batch_id)
                if stock_item is None:
                    result.append(
                        AlternativeConsideration(cand.batch_id, False, "BATCH_NOT_IN_STOCK_CATALOG", ZERO_QTY)
                    )
                    continue
                free = stock_item.available_qty - occupancy.get(cand.batch_id, ZERO_QTY)
                unit_ok = (not cand.unit or not line.unit or cand.unit == line.unit) and (
                    not stock_item.unit or not line.unit or stock_item.unit == stock_item.unit
                )
                if not cand.eligible:
                    reason = f"CANDIDATE_INELIGIBLE:{cand.blocked_reason or 'FILTERED'}"
                    feasible = False
                elif not unit_ok:
                    reason = "UNIT_DIMENSION_MISMATCH"
                    feasible = False
                elif free < need:
                    reason = "INSUFFICIENT_FREE_CAPACITY"
                    feasible = False
                else:
                    reason = "FEASIBLE_ALTERNATIVE"
                    feasible = True
                result.append(
                    AlternativeConsideration(
                        cand.batch_id, feasible, reason, max(ZERO_QTY, free)
                    )
                )
        return tuple(result)

    def _execute_switch(
        self,
        *,
        holder_receipt: TransferReceipt,
        holder_request: AllocationRequest,
        contested: str,
        switch_plan: Mapping[int, list[_Segment]],
        reason_code: str,
        explanation: str,
        incoming_order_id: str,
        incoming_line_no: int,
        operator: str,
    ) -> tuple[AdjudicationDecision, TransferReceipt]:
        new_rid = new_receipt_id()
        now = now_iso()

        x_groups: dict[int, list[PickLine]] = {}
        for line in holder_receipt.lines:
            if line.batch_id == contested and line.state == "RESERVED":
                x_groups.setdefault(line.line_no, []).append(line)
        need_by_line = {
            line_no: sum((pl.qty for pl in pls), ZERO_QTY)
            for line_no, pls in x_groups.items()
        }
        stock = self.stock_map()
        occupancy = self.store.active_occupancy_map()
        alternatives = self._alternatives_scan(
            holder_request, contested, need_by_line, stock, occupancy
        )

        drafts: list[PickLine] = []
        moves: list[SwitchMove] = []

        # 保留原回执中不在争议批上的行（随新版本重新落账）。
        for pl in holder_receipt.lines:
            if pl.batch_id == contested or pl.state != "RESERVED":
                continue
            drafts.append(
                PickLine(
                    allocation_id=new_allocation_id(),
                    receipt_id=new_rid,
                    line_no=pl.line_no,
                    pick_seq=0,
                    sku_id=pl.sku_id,
                    batch_id=pl.batch_id,
                    name=pl.name,
                    unit=pl.unit,
                    qty=pl.qty,
                    rank=pl.rank,
                    score=pl.score,
                    remaining_shelf_hours=pl.remaining_shelf_hours,
                    storage_zone=pl.storage_zone,
                    state="RESERVED",
                )
            )

        # 争议批行替换为替代分段。
        for line_no in sorted(switch_plan):
            for seg in switch_plan[line_no]:
                cand = seg.candidate
                stock_item = stock.get(cand.batch_id)
                drafts.append(
                    PickLine(
                        allocation_id=new_allocation_id(),
                        receipt_id=new_rid,
                        line_no=line_no,
                        pick_seq=0,
                        sku_id=cand.sku_id or (stock_item.sku_id if stock_item else ""),
                        batch_id=cand.batch_id,
                        name=cand.name or (stock_item.name if stock_item else cand.batch_id),
                        unit=seg.unit or cand.unit or (stock_item.unit if stock_item else ""),
                        qty=seg.qty,
                        rank=cand.rank,
                        score=cand.score,
                        remaining_shelf_hours=(
                            cand.remaining_shelf_hours
                            or (stock_item.remaining_shelf_hours if stock_item else 0)
                        ),
                        storage_zone=cand.storage_zone or (stock_item.storage_zone if stock_item else ""),
                        state="RESERVED",
                    )
                )
                moves.append(
                    SwitchMove(
                        line_no=line_no,
                        from_batch_id=contested,
                        to_batch_id=cand.batch_id,
                        qty=seg.qty,
                    )
                )

        ordered = sorted(
            drafts,
            key=lambda pl: (pl.remaining_shelf_hours, pl.storage_zone, pl.batch_id, pl.line_no),
        )
        new_lines = tuple(_replace_pick_seq(line, seq) for seq, line in enumerate(ordered, start=1))

        verdict = AdjudicationDecision(
            verdict=VerdictKind.SWITCH_BATCH.value,
            reason_code=reason_code,
            explanation=explanation,
            contested_batch_id=contested,
            holder_receipt_id=holder_receipt.receipt_id,
            holder_order_id=holder_receipt.order_id,
            incoming_order_id=incoming_order_id,
            incoming_line_no=incoming_line_no,
            new_receipt_id=new_rid,
            moves=tuple(moves),
            alternatives=alternatives,
            decided_at=now,
        )
        new_receipt = TransferReceipt(
            receipt_id=new_rid,
            order_id=holder_receipt.order_id,
            store_id=holder_receipt.store_id,
            demand_digest=holder_receipt.demand_digest,
            receipt_version=holder_receipt.receipt_version + 1,
            status=ReceiptStatus.ISSUED.value,
            created_at=now,
            updated_at=now,
            lines=new_lines,
            idempotency_key=holder_receipt.idempotency_key,
            source_dispatch_id=holder_receipt.source_dispatch_id,
            blacklist_revision=holder_receipt.blacklist_revision,
            policy_hash=holder_receipt.policy_hash or self.policy_hash,
            supersedes_receipt_id=holder_receipt.receipt_id,
            adjudication=verdict,
        )
        saved = self.store.supersede_and_reissue(
            old_receipt_id=holder_receipt.receipt_id,
            new_receipt=new_receipt,
            new_request=holder_request,
            verdict=verdict,
            stock=stock,
        )
        return verdict, saved

    def _keep_verdict(
        self,
        *,
        contested: str,
        holder: object,
        incoming_order_id: str,
        incoming_line_no: int,
        reason_code: str,
        explanation: str,
        stock: Mapping[str, BatchStock],
        occupancy: Mapping[str, Decimal],
        holder_receipt: TransferReceipt | None,
    ) -> AdjudicationDecision:
        alternatives: tuple[AlternativeConsideration, ...] = ()
        if holder_receipt is not None:
            holder_request = self.store.get_request(holder_receipt.receipt_id)
            if holder_request is not None:
                need_by_line = {
                    line.line_no: sum(
                        (pl.qty for pl in holder_receipt.lines
                         if pl.batch_id == contested and pl.line_no == line.line_no),
                        ZERO_QTY,
                    )
                    for line in holder_request.lines
                    if any(
                        pl.batch_id == contested and pl.line_no == line.line_no
                        for pl in holder_receipt.lines
                    )
                }
                alternatives = self._alternatives_scan(
                    holder_request, contested, need_by_line, stock, occupancy
                )
        holder_id = getattr(holder, "receipt_id", "") or ""
        holder_order = getattr(holder, "order_id", "") or ""
        return AdjudicationDecision(
            verdict=VerdictKind.KEEP_ORIGINAL.value,
            reason_code=reason_code,
            explanation=explanation,
            contested_batch_id=contested,
            holder_receipt_id=holder_id,
            holder_order_id=holder_order,
            incoming_order_id=incoming_order_id,
            incoming_line_no=incoming_line_no,
            alternatives=alternatives,
        )

    @staticmethod
    def _describe_targets(switch_plan: Mapping[int, list[_Segment]]) -> str:
        targets: list[str] = []
        for segments in switch_plan.values():
            for seg in segments:
                token = f"{seg.candidate.batch_id}({qty_to_text(seg.qty)}{seg.unit})"
                if token not in targets:
                    targets.append(token)
        return "、".join(targets) or "无"

    def _conflict_error(
        self,
        request: AllocationRequest,
        unmet: Sequence[_UnmetLine],
        report: Mapping[str, object],
        *,
        verdict: AdjudicationDecision | None = None,
    ) -> AllocationError:
        details: dict[str, object] = dict(report)
        if verdict is not None:
            details["verdict"] = verdict.to_dict()
        codes = sorted({um.line.line_no for um in unmet})
        message = (
            f"Order {request.order_id} cannot be fully allocated: "
            f"{len(unmet)} line(s) short on batches {codes}; "
            "active occupancy would exceed stock or contention could not be resolved"
        )
        return AllocationError(
            AllocationErrorCode.BATCH_CONTENTION,
            message,
            details=details,
            http_status=409,
        )

    # ------------------------------------------------------------------ 人工裁定

    def adjudicate_receipt(
        self,
        receipt_id: str,
        *,
        batch_id: str = "",
        dry_run: bool = False,
        operator: str = "dispatcher",
    ) -> tuple[AdjudicationDecision, TransferReceipt | None]:
        """人工/接口触发的回执裁定：评估并（默认）执行换批切刀。

        ``dry_run=True`` 只返回裁定建议，不写库；执行时返回 ``(verdict, new_receipt)``。
        """
        receipt = self.store.get_receipt(receipt_id)
        if receipt is None:
            from .dto import ReceiptNotFoundError

            raise ReceiptNotFoundError(receipt_id)
        if receipt.status == ReceiptStatus.SUPERSEDED.value:
            from .dto import ReceiptSupersededError

            raise ReceiptSupersededError(
                receipt_id=receipt_id,
                current_receipt_id=receipt.superseded_by_receipt_id,
            )
        if receipt.status in (ReceiptStatus.PICKING.value, ReceiptStatus.PICKED.value):
            from .dto import PickAlreadyStartedError

            raise PickAlreadyStartedError(receipt_id=receipt_id, status=receipt.status)
        if receipt.status == ReceiptStatus.CANCELLED.value:
            raise AllocationError(
                AllocationErrorCode.INVALID_RECEIPT_STATE,
                f"Receipt {receipt_id} is cancelled",
                details={"receipt_id": receipt_id},
                http_status=409,
            )

        contested = batch_id or (receipt.lines[0].batch_id if receipt.lines else "")
        if not contested:
            raise AllocationError(
                AllocationErrorCode.INVALID_RECEIPT_STATE,
                f"Receipt {receipt_id} has no lines to adjudicate",
                http_status=409,
            )
        holder_request = self.store.get_request(receipt_id)
        if holder_request is None:
            raise AllocationError(
                AllocationErrorCode.ADJUDICATION_BLOCKED,
                f"Original request snapshot for receipt {receipt_id} is missing",
                http_status=500,
            )

        stock = self.stock_map()
        occupancy = self.store.active_occupancy_map()
        switch_plan = self._build_switch_plan(receipt, holder_request, contested, stock, occupancy)
        if switch_plan is None:
            verdict = self._keep_verdict(
                contested=contested,
                holder=_HolderView(receipt.receipt_id, receipt.order_id, Decimal("0")),
                incoming_order_id=f"MANUAL:{operator}",
                incoming_line_no=0,
                reason_code=REASON_HOLDER_NO_ALTERNATIVE,
                explanation=(
                    f"人工裁定：回执 {receipt_id} 在批次 {contested} 上无可行替代批次，"
                    "保留原回执。"
                ),
                stock=stock,
                occupancy=occupancy,
                holder_receipt=receipt,
            )
            return verdict, None

        if dry_run:
            need_by_line = {
                line_no: sum(
                    (pl.qty for pl in receipt.lines if pl.batch_id == contested and pl.line_no == line_no),
                    ZERO_QTY,
                )
                for line_no in switch_plan
            }
            alternatives = self._alternatives_scan(
                holder_request, contested, need_by_line, stock, occupancy
            )
            moves = tuple(
                SwitchMove(line_no=ln, from_batch_id=contested, to_batch_id=seg.candidate.batch_id, qty=seg.qty)
                for ln, segs in switch_plan.items() for seg in segs
            )
            verdict = AdjudicationDecision(
                verdict=VerdictKind.SWITCH_BATCH.value,
                reason_code=REASON_MANUAL_SWITCH,
                explanation=(
                    f"[dry-run] 回执 {receipt_id} 可从批次 {contested} 换批至 "
                    f"{self._describe_targets(switch_plan)}，建议签发新版本。"
                ),
                contested_batch_id=contested,
                holder_receipt_id=receipt.receipt_id,
                holder_order_id=receipt.order_id,
                incoming_order_id=f"MANUAL:{operator}",
                moves=moves,
                alternatives=alternatives,
            )
            return verdict, None

        verdict, new_receipt = self._execute_switch(
            holder_receipt=receipt,
            holder_request=holder_request,
            contested=contested,
            switch_plan=switch_plan,
            reason_code=REASON_MANUAL_SWITCH,
            explanation=(
                f"操作员 {operator} 人工裁定：回执 {receipt_id} 从批次 {contested} "
                f"换批至 {self._describe_targets(switch_plan)}；原回执作废，库房请按新回执拣货。"
            ),
            incoming_order_id=f"MANUAL:{operator}",
            incoming_line_no=0,
            operator=operator,
        )
        return verdict, new_receipt

    # ------------------------------------------------------------------ 生命周期/查询

    def start_picking(self, receipt_id: str, *, operator: str = "warehouse_picker") -> TransferReceipt:
        receipt, _changed = self.store.start_picking(receipt_id, operator=operator)
        return receipt

    def confirm_picked(self, receipt_id: str, *, operator: str = "warehouse_picker") -> TransferReceipt:
        receipt, _changed = self.store.confirm_picked(receipt_id, operator=operator)
        return receipt

    def cancel_receipt(
        self, receipt_id: str, *, operator: str = "dispatcher", reason: str = "manual_cancel"
    ) -> TransferReceipt:
        return self.store.cancel_receipt(receipt_id, operator=operator, reason=reason)

    def get_receipt(self, receipt_id: str) -> TransferReceipt | None:
        return self.store.get_receipt(receipt_id)

    def list_receipts(self, *, limit: int = 20, order_id: str = "") -> list[TransferReceipt]:
        return self.store.list_receipts(limit=limit, order_id=order_id)

    def occupancy_rows(self) -> list[object]:
        return self.store.occupancy_rows(self.stock_map())

    def events(self, receipt_id: str) -> list[dict[str, object]]:
        return self.store.list_events(receipt_id)


@dataclass(frozen=True, slots=True)
class _HolderView:
    receipt_id: str
    order_id: str
    qty: Decimal


def _replace_pick_seq(line: PickLine, pick_seq: int) -> PickLine:
    return replace(line, pick_seq=pick_seq)
