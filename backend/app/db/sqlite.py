from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.core.clock import Clock

SCHEMA_SQL_PATH = Path(__file__).with_name("schema.sql")


_LEGACY_ALIAS_SCOPE_MAP: dict[str, str] = {
    "import": "import",
    "mgmt:works_import": "import",
    "sync:works": "import",
    "sync:import": "import",
    "sync:creators": "sync:creators",
    "mgmt:creators_import": "sync:creators",
    "sync:transcripts": "sync:transcripts",
}


class SQLiteCoordinator:
    """Single-writer disk-file SQLite WAL coordinator.
    All writes execute synchronously on the same OS thread via RLock + BEGIN IMMEDIATE,
    keeping exact 10 business tables (no AUTOINCREMENT / no sqlite_sequence).
    """

    def __init__(self, db_path: Path, clock: Clock | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or Clock()
        self._write_lock = threading.RLock()
        self._init_schema()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=True,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.execute("PRAGMA cache_size = -32000;")
        return conn

    def _migrate_legacy_scan_log(self, conn: sqlite3.Connection) -> None:
        """Idempotently migrate legacy `scan_log` rows inside one explicit `BEGIN IMMEDIATE` transaction
        ([R2-P0-01], [R2-P0-02], [R3-P0-01], [R3-P1-01]):
        1. Reclassify `7fbde98` `scope='sync:transcripts'` rows erroneously marked `completed` when
           `success_count < total_creators` (`missing_works > 0`) to `completed_with_errors` / `failed` ([R3-P1-01]);
        2. Group active/completed batch claims by their normalized `(COALESCE(is_demo_domain,-1), canonical_scope,
           TRIM(external_batch_id))` key, **archive/fail all conflicting non-winners FIRST**, and **only then**
           rewrite the single retained winner's `scope` — preventing `IntegrityError` when upgrading DBs that
           already possess `idx_scan_log_unique_batch_claim` ([R3-P0-01]).
        Preserves all audit rows and business data; re-running on an already-migrated DB is a zero-write no-op.
        """
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scan_log'"
        ).fetchone()
        if tbl is None:
            return

        now_iso = self._clock.now_shanghai_iso()
        conn.execute("BEGIN IMMEDIATE;")
        try:
            # 1) Normalize whitespace-only batch IDs to NULL (excluded from partial unique index)
            conn.execute(
                "UPDATE scan_log SET external_batch_id = NULL "
                "WHERE external_batch_id IS NOT NULL AND TRIM(external_batch_id) = ''"
            )

            # 2) [R3-P1-01]: Reclassify legacy `sync:transcripts` rows falsely marked `completed` when works were missing
            incomplete_tr_rows = conn.execute(
                "SELECT id, total_creators, success_count, error_count, error_details_json "
                "FROM scan_log "
                "WHERE external_batch_id IS NOT NULL "
                "  AND scope = 'sync:transcripts' "
                "  AND status = 'completed' "
                "  AND total_creators > 0 "
                "  AND success_count < total_creators"
            ).fetchall()
            for trow in incomplete_tr_rows:
                tid = int(trow["id"])
                tot = max(0, int(trow["total_creators"] or 0))
                succ = max(0, int(trow["success_count"] or 0))
                inferred_missing = max(1, tot - succ)
                new_st = "completed_with_errors" if succ > 0 else "failed"
                new_err_cnt = max(int(trow["error_count"] or 0), inferred_missing)
                try:
                    parsed_err = json.loads(trow["error_details_json"] or "[]")
                    err_list = list(parsed_err) if isinstance(parsed_err, list) else [{"raw": parsed_err}]
                except Exception:
                    err_list = [{"raw": str(trow["error_details_json"] or "")}]
                err_list.append(
                    {
                        "migrated_incomplete_transcript_batch": True,
                        "inferred_missing_works": inferred_missing,
                    }
                )
                conn.execute(
                    "UPDATE scan_log SET status = ?, error_count = ?, error_details_json = ? WHERE id = ?",
                    (new_st, new_err_cnt, json.dumps(err_list, ensure_ascii=False), tid),
                )

            # 3) [R3-P0-01]: Group all non-archived batch rows by normalized key BEFORE mutating `scope`
            batch_rows = conn.execute(
                "SELECT id, is_demo_domain, scope, external_batch_id, status, error_details_json "
                "FROM scan_log "
                "WHERE external_batch_id IS NOT NULL "
                "ORDER BY id ASC"
            ).fetchall()

            active_groups: dict[tuple[int, str, str], list[sqlite3.Row]] = {}
            inactive_rows: list[tuple[sqlite3.Row, str, str]] = []

            for row in batch_rows:
                raw_scope = str(row["scope"])
                if ":legacy_dup:" in raw_scope:
                    continue
                norm_scope = _LEGACY_ALIAS_SCOPE_MAP.get(raw_scope, raw_scope)
                norm_ext_id = str(row["external_batch_id"]).strip()
                dom = -1 if row["is_demo_domain"] is None else int(row["is_demo_domain"])
                st = str(row["status"])
                if st in ("pending", "running", "completed"):
                    active_groups.setdefault((dom, norm_scope, norm_ext_id), []).append(row)
                else:
                    inactive_rows.append((row, norm_scope, norm_ext_id))

            for (_dom, norm_scope, norm_ext_id), grp_rows in active_groups.items():
                ordered = sorted(
                    grp_rows,
                    key=lambda r: (0 if str(r["status"]) == "completed" else 1, int(r["id"])),
                )
                winner = ordered[0]
                canonical_id = int(winner["id"])

                # Step 3a: Archive/fail every conflicting non-winner FIRST so `(dom, norm_scope, norm_ext_id)`
                # is guaranteed vacant in `idx_scan_log_unique_batch_claim` before touching `winner`!
                for dup in ordered[1:]:
                    dup_id = int(dup["id"])
                    orig_scope = str(dup["scope"])
                    orig_status = str(dup["status"])
                    try:
                        parsed_err = json.loads(dup["error_details_json"] or "[]")
                        err_list = list(parsed_err) if isinstance(parsed_err, list) else [{"raw": parsed_err}]
                    except Exception:
                        err_list = [{"raw": str(dup["error_details_json"] or "")}]
                    err_list.append(
                        {
                            "migrated_duplicate_batch_claim": True,
                            "canonical_scan_id": canonical_id,
                            "original_scope": orig_scope,
                            "original_status": orig_status,
                        }
                    )
                    err_json = json.dumps(err_list, ensure_ascii=False)

                    if orig_status == "completed":
                        conn.execute(
                            "UPDATE scan_log SET scope = ?, external_batch_id = ?, error_details_json = ? WHERE id = ?",
                            (f"{norm_scope}:legacy_dup:{dup_id}", norm_ext_id, err_json, dup_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE scan_log SET status = 'failed', scope = ?, external_batch_id = ?, "
                            "finished_at = COALESCE(finished_at, ?), error_details_json = ? WHERE id = ?",
                            (norm_scope, norm_ext_id, now_iso, err_json, dup_id),
                        )

                # Step 3b: Now safely rewrite the single retained winner's scope/batch_id if needed
                if str(winner["scope"]) != norm_scope or str(winner["external_batch_id"]) != norm_ext_id:
                    conn.execute(
                        "UPDATE scan_log SET scope = ?, external_batch_id = ? WHERE id = ?",
                        (norm_scope, norm_ext_id, canonical_id),
                    )

            # Step 3c: Normalize scope/batch_id on inactive (`failed` / `completed_with_errors`) historical rows
            for irow, norm_scope, norm_ext_id in inactive_rows:
                if str(irow["scope"]) != norm_scope or str(irow["external_batch_id"]) != norm_ext_id:
                    conn.execute(
                        "UPDATE scan_log SET scope = ?, external_batch_id = ? WHERE id = ?",
                        (norm_scope, norm_ext_id, int(irow["id"])),
                    )

            conn.execute("COMMIT;")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK;")
            raise

    def _init_schema(self) -> None:
        ddl = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        with self._write_lock:
            conn = self._open_raw_connection()
            try:
                self._migrate_legacy_scan_log(conn)
                conn.executescript(ddl)
                # Re-assert connection pragmas after executescript implicit commit
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA foreign_keys = ON;")
                conn.execute("PRAGMA user_version = 1;")
            finally:
                conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Same-thread short write transaction wrapped in RLock + BEGIN IMMEDIATE."""
        with self._write_lock:
            conn = self._open_raw_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    yield conn
                    conn.execute("COMMIT;")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    raise
            finally:
                conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Concurrent WAL snapshot reader connection."""
        conn = self._open_raw_connection()
        try:
            yield conn
        finally:
            conn.close()

    def allocate_next_work_id(self, conn: sqlite3.Connection) -> int:
        """Monotonically allocate works.id using app_settings('seq:works_id') without sqlite_sequence."""
        row = conn.execute("SELECT value_json FROM app_settings WHERE key = 'seq:works_id'").fetchone()
        stored_last = 0
        if row:
            try:
                stored_last = int(json.loads(row["value_json"]).get("last_id", 0))
            except Exception:
                stored_last = 0
        max_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM works").fetchone()
        current_max = int(max_row["max_id"]) if max_row else 0
        next_id = max(stored_last, current_max) + 1
        now_iso = self._clock.now_shanghai_iso()
        conn.execute(
            "INSERT INTO app_settings(key, value_json, updated_at) VALUES ('seq:works_id', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
            (json.dumps({"last_id": next_id}), now_iso),
        )
        return next_id


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)
