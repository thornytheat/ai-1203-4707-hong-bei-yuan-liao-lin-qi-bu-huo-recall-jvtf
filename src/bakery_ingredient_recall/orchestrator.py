from __future__ import annotations

import json
import os
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence

from bakery_ingredient_recall.bakery_demand_norm import (
    DemandParseError,
    DimensionMismatchError,
    RawShortageItem,
    normalize_shortage_order,
)
from bakery_ingredient_recall.basket_cooccur_net import (
    BasketCooccurEngine,
    CooccurConfig,
    CooccurGraphCycleError,
    validate_derivation_dag,
)
from bakery_ingredient_recall.coldchain_ban_gate import (
    BanEntry,
    BatchCandidate,
    ColdChainBanGate,
    StaleRevisionError,
    load_storage_policies,
)
from bakery_ingredient_recall.ingredient_bm25 import (
    Bm25Config,
    Bm25Document,
    IngredientBm25Index,
)
from bakery_ingredient_recall.recipe_vector_recall import (
    RecipeProfile,
    RecipeVectorConfig,
    RecipeVectorRetriever,
    online_softmax,
)
from bakery_ingredient_recall.restock_ledger import (
    DispatchReceipt,
    RestockLedgerStore,
    RestockPlanLine,
    SnapshotReceipt,
    verify_snapshot_file,
)
from bakery_ingredient_recall.shelf_life_fusion import (
    FusionConfig,
    ShelfLifeFusionEngine,
)
from bakery_ingredient_recall.storage import FactoryStateRepository


@dataclass(frozen=True, slots=True)
class ServicePaths:
    db_path: Path
    data_dir: Path
    config_dir: Path

    @classmethod
    def resolve(
        cls,
        *,
        db_path: str | Path | None = None,
        data_dir: str | Path | None = None,
        config_dir: str | Path | None = None,
    ) -> "ServicePaths":
        pkg_root = Path(__file__).resolve().parents[2]
        resolved_data = Path(
            data_dir or os.environ.get("BAKERY_RECALL_DATA_DIR") or (pkg_root / "sample_data")
        )
        resolved_cfg = Path(
            config_dir or os.environ.get("BAKERY_RECALL_CONFIG_DIR") or (pkg_root / "configs")
        )
        resolved_db = Path(
            db_path or os.environ.get("BAKERY_RECALL_DB") or (pkg_root / "data" / "restock_state.db")
        )
        return cls(db_path=resolved_db, data_dir=resolved_data, config_dir=resolved_cfg)


class BakeryRecallOrchestrator:
    def __init__(self, paths: ServicePaths) -> None:
        self.paths = paths
        self.repo = FactoryStateRepository(paths.db_path)
        self.ledger = RestockLedgerStore(paths.db_path)
        self._weights_cfg = self._read_json(paths.config_dir / "recall_weights.json")
        self._coldchain_cfg = self._read_json(paths.config_dir / "coldchain_rules.json")
        self._cooccur_engine: BasketCooccurEngine | None = None

    @staticmethod
    def _read_json(file_path: Path) -> dict[str, object]:
        if not file_path.exists():
            return {}
        return json.loads(file_path.read_text(encoding="utf-8"))

    def bootstrap(self, *, force: bool = False) -> dict[str, object]:
        state = self.repo.seed_from_files(
            master_path=self.paths.data_dir / "ingredient_master.json",
            blacklist_path=self.paths.data_dir / "coldchain_blacklist.json",
            cooccur_path=self.paths.data_dir / "cooccur_baskets.json",
            force=force,
        )
        rev, updated_by, updated_at, entries = self.repo.load_blacklist_state()
        gate = ColdChainBanGate(
            entries,
            revision=rev,
            updated_by=updated_by,
            zone_policies=load_storage_policies(self._coldchain_cfg),
        )
        self.ledger.record_blacklist_revision(
            revision=rev,
            updated_by=updated_by,
            updated_at=updated_at,
            blacklist_digest=gate.blacklist_digest(),
            entries=entries,
        )
        self._cooccur_engine = None
        return state

    def _ensure_seeded(self) -> None:
        if not self.repo.is_seeded():
            self.bootstrap(force=False)

    def _build_engines(
        self,
    ) -> tuple[
        list[BatchCandidate],
        IngredientBm25Index,
        RecipeVectorRetriever,
        BasketCooccurEngine,
        ColdChainBanGate,
        ShelfLifeFusionEngine,
    ]:
        self._ensure_seeded()
        master_records = self.repo.load_master_records()
        candidates = [BatchCandidate.from_master_record(rec) for rec in master_records]

        bm25_section = self._weights_cfg.get("bm25")
        bm25_cfg = Bm25Config(
            k1=float(bm25_section.get("k1", 1.4)) if isinstance(bm25_section, Mapping) else 1.4,
            b=float(bm25_section.get("b", 0.72)) if isinstance(bm25_section, Mapping) else 0.72,
            field_boosts=(
                dict(bm25_section.get("field_boosts", {}))
                if isinstance(bm25_section, Mapping) and bm25_section.get("field_boosts")
                else Bm25Config().field_boosts
            ),
        )
        bm25_index = IngredientBm25Index(
            [Bm25Document.from_master_record(rec) for rec in master_records],
            config=bm25_cfg,
        )

        vec_section = self._weights_cfg.get("vector")
        vec_cfg = RecipeVectorConfig(
            temperature=float(vec_section.get("temperature", 1.25)) if isinstance(vec_section, Mapping) else 1.25,
        )
        vector_retriever = RecipeVectorRetriever(
            [RecipeProfile.from_master_record(rec) for rec in master_records],
            config=vec_cfg,
        )

        co_section = self._weights_cfg.get("cooccur")
        co_cfg = CooccurConfig(
            min_support=int(co_section.get("min_support", 2)) if isinstance(co_section, Mapping) else 2,
            max_hops=int(co_section.get("max_hops", 2)) if isinstance(co_section, Mapping) else 2,
            hop_decay=float(co_section.get("hop_decay", 0.55)) if isinstance(co_section, Mapping) else 0.55,
            pmi_floor=float(co_section.get("pmi_floor", 0.05)) if isinstance(co_section, Mapping) else 0.05,
        )
        _, baskets, edges = self.repo.load_cooccur_dataset()
        if self._cooccur_engine is None:
            self._cooccur_engine = BasketCooccurEngine(baskets, edges, config=co_cfg)
        else:
            self._cooccur_engine.update_config(co_cfg)
            self._cooccur_engine.update_upstream(baskets, edges)

        rev, updated_by, _, entries = self.repo.load_blacklist_state()
        ban_gate = ColdChainBanGate(
            entries,
            revision=rev,
            updated_by=updated_by,
            zone_policies=load_storage_policies(self._coldchain_cfg),
        )

        fus_section = self._weights_cfg.get("fusion")
        fusion_cfg = FusionConfig(
            rrf_k=int(fus_section.get("rrf_k", 30)) if isinstance(fus_section, Mapping) else 30,
            channel_weights=(
                dict(fus_section.get("channel_weights", {}))
                if isinstance(fus_section, Mapping) and fus_section.get("channel_weights")
                else FusionConfig().channel_weights
            ),
            ips_eta=float(fus_section.get("ips_eta", 0.65)) if isinstance(fus_section, Mapping) else 0.65,
            ips_min_propensity=(
                float(fus_section.get("ips_min_propensity", 0.12))
                if isinstance(fus_section, Mapping)
                else 0.12
            ),
            quantile_blend=(
                float(fus_section.get("quantile_blend", 0.35))
                if isinstance(fus_section, Mapping)
                else 0.35
            ),
            fefo_urgency_weight=(
                float(fus_section.get("fefo_urgency_weight", 0.18))
                if isinstance(fus_section, Mapping)
                else 0.18
            ),
            fefo_window_hours=(
                int(fus_section.get("fefo_window_hours", 168))
                if isinstance(fus_section, Mapping)
                else 168
            ),
        )
        fusion_engine = ShelfLifeFusionEngine(fusion_cfg)
        return candidates, bm25_index, vector_retriever, self._cooccur_engine, ban_gate, fusion_engine

    def process_shortage_order(
        self,
        *,
        order_id: str,
        store_id: str,
        lines: Sequence[RawShortageItem | Mapping[str, object]],
        top_k: int = 5,
    ) -> dict[str, object]:
        demand_summary = normalize_shortage_order(order_id, store_id, lines)
        (
            candidates,
            bm25_index,
            vector_retriever,
            cooccur_engine,
            ban_gate,
            fusion_engine,
        ) = self._build_engines()

        plan_lines: list[RestockPlanLine] = []
        unique_blocked = {}
        latest_outcome = None

        for line in demand_summary.lines:
            bm25_res = bm25_index.search(line.normalized_query, top_k=12)
            seed_skus: list[str] = []
            if line.anchor_sku:
                seed_skus.append(line.anchor_sku)
            for hit in bm25_res.hits[:2]:
                if hit.sku_id not in seed_skus:
                    seed_skus.append(hit.sku_id)

            vec_hits = ()
            if line.target_vector:
                query_prof = RecipeProfile(
                    sku_id=f"{order_id}-L{line.line_no}",
                    batch_id="QUERY",
                    values=line.target_vector,
                )
                vec_outcome = vector_retriever.score_single(query_prof, top_k=12)
                vec_hits = vec_outcome.hits

            co_outcome = cooccur_engine.recall_companions(
                seed_skus,
                top_k=12,
                include_seeds=False,
            )

            fusion_res = fusion_engine.fuse(
                catalog_batches=candidates,
                ban_gate=ban_gate,
                bm25_hits=bm25_res.hits,
                vector_hits=vec_hits,
                cooccur_hits=co_outcome.hits,
                top_k=top_k,
            )
            latest_outcome = fusion_res
            for dec in fusion_res.blocked_batches:
                unique_blocked[dec.batch_id] = dec

            plan_lines.append(
                RestockPlanLine(
                    line_no=line.line_no,
                    query_text=line.normalized_query,
                    requested_display=line.quantity.display,
                    top_candidates=fusion_res.candidates,
                    blocked_count=len(fusion_res.blocked_batches),
                    status=fusion_res.status,
                )
            )

        assert latest_outcome is not None
        overall_status = (
            "OK"
            if any(pl.status == "OK" and pl.top_candidates for pl in plan_lines)
            else "EMPTY_RESTOCK_CANDIDATES"
        )
        receipt: DispatchReceipt = self.ledger.record_dispatch(
            order_id=order_id,
            store_id=store_id,
            demand_digest=demand_summary.demand_digest,
            blacklist_revision=latest_outcome.blacklist_revision,
            blacklist_digest=latest_outcome.blacklist_digest,
            batch_expiry_digest=latest_outcome.batch_expiry_digest,
            fusion_policy_hash=latest_outcome.policy_hash,
            status=overall_status,
            plan_lines=plan_lines,
            blocked_decisions=tuple(unique_blocked[k] for k in sorted(unique_blocked)),
        )
        return {
            "demand_summary": demand_summary.to_dict(),
            "dispatch_receipt": receipt.to_dict(),
            "cooccur_telemetry": cooccur_engine.telemetry().to_dict(),
        }

    def update_blacklist(
        self,
        *,
        expected_revision: int,
        add_entries: Sequence[Mapping[str, object]] = (),
        remove_batch_ids: Sequence[str] = (),
        updated_by: str = "dispatcher",
    ) -> dict[str, object]:
        self._ensure_seeded()
        parsed_entries = [BanEntry.from_mapping(item) for item in add_entries]
        new_rev, updated_at, active_entries = self.repo.update_blacklist_optimistic(
            expected_revision=expected_revision,
            add_entries=parsed_entries,
            remove_batch_ids=remove_batch_ids,
            updated_by=updated_by,
        )
        gate = ColdChainBanGate(
            active_entries,
            revision=new_rev,
            updated_by=updated_by,
            zone_policies=load_storage_policies(self._coldchain_cfg),
        )
        digest = gate.blacklist_digest()
        self.ledger.record_blacklist_revision(
            revision=new_rev,
            updated_by=updated_by,
            updated_at=updated_at,
            blacklist_digest=digest,
            entries=active_entries,
        )
        return {
            "revision": new_rev,
            "updated_by": updated_by,
            "updated_at": updated_at,
            "blacklist_digest": digest,
            "entry_count": len(active_entries),
            "entries": [entry.to_dict() for entry in active_entries],
        }

    def export_snapshot(self, output_path: str | Path) -> dict[str, object]:
        self._ensure_seeded()
        receipt: SnapshotReceipt = self.ledger.export_atomic_snapshot(output_path)
        verified, reason = verify_snapshot_file(output_path)
        payload = receipt.to_dict()
        payload["verified"] = verified
        payload["verify_reason"] = reason
        return payload

    def run_dirty_diagnostics(self) -> dict[str, object]:
        self._ensure_seeded()
        checks: dict[str, object] = {}

        # 1. TRAP-15 dimension mismatch rejection
        try:
            normalize_shortage_order(
                "DIRTY-DIM-01",
                "STORE-TEST",
                [
                    {"line_no": 1, "query_text": "发酵黄油", "quantity": "2.5", "unit": "kg", "anchor_sku": "ING-BUTTER-84A"},
                    {"line_no": 2, "query_text": "发酵黄油", "quantity": "1.0", "unit": "L", "anchor_sku": "ING-BUTTER-84A"},
                ],
            )
            checks["unit_dimension_mismatch"] = {"passed": False}
        except DimensionMismatchError as exc:
            checks["unit_dimension_mismatch"] = {"passed": True, **exc.to_dict()}

        # 2. TRAP-10 exact Decimal 1000-row sum
        thousand_lines = [
            {"line_no": i, "query_text": "细砂糖", "quantity": "0.1", "unit": "g", "anchor_sku": "ING-SUGAR-FINE"}
            for i in range(1, 1001)
        ]
        exact_summary = normalize_shortage_order("DIRTY-DEC-01", "STORE-TEST", thousand_lines)
        total_sugar = exact_summary.totals_by_group["ING-SUGAR-FINE"].canonical_value
        checks["decimal_accumulation_exact"] = {
            "passed": total_sugar == Decimal("100.000"),
            "expected": "100.000 g",
            "actual": exact_summary.totals_by_group["ING-SUGAR-FINE"].display,
        }

        # 3. TRAP-31 extreme logits stability
        probs, log_z = online_softmax([-500.0, 500.0, 500.0], temperature=1.0)
        checks["extreme_logits_softmax"] = {
            "passed": abs(probs[1] - 0.5) < 1e-9 and abs(probs[2] - 0.5) < 1e-9,
            "log_partition": round(log_z, 6),
            "probs": [round(p, 6) for p in probs],
        }

        # 4. TRAP-54 cyclic derivation graph detection
        try:
            validate_derivation_dag([("ING-A", "ING-B"), ("ING-B", "ING-C"), ("ING-C", "ING-A")])
            checks["cooccur_cycle_detection"] = {"passed": False}
        except CooccurGraphCycleError as exc:
            checks["cooccur_cycle_detection"] = {"passed": True, **exc.to_dict()}

        # 5. TRAP-26 stale revision optimistic lock conflict
        current_rev, _, _, _ = self.repo.load_blacklist_state()
        try:
            self.update_blacklist(
                expected_revision=max(0, current_rev - 1),
                add_entries=[
                    {
                        "batch_id": "LOT-STALE-TEST",
                        "sku_id": "ING-TEST",
                        "reason_code": "COLDCHAIN_EXCURSION",
                        "detail": "stale revision probe",
                    }
                ],
                updated_by="stale_probe",
            )
            checks["optimistic_lock_stale_rejection"] = {"passed": False}
        except StaleRevisionError as exc:
            checks["optimistic_lock_stale_rejection"] = {"passed": True, **exc.to_dict()}

        # 6. TRAP-43 zero-hit BM25 query safe return
        _, bm25_index, _, _, _, _ = self._build_engines()
        zero_res = bm25_index.search("钛合金扳手", top_k=5)
        checks["empty_bm25_match_safe"] = {
            "passed": zero_res.status.value == "EMPTY_CANDIDATES" and len(zero_res.hits) == 0,
            "status": zero_res.status.value,
            "reason": zero_res.empty_reason,
        }

        return {
            "all_passed": all(bool(item.get("passed")) for item in checks.values() if isinstance(item, dict)),
            "checks": checks,
        }
