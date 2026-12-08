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

    def _init_schema(self) -> None:
        ddl = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
        with self._write_lock:
            conn = self._open_raw_connection()
            try:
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
