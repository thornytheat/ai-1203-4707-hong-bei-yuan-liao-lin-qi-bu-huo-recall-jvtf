from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Sequence

from bakery_ingredient_recall.coldchain_ban_gate import BanEntry, StaleRevisionError


class FactoryStateRepository:
    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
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

    def _init_tables(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ingredient_batches (
                    batch_id TEXT PRIMARY KEY,
                    sku_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    storage_zone TEXT NOT NULL,
                    remaining_shelf_hours INTEGER NOT NULL,
                    max_excursion_minutes INTEGER NOT NULL,
                    record_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS blacklist_state (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    revision INTEGER NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    entries_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cooccur_dataset (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    dataset_version TEXT NOT NULL,
                    baskets_json TEXT NOT NULL,
                    edges_json TEXT NOT NULL
                );
                """
            )

    def journal_mode(self) -> str:
        with self._connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def is_seeded(self) -> bool:
        with self._connect() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM ingredient_batches").fetchone()[0])
            has_ban = int(conn.execute("SELECT COUNT(*) FROM blacklist_state").fetchone()[0])
            return cnt > 0 and has_ban > 0

    def seed_from_files(
        self,
        *,
        master_path: Path,
        blacklist_path: Path,
        cooccur_path: Path,
        force: bool = False,
    ) -> dict[str, object]:
        if self.is_seeded() and not force:
            return self.status_snapshot()

        master_records = json.loads(master_path.read_text(encoding="utf-8"))
        ban_doc = json.loads(blacklist_path.read_text(encoding="utf-8"))
        cooccur_doc = json.loads(cooccur_path.read_text(encoding="utf-8"))

        with self._connect() as conn:
            conn.execute("DELETE FROM ingredient_batches")
            for item in master_records:
                conn.execute(
                    """
                    INSERT INTO ingredient_batches (
                        batch_id, sku_id, name, storage_zone,
                        remaining_shelf_hours, max_excursion_minutes, record_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(item["batch_id"]),
                        str(item["sku_id"]),
                        str(item["name"]),
                        str(item["storage_zone"]),
                        int(item["remaining_shelf_hours"]),
                        int(item["max_excursion_minutes"]),
                        json.dumps(item, ensure_ascii=False, sort_keys=True),
                    ),
                )

            conn.execute("DELETE FROM blacklist_state")
            conn.execute(
                """
                INSERT INTO blacklist_state (singleton_id, revision, updated_by, updated_at, entries_json)
                VALUES (1, ?, ?, ?, ?)
                """,
                (
                    int(ban_doc.get("revision", 1)),
                    str(ban_doc.get("updated_by", "qa_seed")),
                    str(ban_doc.get("updated_at", datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))),
                    json.dumps(ban_doc.get("entries", []), ensure_ascii=False, sort_keys=True),
                ),
            )

            conn.execute("DELETE FROM cooccur_dataset")
            conn.execute(
                """
                INSERT INTO cooccur_dataset (singleton_id, dataset_version, baskets_json, edges_json)
                VALUES (1, ?, ?, ?)
                """,
                (
                    str(cooccur_doc.get("dataset_version", "baskets-v1")),
                    json.dumps(cooccur_doc.get("baskets", []), ensure_ascii=False),
                    json.dumps(cooccur_doc.get("derivation_edges", []), ensure_ascii=False),
                ),
            )

        return self.status_snapshot()

    def load_master_records(self) -> list[dict[str, object]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT record_json FROM ingredient_batches ORDER BY sku_id ASC, batch_id ASC"
            ).fetchall()
            return [json.loads(str(row["record_json"])) for row in rows]

    def load_blacklist_state(self) -> tuple[int, str, str, list[BanEntry]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT revision, updated_by, updated_at, entries_json FROM blacklist_state WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                return 0, "uninitialized", "", []
            raw_entries = json.loads(str(row["entries_json"]))
            entries = [BanEntry.from_mapping(item) for item in raw_entries]
            return int(row["revision"]), str(row["updated_by"]), str(row["updated_at"]), entries

    def update_blacklist_optimistic(
        self,
        *,
        expected_revision: int,
        add_entries: Sequence[BanEntry] = (),
        remove_batch_ids: Sequence[str] = (),
        updated_by: str = "dispatcher",
    ) -> tuple[int, str, list[BanEntry]]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT revision, entries_json FROM blacklist_state WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                raise StaleRevisionError(expected_revision=expected_revision, current_revision=0)
            current_rev = int(row["revision"])
            if current_rev != expected_revision:
                raise StaleRevisionError(
                    expected_revision=expected_revision,
                    current_revision=current_rev,
                )

            staged: dict[str, BanEntry] = {
                entry.batch_id: entry
                for entry in (BanEntry.from_mapping(item) for item in json.loads(str(row["entries_json"])))
            }
            for bid in remove_batch_ids:
                staged.pop(bid.strip(), None)
            for entry in add_entries:
                staged[entry.batch_id] = entry

            ordered_entries = [staged[k] for k in sorted(staged)]
            new_rev = current_rev + 1
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            cursor = conn.execute(
                """
                UPDATE blacklist_state
                SET revision = ?, updated_by = ?, updated_at = ?, entries_json = ?
                WHERE singleton_id = 1 AND revision = ?
                """,
                (
                    new_rev,
                    updated_by.strip() or "dispatcher",
                    now_iso,
                    json.dumps([e.to_dict() for e in ordered_entries], ensure_ascii=False, sort_keys=True),
                    expected_revision,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleRevisionError(
                    expected_revision=expected_revision,
                    current_revision=current_rev,
                )
            return new_rev, now_iso, ordered_entries

    def load_cooccur_dataset(self) -> tuple[str, list[list[str]], list[tuple[str, str]]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT dataset_version, baskets_json, edges_json FROM cooccur_dataset WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                return "empty", [], []
            baskets = json.loads(str(row["baskets_json"]))
            edges = [(str(pair[0]), str(pair[1])) for pair in json.loads(str(row["edges_json"]))]
            return str(row["dataset_version"]), baskets, edges

    def status_snapshot(self) -> dict[str, object]:
        with self._connect() as conn:
            mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            batch_count = int(conn.execute("SELECT COUNT(*) FROM ingredient_batches").fetchone()[0])
            ban_row = conn.execute(
                "SELECT revision, updated_by, updated_at, entries_json FROM blacklist_state WHERE singleton_id = 1"
            ).fetchone()
            if ban_row is None:
                ban_rev, ban_count, updated_by = 0, 0, ""
            else:
                ban_rev = int(ban_row["revision"])
                ban_count = len(json.loads(str(ban_row["entries_json"])))
                updated_by = str(ban_row["updated_by"])
            return {
                "db_path": str(self._db_path),
                "journal_mode": mode,
                "ingredient_batches": batch_count,
                "blacklist_revision": ban_rev,
                "blacklist_entries": ban_count,
                "blacklist_updated_by": updated_by,
            }
