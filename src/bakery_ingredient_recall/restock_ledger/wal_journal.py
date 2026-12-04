from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Sequence

from bakery_ingredient_recall.coldchain_ban_gate import BanDecision, BanEntry

from .dto import (
    DispatchReceipt,
    LedgerError,
    LedgerSummary,
    RestockPlanLine,
    SnapshotReceipt,
)


def compute_payload_sha256(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def verify_snapshot_file(snapshot_path: str | Path) -> tuple[bool, str]:
    target = Path(snapshot_path)
    if not target.exists():
        return False, "SNAPSHOT_NOT_FOUND"
    try:
        envelope = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"INVALID_JSON:{exc}"

    recorded_sha = str(envelope.get("snapshot_sha256", ""))
    body = envelope.get("body")
    if not recorded_sha or not isinstance(body, dict):
        return False, "MISSING_SEAL_OR_BODY"
    actual_sha = compute_payload_sha256(body)
    if actual_sha != recorded_sha:
        return False, "CHECKSUM_MISMATCH"
    return True, "VERIFIED"


class RestockLedgerStore:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _open_conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._open_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS restock_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    demand_digest TEXT NOT NULL,
                    blacklist_revision INTEGER NOT NULL,
                    blacklist_digest TEXT NOT NULL,
                    batch_expiry_digest TEXT NOT NULL,
                    fusion_policy_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS restock_blocked_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dispatch_id TEXT NOT NULL,
                    sku_id TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    reason_code TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    blacklist_revision INTEGER NOT NULL,
                    FOREIGN KEY (dispatch_id) REFERENCES restock_dispatches(dispatch_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS blacklist_audit_snapshots (
                    revision INTEGER PRIMARY KEY,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    blacklist_digest TEXT NOT NULL,
                    entries_json TEXT NOT NULL
                );
                """
            )

    def journal_mode(self) -> str:
        with self._open_conn() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def record_blacklist_revision(
        self,
        *,
        revision: int,
        updated_by: str,
        updated_at: str,
        blacklist_digest: str,
        entries: Sequence[BanEntry],
    ) -> None:
        entries_json = json.dumps([e.to_dict() for e in entries], ensure_ascii=False, sort_keys=True)
        with self._open_conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO blacklist_audit_snapshots
                    (revision, updated_by, updated_at, blacklist_digest, entries_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (revision, updated_by, updated_at, blacklist_digest, entries_json),
            )

    def record_dispatch(
        self,
        *,
        order_id: str,
        store_id: str,
        demand_digest: str,
        blacklist_revision: int,
        blacklist_digest: str,
        batch_expiry_digest: str,
        fusion_policy_hash: str,
        status: str,
        plan_lines: Sequence[RestockPlanLine],
        blocked_decisions: Sequence[BanDecision],
        dispatch_id: str | None = None,
    ) -> DispatchReceipt:
        resolved_id = dispatch_id or f"DSP-{uuid.uuid4().hex[:12].upper()}"
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt = DispatchReceipt(
            dispatch_id=resolved_id,
            order_id=order_id,
            store_id=store_id,
            created_at=created_at,
            demand_digest=demand_digest,
            blacklist_revision=blacklist_revision,
            blacklist_digest=blacklist_digest,
            batch_expiry_digest=batch_expiry_digest,
            fusion_policy_hash=fusion_policy_hash,
            status=status,
            plan_lines=tuple(plan_lines),
            blocked_decisions=tuple(blocked_decisions),
        )
        payload_json = json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True)
        with self._open_conn() as conn:
            conn.execute(
                """
                INSERT INTO restock_dispatches (
                    dispatch_id, order_id, store_id, created_at,
                    demand_digest, blacklist_revision, blacklist_digest,
                    batch_expiry_digest, fusion_policy_hash, status, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.dispatch_id,
                    receipt.order_id,
                    receipt.store_id,
                    receipt.created_at,
                    receipt.demand_digest,
                    receipt.blacklist_revision,
                    receipt.blacklist_digest,
                    receipt.batch_expiry_digest,
                    receipt.fusion_policy_hash,
                    receipt.status,
                    payload_json,
                ),
            )
            for dec in blocked_decisions:
                conn.execute(
                    """
                    INSERT INTO restock_blocked_log (
                        dispatch_id, sku_id, batch_id, reason_code, detail, blacklist_revision
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.dispatch_id,
                        dec.sku_id,
                        dec.batch_id,
                        dec.reason_code,
                        dec.detail,
                        dec.blacklist_revision,
                    ),
                )
        return receipt

    def get_dispatch(self, dispatch_id: str) -> dict[str, object] | None:
        with self._open_conn() as conn:
            row = conn.execute(
                "SELECT payload_json FROM restock_dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(str(row["payload_json"]))

    def list_dispatches(self, *, limit: int = 20) -> list[dict[str, object]]:
        with self._open_conn() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM restock_dispatches
                ORDER BY created_at DESC, dispatch_id DESC
                LIMIT ?
                """,
                (max(1, limit),),
            ).fetchall()
            return [json.loads(str(row["payload_json"])) for row in rows]

    def summary(self) -> LedgerSummary:
        with self._open_conn() as conn:
            mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
            mode = str(mode_row[0]).lower() if mode_row else "unknown"
            disp_cnt = int(conn.execute("SELECT COUNT(*) FROM restock_dispatches").fetchone()[0])
            blk_cnt = int(conn.execute("SELECT COUNT(*) FROM restock_blocked_log").fetchone()[0])
            rev_row = conn.execute("SELECT MAX(revision) FROM blacklist_audit_snapshots").fetchone()
            max_rev = int(rev_row[0]) if rev_row and rev_row[0] is not None else 0
            if max_rev == 0:
                disp_rev = conn.execute("SELECT MAX(blacklist_revision) FROM restock_dispatches").fetchone()
                max_rev = int(disp_rev[0]) if disp_rev and disp_rev[0] is not None else 0
            recent_rows = conn.execute(
                "SELECT dispatch_id FROM restock_dispatches ORDER BY created_at DESC, dispatch_id DESC LIMIT 10"
            ).fetchall()
            return LedgerSummary(
                db_path=str(self._db_path),
                journal_mode=mode,
                total_dispatches=disp_cnt,
                total_blocked_events=blk_cnt,
                latest_blacklist_revision=max_rev,
                recent_dispatch_ids=tuple(str(r["dispatch_id"]) for r in recent_rows),
            )

    def export_atomic_snapshot(self, output_path: str | Path) -> SnapshotReceipt:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._open_conn() as conn:
            mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
            mode = str(mode_row[0]).lower() if mode_row else "unknown"
            dispatch_rows = conn.execute(
                "SELECT payload_json FROM restock_dispatches ORDER BY created_at ASC, dispatch_id ASC"
            ).fetchall()
            ban_rows = conn.execute(
                """
                SELECT revision, updated_by, updated_at, blacklist_digest, entries_json
                FROM blacklist_audit_snapshots
                ORDER BY revision ASC
                """
            ).fetchall()

        dispatches = [json.loads(str(row["payload_json"])) for row in dispatch_rows]
        ban_history = [
            {
                "revision": int(row["revision"]),
                "updated_by": str(row["updated_by"]),
                "updated_at": str(row["updated_at"]),
                "blacklist_digest": str(row["blacklist_digest"]),
                "entries": json.loads(str(row["entries_json"])),
            }
            for row in ban_rows
        ]
        latest_rev = ban_history[-1]["revision"] if ban_history else (
            max((int(d["blacklist_revision"]) for d in dispatches), default=0)
        )
        body = {
            "exported_at": exported_at,
            "journal_mode": mode,
            "latest_blacklist_revision": latest_rev,
            "blacklist_history": ban_history,
            "dispatches": dispatches,
        }
        digest = compute_payload_sha256(body)
        envelope = {
            "schema_version": "bakery-restock-snapshot-v1",
            "snapshot_sha256": digest,
            "body": body,
        }

        tmp_fd, tmp_name = tempfile.mkstemp(
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                json.dump(envelope, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        except Exception as exc:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise LedgerError("SNAPSHOT_WRITE_FAILED", f"Atomic snapshot write failed: {exc}") from exc

        return SnapshotReceipt(
            snapshot_path=str(target),
            exported_at=exported_at,
            record_count=len(dispatches),
            latest_blacklist_revision=latest_rev,
            snapshot_sha256=digest,
            journal_mode=mode,
        )
