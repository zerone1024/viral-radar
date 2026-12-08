from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.core.clock import Clock

SCHEMA_SQL_PATH = Path(__file__).with_name("schema.sql")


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
        """Idempotently normalize legacy batch scopes and archive historical duplicate batch claims ([R2-P0-01], [R2-P0-02])
        inside one explicit write transaction BEFORE `idx_scan_log_unique_batch_claim` is created.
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
            # 1) Normalize empty batch IDs to NULL and unify equivalent work/creator batch scopes
            conn.execute(
                "UPDATE scan_log SET external_batch_id = NULL "
                "WHERE external_batch_id IS NOT NULL AND TRIM(external_batch_id) = ''"
            )
            conn.execute(
                "UPDATE scan_log SET scope = 'import' "
                "WHERE external_batch_id IS NOT NULL "
                "  AND scope IN ('mgmt:works_import', 'sync:works', 'sync:import')"
            )
            conn.execute(
                "UPDATE scan_log SET scope = 'sync:creators' "
                "WHERE external_batch_id IS NOT NULL AND scope = 'mgmt:creators_import'"
            )

            # 2) Resolve any historical duplicate active/completed claims without deleting audit records
            dup_groups = conn.execute(
                "SELECT COALESCE(is_demo_domain, -1) AS dom, scope, external_batch_id "
                "FROM scan_log "
                "WHERE external_batch_id IS NOT NULL "
                "  AND status IN ('pending', 'running', 'completed') "
                "GROUP BY COALESCE(is_demo_domain, -1), scope, external_batch_id "
                "HAVING COUNT(*) > 1"
            ).fetchall()

            for grp in dup_groups:
                dom = int(grp["dom"])
                scope_val = str(grp["scope"])
                ext_id = str(grp["external_batch_id"])
                rows = conn.execute(
                    "SELECT id, scope, status, error_details_json "
                    "FROM scan_log "
                    "WHERE COALESCE(is_demo_domain, -1) = ? "
                    "  AND scope = ? "
                    "  AND external_batch_id = ? "
                    "  AND status IN ('pending', 'running', 'completed') "
                    "ORDER BY CASE WHEN status = 'completed' THEN 0 ELSE 1 END ASC, id ASC",
                    (dom, scope_val, ext_id),
                ).fetchall()
                if len(rows) <= 1:
                    continue

                canonical_id = int(rows[0]["id"])
                for dup in rows[1:]:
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
                        # Archive duplicate completed claim under unique audit scope while keeping status='completed' & counts
                        conn.execute(
                            "UPDATE scan_log SET scope = ?, error_details_json = ? WHERE id = ?",
                            (f"{orig_scope}:legacy_dup:{dup_id}", err_json, dup_id),
                        )
                    else:
                        # Transition duplicate pending/running claim to 'failed' so unique partial index is satisfied
                        conn.execute(
                            "UPDATE scan_log SET status = 'failed', finished_at = COALESCE(finished_at, ?), "
                            "error_details_json = ? WHERE id = ?",
                            (now_iso, err_json, dup_id),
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
