from __future__ import annotations

import sqlite3
import pytest


EXPECTED_10_TABLES = {
    "creators",
    "creator_snapshots",
    "works",
    "work_snapshots",
    "analyses",
    "transcripts",
    "sop_patterns",
    "scan_log",
    "analysis_queue",
    "app_settings",
}


def test_ac13_disk_file_wal_and_exact_10_tables(make_container) -> None:
    container = make_container(sub_dir="ac13_wal")
    assert container.config.db_path.is_file()

    with container.db.read_connection() as conn:
        journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
        foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
        user_version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }

    assert journal_mode == "wal"
    assert busy_timeout == 5000
    assert foreign_keys == 1
    assert user_version == 1
    assert tables == EXPECTED_10_TABLES
    assert "sqlite_sequence" not in tables

    # Verify monotonic seq:works_id never creates sqlite_sequence and never reuses deleted work IDs
    now = container.clock.now_shanghai_iso()
    with container.db.write_transaction() as conn:
        id1 = container.db.allocate_next_work_id(conn)
        conn.execute(
            "INSERT INTO works(id, is_demo, platform, platform_work_id, last_observed_at, created_at, updated_at) "
            "VALUES (?, 0, 'douyin', 'w1', ?, ?, ?)",
            (id1, now, now, now),
        )
        conn.execute("DELETE FROM works WHERE id = ?", (id1,))
        id2 = container.db.allocate_next_work_id(conn)
        assert id2 == id1 + 1

        # Verify SQLite same-domain triggers block cross-domain creator_id assignment & is_demo mutation
        c_demo = conn.execute(
            "INSERT INTO creators(is_demo, platform, platform_id, created_at, updated_at) "
            "VALUES (1, 'douyin', 'demo_u', ?, ?)",
            (now, now),
        ).lastrowid

        with pytest.raises(sqlite3.IntegrityError, match="cross_domain_creator_work_forbidden"):
            conn.execute(
                "INSERT INTO works(id, is_demo, creator_id, platform, platform_work_id, last_observed_at, created_at, updated_at) "
                "VALUES (?, 0, ?, 'douyin', 'w_cross', ?, ?, ?)",
                (id2, c_demo, now, now, now),
            )

        conn.execute(
            "INSERT INTO works(id, is_demo, creator_id, platform, platform_work_id, last_observed_at, created_at, updated_at) "
            "VALUES (?, 1, ?, 'douyin', 'w_demo_ok', ?, ?, ?)",
            (id2, c_demo, now, now, now),
        )
        with pytest.raises(sqlite3.IntegrityError, match="immutable_work_is_demo"):
            conn.execute("UPDATE works SET is_demo = 0 WHERE id = ?", (id2,))

    with container.db.read_connection() as conn:
        tables_after = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert tables_after == EXPECTED_10_TABLES
