from __future__ import annotations

from datetime import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import sqlite3
import subprocess
import sys
from typing import Any
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from app.analyzers.l1_mock import L1RawCallResponse
from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import ManualClock, SHANGHAI_TZ
from app.core.config import AppConfig
from app.db.sqlite import SCHEMA_SQL_PATH
from app.main import create_app
from tests.conftest import REPO_ROOT

UPSTREAM_FIXTURE_PATH = REPO_ROOT / "backend" / "tests" / "fixtures" / "opencli_upstream_5ee6512a_three_platforms.json"


def _load_opencli_sync_module():
    spec = importlib.util.spec_from_file_location("opencli_sync_r3", REPO_ROOT / "scripts" / "opencli_sync.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _build_legacy_round1_schema_sql() -> str:
    """Reconstruct Round 1 (`32f771d`) DDL prior to `idx_scan_log_unique_batch_claim`."""
    current_ddl = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    return re.sub(
        r"CREATE UNIQUE INDEX IF NOT EXISTS idx_scan_log_unique_batch_claim[\s\S]*?;",
        "CREATE INDEX IF NOT EXISTS idx_scan_log_external_batch ON scan_log(is_demo_domain, external_batch_id);",
        current_ddl,
    )


def _seed_single_boom(
    container,
    *,
    platform: str = "douyin",
    cid: str = "u_r3",
    wid: str = "w_r3_boom",
    followers: int = 20_000,
    boom_likes: int = 5_000,
    observed_at: str = "2026-12-09T10:00:00+08:00",
) -> int:
    posts = [
        StandardizedPost(
            id=f"{wid}_base_{i}",
            title=f"Base {i}",
            create_time=1733600000 + i * 60,
            likes=100,
            views=1000 if platform == "youtube" else None,
            content_type="视频",
            work_url=f"https://www.douyin.com/video/{i}",
        )
        for i in range(3)
    ]
    posts.append(
        StandardizedPost(
            id=wid,
            title=f"Boom {wid}",
            create_time=1733609999,
            likes=boom_likes,
            views=25_000 if platform == "youtube" else None,
            content_type="视频",
            work_url=f"https://www.douyin.com/video/{wid}",
        )
    )
    container.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform=platform,
        platform_id=cid,
        account=StandardizedAccount(name=f"Creator {cid}", followers=followers),
        posts=posts,
        batch_observed_at=observed_at,
    )
    with container.db.read_connection() as conn:
        row = conn.execute(
            "SELECT id FROM works WHERE is_demo = 0 AND platform = ? AND platform_work_id = ?",
            (platform, wid),
        ).fetchone()
        assert row is not None
        return int(row["id"])


def test_r2_p0_01_upgrade_legacy_db_with_duplicate_completed_and_active_batch_claims_reentrant(
    tmp_path: Path,
) -> None:
    """[R2-P0-01] Legacy Round 1 DB containing duplicate `(is_demo_domain, scope, external_batch_id)` completed
    and running rows MUST upgrade cleanly without IntegrityError, preserve all audit rows & business works,
    boot cleanly twice in a row (re-entrant migration), and deduplicate subsequent requests to a single claim.
    """
    data_dir = tmp_path / "r2_p0_01_legacy"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "viral_radar.db"

    legacy_ddl = _build_legacy_round1_schema_sql()
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.executescript(legacy_ddl)
        now_ts = "2026-12-08T12:00:00.000000+08:00"
        raw_conn.execute(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, followers, tier, is_active, created_at, updated_at) "
            "VALUES (1, 0, 'douyin', 'dy_leg_1', 'LegacyCreator', 20000, 'B', 1, ?, ?)",
            (now_ts, now_ts),
        )
        raw_conn.execute(
            "INSERT INTO works(id, is_demo, creator_id, platform, platform_work_id, author_name_snapshot, "
            "author_platform_id_snapshot, title, content_type, create_time, likes, grade, is_frozen, "
            "last_observed_at, last_batch_id, created_at, updated_at) "
            "VALUES (1, 0, 1, 'douyin', 'w_leg_1', 'LegacyCreator', 'dy_leg_1', 'LegacyWork', '视频', "
            "1733600100, 5000, 'T2', 1, ?, 'dup-batch-B1', ?, ?)",
            (now_ts, now_ts, now_ts),
        )
        # Insert 2 concurrent duplicate `completed` rows from Round 1 + 2 duplicate `running` rows
        for idx in (1, 2):
            raw_conn.execute(
                "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
                "status, total_creators, success_count, works_upserted, booms_found, started_at, finished_at, created_at) "
                "VALUES (?, 'import', 'import', 'mock', 0, 'dup-batch-B1', 'completed', 1, 1, 1, 1, ?, ?, ?)",
                (idx, now_ts, now_ts, now_ts),
            )
        for idx in (3, 4):
            raw_conn.execute(
                "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
                "status, total_creators, started_at, created_at) "
                "VALUES (?, 'import', 'sync', 'mock', 0, 'dup-running-B2', 'running', 1, ?, ?)",
                (idx, now_ts, now_ts),
            )
        raw_conn.commit()
    finally:
        raw_conn.close()

    def _boot_app_and_snapshot() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        cfg = AppConfig(
            data_dir=data_dir,
            collector_mode="mock",
            l1_mode="mock",
            transcript_mode="mock",
            worker_api_token="TOK_R2_P0_01",
            enable_background_workers=False,
            enable_scheduler=False,
        )
        app = create_app(config=cfg)
        with TestClient(app) as client:
            health = client.get("/api/v1/health").json()
            assert health["status"] == "ok"
            replay = client.post(
                "/api/v1/works/import",
                json={
                    "batch_id": "dup-batch-B1",
                    "creators": [
                        {
                            "platform": "douyin",
                            "platform_id": "dy_leg_1",
                            "name": "LegacyCreator",
                            "followers": 20000,
                            "posts": [{"id": "w_leg_1", "title": "StaleReplay", "likes": 100}],
                        }
                    ],
                },
            )
            assert replay.status_code == 200
            replay_json = replay.json()
            with app.state.container.db.read_connection() as conn:
                scan_rows = [dict(r) for r in conn.execute("SELECT * FROM scan_log ORDER BY id ASC").fetchall()]
                w_likes = int(conn.execute("SELECT likes FROM works WHERE id = 1").fetchone()["likes"])
                idx_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_scan_log_unique_batch_claim'"
                ).fetchone()
                assert idx_exists is not None
                assert w_likes == 5000
            return replay_json, scan_rows

    # Boot #1 and Boot #2 consecutively on the exact same upgraded DB
    replay_1, scans_after_boot1 = _boot_app_and_snapshot()
    replay_2, scans_after_boot2 = _boot_app_and_snapshot()

    assert replay_1["deduplicated_batch"] is True and replay_1["scan_id"] == 1
    assert replay_2["deduplicated_batch"] is True and replay_2["scan_id"] == 1
    # Zero audit rows deleted (all 4 historical rows preserved) and 0 new duplicate scan_log rows inserted!
    assert len(scans_after_boot1) == 4
    assert scans_after_boot1 == scans_after_boot2
    assert scans_after_boot1[0]["scope"] == "import" and scans_after_boot1[0]["status"] == "completed"
    assert scans_after_boot1[1]["scope"] == "import:legacy_dup:2" and scans_after_boot1[1]["status"] == "completed"
    assert json.loads(scans_after_boot1[1]["error_details_json"])[-1]["canonical_scan_id"] == 1
    # Both running rows transitioned cleanly to failed (1 during migration, 1 during startup recovery)
    assert scans_after_boot1[2]["status"] == "failed" and scans_after_boot1[3]["status"] == "failed"


def test_r2_p0_02_work_batch_replay_across_legacy_upgrade_and_equivalent_endpoints_without_observed_at(
    tmp_path: Path, make_client
) -> None:
    """[R2-P0-02] Verify:
    1. Legacy DB with `scope='import'` (A=100, then B=2000) upgraded to current version does NOT re-execute A
       when replayed via `/works/import`, `/sync/works`, or `/sync/import` (all omitting `observed_at`);
    2. Fresh DB running A=100 via `/sync/works`, then B=2000, then replaying A via `/sync/import` and `/works/import`
       (all omitting `observed_at`) leaves metrics (2000), snapshots, and queues completely untouched;
    3. Shared `batch_id` across `creators`, `works`, and `transcripts` stages remains isolated per stage.
    """
    # --- Part 1: Legacy Round 1 DB (`scope='import'` & Round 2 alias `'sync:works'`) upgraded ---
    leg_dir = tmp_path / "r2_p0_02_upgrade"
    leg_dir.mkdir(parents=True, exist_ok=True)
    db_path = leg_dir / "viral_radar.db"
    raw_conn = sqlite3.connect(str(db_path))
    try:
        raw_conn.executescript(_build_legacy_round1_schema_sql())
        t1 = "2026-12-08T10:00:00.000000+08:00"
        t2 = "2026-12-08T11:00:00.000000+08:00"
        raw_conn.execute(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, followers, tier, is_active, last_observed_at, created_at, updated_at) "
            "VALUES (1, 0, 'douyin', 'u_up_1', 'UpUser', 20000, 'B', 1, ?, ?, ?)",
            (t2, t1, t2),
        )
        raw_conn.execute(
            "INSERT INTO works(id, is_demo, creator_id, platform, platform_work_id, author_name_snapshot, "
            "author_platform_id_snapshot, title, content_type, create_time, likes, grade, is_frozen, "
            "last_observed_at, last_batch_id, created_at, updated_at) "
            "VALUES (1, 0, 1, 'douyin', 'w_up_1', 'UpUser', 'u_up_1', 'UpWork', '视频', 1733600100, "
            "2000, 'T2', 1, ?, 'batch-B', ?, ?)",
            (t2, t1, t2),
        )
        raw_conn.execute(
            "INSERT INTO work_snapshots(work_id, snapshot_date, likes, r_value, m_value, grade, observed_at, created_at, updated_at) "
            "VALUES (1, '2026-12-08', 2000, 10.0, 0.1, 'T2', ?, ?, ?)",
            (t2, t2, t2),
        )
        raw_conn.execute(
            "INSERT INTO analysis_queue(work_id, task_type, enqueue_source, status, priority_grade, priority_rank, work_create_time, created_at, updated_at) "
            "VALUES (1, 'L1', 'auto', 'pending', 'T2', 2, 1733600100, ?, ?)",
            (t2, t2),
        )
        raw_conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, status, total_creators, success_count, works_upserted, started_at, finished_at, created_at) "
            "VALUES ('import', 'import', 'mock', 0, 'batch-A', 'completed', 1, 1, 1, ?, ?, ?)",
            (t1, t1, t1),
        )
        raw_conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, status, total_creators, success_count, works_upserted, started_at, finished_at, created_at) "
            "VALUES ('import', 'import', 'mock', 0, 'batch-B', 'completed', 1, 1, 1, ?, ?, ?)",
            (t2, t2, t2),
        )
        raw_conn.commit()
    finally:
        raw_conn.close()

    token = "TOK_R2_P0_02"
    headers = {"Authorization": f"Bearer {token}"}
    clk_up = ManualClock(datetime(2026, 12, 9, 15, 0, 0, tzinfo=SHANGHAI_TZ))
    app_up = create_app(
        config=AppConfig(
            data_dir=leg_dir,
            collector_mode="mock",
            l1_mode="mock",
            transcript_mode="mock",
            worker_api_token=token,
            enable_background_workers=False,
            enable_scheduler=False,
        ),
        clock=clk_up,
    )
    stale_payload_a = {
        "batch_id": "batch-A",
        # `observed_at` intentionally omitted!
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_up_1",
                "name": "UpUser",
                "followers": 20000,
                "posts": [{"id": "w_up_1", "title": "UpWork", "create_time": 1733600100, "likes": 100}],
            }
        ],
    }
    with TestClient(app_up) as up_client:
        for path, hdrs in (
            ("/api/v1/works/import", {}),
            ("/api/v1/sync/works", headers),
            ("/api/v1/sync/import", headers),
        ):
            r = up_client.post(path, headers=hdrs, json=stale_payload_a)
            assert r.status_code == 200
            assert r.json()["deduplicated_batch"] is True
        det = up_client.get("/api/v1/works/1").json()
        assert det["work"]["likes"] == 2000
        assert det["work"]["grade"] == "T2"
        assert len(det["snapshots"]) == 1 and det["snapshots"][0]["likes"] == 2000
        with app_up.state.container.db.read_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM analysis_queue WHERE work_id = 1 AND status = 'pending'").fetchone()[0] == 1

    # --- Part 2: Fresh DB cross-alias replay without `observed_at` + 3-stage separation ---
    clk_fresh = ManualClock(datetime(2026, 12, 9, 10, 0, 0, tzinfo=SHANGHAI_TZ))
    client, c = make_client(sub_dir="r2_p0_02_fresh", clock=clk_fresh, worker_api_token=token)

    shared_bid = "fresh-cross-alias-A"
    # Stage 1: creators sync with shared_bid
    rc = client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={
            "batch_id": shared_bid,
            "items": [{"platform": "douyin", "platform_id": "u_alias_1", "name": "AliasUser", "followers": 10000}],
        },
    )
    assert rc.status_code == 200 and rc.json()["deduplicated_batch"] is False

    # Stage 2: works sync A (likes=100, observed_at omitted) via `/api/v1/sync/works`
    base_posts = [
        {"id": f"w_base_{i}", "title": f"Base {i}", "create_time": 1733600000 + i, "likes": 100}
        for i in range(3)
    ]
    rw_a = client.post(
        "/api/v1/sync/works",
        headers=headers,
        json={
            "batch_id": shared_bid,
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_alias_1",
                    "name": "AliasUser",
                    "followers": 10000,
                    "posts": [*base_posts, {"id": "w_target", "title": "Target", "create_time": 1733600900, "likes": 100}],
                }
            ],
        },
    )
    assert rw_a.status_code == 200 and rw_a.json()["deduplicated_batch"] is False

    # Batch B (likes=2000, observed_at omitted) at 11:00 promotes `w_target` to T1 boom!
    clk_fresh.set_time(datetime(2026, 12, 9, 11, 0, 0, tzinfo=SHANGHAI_TZ))
    rw_b = client.post(
        "/api/v1/sync/works",
        headers=headers,
        json={
            "batch_id": "fresh-cross-alias-B",
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_alias_1",
                    "name": "AliasUser",
                    "followers": 10000,
                    "posts": [*base_posts, {"id": "w_target", "title": "Target", "create_time": 1733600900, "likes": 2000}],
                }
            ],
        },
    )
    assert rw_b.status_code == 200 and rw_b.json()["deduplicated_batch"] is False

    target_wid = next(
        w["id"]
        for w in client.get("/api/v1/works?include_demo=false").json()["items"]
        if w["platform_work_id"] == "w_target"
    )
    before_det = client.get(f"/api/v1/works/{target_wid}").json()
    assert before_det["work"]["likes"] == 2000 and before_det["work"]["grade"] == "T1"
    with c.db.read_connection() as conn:
        q_before = [dict(r) for r in conn.execute("SELECT id, task_type, status FROM analysis_queue WHERE work_id = ? ORDER BY id", (target_wid,)).fetchall()]
    assert len(q_before) == 2

    # Replay Batch A (likes=100, observed_at omitted!) at 12:00 across `/sync/import` AND `/works/import`
    clk_fresh.set_time(datetime(2026, 12, 9, 12, 0, 0, tzinfo=SHANGHAI_TZ))
    replay_a_body = {
        "batch_id": shared_bid,
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_alias_1",
                "name": "AliasUser",
                "followers": 10000,
                "posts": [*base_posts, {"id": "w_target", "title": "Target", "create_time": 1733600900, "likes": 100}],
            }
        ],
    }
    r_imp_sync = client.post("/api/v1/sync/import", headers=headers, json=replay_a_body)
    r_imp_mgmt = client.post("/api/v1/works/import", json=replay_a_body)
    assert r_imp_sync.status_code == 200 and r_imp_sync.json()["deduplicated_batch"] is True
    assert r_imp_mgmt.status_code == 200 and r_imp_mgmt.json()["deduplicated_batch"] is True

    after_det = client.get(f"/api/v1/works/{target_wid}").json()
    assert after_det["work"]["likes"] == 2000 and after_det["work"]["grade"] == "T1"
    assert after_det["snapshots"] == before_det["snapshots"]
    with c.db.read_connection() as conn:
        q_after = [dict(r) for r in conn.execute("SELECT id, task_type, status FROM analysis_queue WHERE work_id = ? ORDER BY id", (target_wid,)).fetchall()]
    assert q_after == q_before

    # Stage 3: transcripts stage with the same `shared_bid` still executes independently
    rt = client.post(
        "/api/v1/sync/transcripts",
        headers=headers,
        json={
            "batch_id": shared_bid,
            "items": [{"platform": "douyin", "platform_work_id": "w_target", "content": "Stage 3 transcript text"}],
        },
    )
    assert rt.status_code == 200 and rt.json()["deduplicated_batch"] is False and rt.json()["transcripts_synced"] == 1


def test_r2_p0_03_partial_batch_retry_without_observed_at_preserves_newer_batch_b_and_backfills_failed_once(
    make_client, monkeypatch
) -> None:
    """[R2-P0-03] 2-creator Batch A (omitting `observed_at`):
    - At T1 (Dec 9 10:00): Creator 1 writes likes=100 (`ordinary`), Creator 2 fails -> `completed_with_errors`;
    - At T2 (Dec 10 10:00): Batch B updates Creator 1 to followers=30000, likes=2000 (`T2` boom, new snapshot & queues);
    - At T3 (Dec 11 10:00): Retry original Batch A (omitting `observed_at`!):
      Creator 1 MUST preserve Batch B's followers (30000), work likes (2000), grade (`T2`), snapshots, and queues;
      Creator 2 MUST be backfilled exactly once with T1's persisted default observation timestamp.
    """
    clk = ManualClock(datetime(2026, 12, 9, 10, 0, 0, tzinfo=SHANGHAI_TZ))
    client, c = make_client(sub_dir="r2_p0_03", clock=clk)

    orig_ingest = c.ingestion_service.ingest_creator_batch
    fail_c2 = {"active": True}
    ingest_calls: list[str] = []

    def tracked_ingest(**kwargs):
        pid = str(kwargs.get("platform_id"))
        ingest_calls.append(pid)
        if pid == "u_partial_c2" and fail_c2["active"]:
            raise RuntimeError("transient_c2_network_reset")
        return orig_ingest(**kwargs)

    monkeypatch.setattr(c.ingestion_service, "ingest_creator_batch", tracked_ingest)

    c1_base = [{"id": f"c1_b_{i}", "title": f"C1B{i}", "create_time": 1733600000 + i, "likes": 100} for i in range(3)]
    c2_base = [{"id": f"c2_b_{i}", "title": f"C2B{i}", "create_time": 1733601000 + i, "likes": 100} for i in range(3)]

    batch_a_payload = {
        "batch_id": "batch-A-partial-no-obs",
        # `observed_at` omitted at batch, creator, and post levels!
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_partial_c1",
                "name": "Creator1_Old",
                "followers": 10000,
                "posts": [*c1_base, {"id": "c1_target", "title": "C1Target", "create_time": 1733600500, "likes": 100}],
            },
            {
                "platform": "douyin",
                "platform_id": "u_partial_c2",
                "name": "Creator2_Backfill",
                "followers": 20000,
                "posts": [*c2_base, {"id": "c2_target", "title": "C2Boom", "create_time": 1733601500, "likes": 5000}],
            },
        ],
    }

    # Step 1 (T1 = Dec 9 10:00): Batch A partially succeeds (C1 ok, C2 fails)
    r_a1 = client.post("/api/v1/works/import", json=batch_a_payload)
    assert r_a1.status_code == 200
    assert r_a1.json()["status"] == "completed_with_errors"
    assert r_a1.json()["creators_processed"] == 1 and r_a1.json()["error_count"] == 1

    # Step 2 (T2 = Dec 10 10:00): Batch B updates C1 to followers=30000, likes=2000 (T2 boom)
    clk.set_time(datetime(2026, 12, 10, 10, 0, 0, tzinfo=SHANGHAI_TZ))
    r_b = client.post(
        "/api/v1/works/import",
        json={
            "batch_id": "batch-B-newer-no-obs",
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_partial_c1",
                    "name": "Creator1_Newer_B",
                    "followers": 30000,
                    "posts": [*c1_base, {"id": "c1_target", "title": "C1Target_B", "create_time": 1733600500, "likes": 2000}],
                }
            ],
        },
    )
    assert r_b.status_code == 200 and r_b.json()["status"] == "completed"

    c1_wid = next(
        w["id"]
        for w in client.get("/api/v1/works?include_demo=false").json()["items"]
        if w["platform_work_id"] == "c1_target"
    )
    c1_before_retry = client.get(f"/api/v1/works/{c1_wid}").json()
    assert c1_before_retry["work"]["likes"] == 2000
    assert c1_before_retry["work"]["grade"] == "T1"
    assert [s["snapshot_date"] for s in c1_before_retry["snapshots"]] == ["2026-12-09", "2026-12-10"]
    assert c1_before_retry["snapshots"][-1]["likes"] == 2000

    # Step 3 (T3 = Dec 11 10:00): Clear fault and retry original Batch A (still omitting `observed_at`!)
    fail_c2["active"] = False
    ingest_calls.clear()
    clk.set_time(datetime(2026, 12, 11, 10, 0, 0, tzinfo=SHANGHAI_TZ))

    r_a2 = client.post("/api/v1/works/import", json=batch_a_payload)
    assert r_a2.status_code == 200
    a2_json = r_a2.json()
    assert a2_json["status"] == "completed"
    assert a2_json["deduplicated_batch"] is False
    assert a2_json["creators_processed"] == 1
    assert a2_json["creators_skipped_already_succeeded"] == 1
    assert a2_json["error_count"] == 0
    # Only C2 was ingested during retry!
    assert ingest_calls == ["u_partial_c2"]

    # Verify C1 account, work, snapshots, rating, and queues remain 100% at Batch B!
    creators_by_pid = {cr["platform_id"]: cr for cr in client.get("/api/v1/creators?include_demo=false").json()["items"]}
    assert creators_by_pid["u_partial_c1"]["followers"] == 30000
    assert creators_by_pid["u_partial_c1"]["name"] == "Creator1_Newer_B"
    c1_detail_api = client.get(f"/api/v1/creators/{creators_by_pid['u_partial_c1']['id']}").json()
    assert [s["snapshot_date"] for s in c1_detail_api["snapshots"]] == ["2026-12-10", "2026-12-09"]
    assert c1_detail_api["snapshots"][0]["followers"] == 30000

    c1_after_retry = client.get(f"/api/v1/works/{c1_wid}").json()
    assert c1_after_retry["work"]["likes"] == 2000
    assert c1_after_retry["work"]["grade"] == "T1"
    assert c1_after_retry["work"]["last_batch_id"] == "batch-B-newer-no-obs"
    assert c1_after_retry["snapshots"] == c1_before_retry["snapshots"]

    # Verify C2 was backfilled once using persisted first-claim timestamp T1 (2026-12-09)
    c2_wid = next(
        w["id"]
        for w in client.get("/api/v1/works?include_demo=false").json()["items"]
        if w["platform_work_id"] == "c2_target"
    )
    c2_det = client.get(f"/api/v1/works/{c2_wid}").json()
    assert c2_det["work"]["likes"] == 5000 and c2_det["work"]["grade"] == "T2"
    assert [s["snapshot_date"] for s in c2_det["snapshots"]] == ["2026-12-09"]


def test_r2_p0_04_opencli_sync_http200_partial_failure_defers_transcripts_and_resumes_to_completion(
    make_client, tmp_path: Path, monkeypatch
) -> None:
    """[R2-P0-04] When `/api/v1/sync/works` returns HTTP 200 `completed_with_errors` (or `running` in-progress claim):
    - `opencli_sync.py` MUST NOT send `/api/v1/sync/transcripts`, MUST NOT print `synced`, MUST keep `completed=false`
      with recoverable `batch_id`/`observed_at` and `last_error` in `--state-file`, and MUST exit with code `1`;
    - Re-running with the same `--state-file` after fault recovery skips `creators`, backfills ONLY the failed creator's works,
      executes deferred `transcripts`, marks `completed=true`, and exits `0` with all 12 works and 1 transcript persisted.
    """
    mod = _load_opencli_sync_module()
    token = "TOK_R2_P0_04"
    client, c = make_client(sub_dir="r2_p0_04", worker_api_token=token)
    monkeypatch.setenv("WORKER_API_TOKEN", token)

    # Also verify active `running` batch claim exposes real `status: "running", in_progress: True` instead of `"ok"`
    with c.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, status, total_creators, started_at, created_at) "
            "VALUES ('sync:creators', 'sync', 'mock', 0, 'inflight-running-batch', 'running', 1, '2026-12-09T10:00:00+08:00', '2026-12-09T10:00:00+08:00')"
        )
    running_resp = client.post(
        "/api/v1/sync/creators",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "batch_id": "inflight-running-batch",
            "items": [{"platform": "douyin", "platform_id": "dy_run_1", "name": "RunUser", "followers": 1000}],
        },
    )
    assert running_resp.status_code == 200
    assert running_resp.json()["status"] == "running" and running_resp.json()["in_progress"] is True
    assert mod._is_stage_terminal_success(200, running_resp.json()) is False

    # Inject transient write failure ONLY on `youtube` creator during `works` import (creators stage succeeds!)
    orig_ingest = c.ingestion_service.ingest_creator_batch
    fail_yt_works = {"active": True}
    ingested_work_platforms: list[str] = []

    def flaky_yt_works_ingest(**kwargs):
        posts = kwargs.get("posts") or []
        if posts:
            ingested_work_platforms.append(str(kwargs.get("platform")))
            if kwargs.get("platform") == "youtube" and fail_yt_works["active"]:
                raise RuntimeError("transient_youtube_sqlite_io_fault")
        return orig_ingest(**kwargs)

    monkeypatch.setattr(c.ingestion_service, "ingest_creator_batch", flaky_yt_works_ingest)

    http_calls: list[str] = []

    def bridge_post(url: str, tok: str, payload: dict, timeout: float = 30.0):
        path = "/api/" + url.split("/api/", 1)[1]
        http_calls.append(path)
        resp = client.post(path, headers={"Authorization": f"Bearer {tok}"}, json=payload)
        return resp.status_code, resp.json()

    monkeypatch.setattr(mod, "post_sync_json", bridge_post)

    state_file = tmp_path / "opencli_r2_p0_04_state.json"
    out1, err1 = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out1)
    monkeypatch.setattr(sys, "stderr", err1)

    # Run 1: `/sync/works` returns HTTP 200 `completed_with_errors` (2 creators succeeded, 1 youtube failed)
    rc1 = mod.main(
        [
            "--fixture",
            str(UPSTREAM_FIXTURE_PATH),
            "--server",
            "http://local-radar",
            "--state-file",
            str(state_file),
        ]
    )
    assert rc1 == 1
    assert out1.getvalue() == ""
    assert "completed_with_errors" in err1.getvalue()
    assert token not in err1.getvalue()
    # Transcripts stage MUST have been deferred!
    assert http_calls == ["/api/v1/sync/creators", "/api/v1/sync/works"]

    st1 = json.loads(state_file.read_text(encoding="utf-8"))
    assert st1["completed"] is False
    assert st1["stages"] == {"creators": True, "works": False, "transcripts": False}
    assert st1["last_error"]["stage"] == "works"
    assert st1["last_error"]["http_status"] == 200
    assert st1["last_error"]["response"]["status"] == "completed_with_errors"
    saved_bid = st1["batch_id"]
    saved_obs = st1["observed_at"]

    # Clear fault and re-run with exact same `--state-file`
    fail_yt_works["active"] = False
    ingested_work_platforms.clear()
    http_calls.clear()
    out2, err2 = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out2)
    monkeypatch.setattr(sys, "stderr", err2)

    rc2 = mod.main(
        [
            "--fixture",
            str(UPSTREAM_FIXTURE_PATH),
            "--server",
            "http://local-radar",
            "--state-file",
            str(state_file),
        ]
    )
    assert rc2 == 0, f"Expected rc2==0, stderr={err2.getvalue()}"
    # `creators` skipped, ONLY `works` + deferred `transcripts` called, and ONLY missing `youtube` works backfilled!
    assert http_calls == ["/api/v1/sync/works", "/api/v1/sync/transcripts"]
    assert ingested_work_platforms == ["youtube"]

    summary2 = json.loads(out2.getvalue())
    assert summary2["status"] == "synced"
    assert summary2["batch_id"] == saved_bid and summary2["observed_at"] == saved_obs
    assert summary2["works_sync"]["status"] == "completed"
    assert summary2["works_sync"]["creators_processed"] == 1
    assert summary2["works_sync"]["creators_skipped_already_succeeded"] == 2
    assert summary2["transcripts_sync"]["status"] == "ok"
    assert summary2["transcripts_sync"]["transcripts_synced"] == 1

    st2 = json.loads(state_file.read_text(encoding="utf-8"))
    assert st2["completed"] is True
    assert st2["stages"] == {"creators": True, "works": True, "transcripts": True}

    all_works = client.get("/api/v1/works?include_demo=false&page_size=50").json()
    assert all_works["total"] == 12
    yt_boom_id = next(w["id"] for w in all_works["items"] if w["platform_work_id"] == "yt_oc_vboom")
    assert "Welcome back to OpenCLI YT Lab." in client.get(f"/api/v1/works/{yt_boom_id}").json()["transcript"]["content"]


def test_r2_p0_05_stage_c_corrupted_completion_day_ledger_restore_and_replay_enforces_daily_max_count(
    make_client,
) -> None:
    """[R2-P0-05] Cross-day Stage C when completion-day ledger is corrupted:
    1. Day 1 (`2026-12-09`) reserves `R1`;
    2. Day 2 (`2026-12-10`) has a corrupted ledger row: Stage C settles Day 1 cost, completes the queue item,
       persists an independent completion voucher, and preserves Day 2 corrupted ledger raw bytes untouched;
    3. Restoring Day 2 ledger to its valid pre-completion JSON (`completed_count=0`, `daily_max_count=1`) and
       replaying Stage C with the same `(reservation_date, reservation_id)` deduplicates cost while backfilling
       Day 2 `completed_count` to `1` once;
    4. Any new Stage A admission or manual trigger on Day 2 is strictly blocked (`l1_quota_exhausted`) with ZERO paid calls.
    """
    clk = ManualClock(datetime(2026, 12, 9, 23, 59, 50, tzinfo=SHANGHAI_TZ))
    client, c = make_client(
        sub_dir="r2_p0_05",
        clock=clk,
        l1_mode="live",
        deepseek_api_key="sk_local_only_r2_p0_05",
    )
    client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.05",
        },
    )
    base_l1_cfg = client.get("/api/v1/settings").json()["config"]["l1"]
    client.put("/api/v1/settings", json={"l1": {**base_l1_cfg, "daily_max_count": 1}})

    paid_calls = {"count": 0}

    class ZeroNetworkGuardClient:
        def complete(self, messages, *, model: str, max_output_tokens: int = 512):
            paid_calls["count"] += 1
            raise AssertionError("No live paid call should execute during Stage A/C replay test")

    c.l1_service._live_client_factory = lambda _snap: ZeroNetworkGuardClient()

    w1_id = _seed_single_boom(c, cid="u_c_d1", wid="w_c_d1", observed_at="2026-12-09T23:50:00+08:00")
    with c.db.read_connection() as conn:
        q1_id = int(
            conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w1_id,)).fetchone()["id"]
        )

    # Day 1 Stage A reservation
    res_d1 = c.l1_service.reserve_stage_a(target_queue_id=q1_id)
    assert res_d1 is not None and res_d1.allowed is True
    assert res_d1.reservation_date == "2026-12-09"

    # Cross midnight to Day 2 (`2026-12-10`) and seed a corrupted Day 2 ledger
    clk.set_time(datetime(2026, 12, 10, 0, 0, 10, tzinfo=SHANGHAI_TZ))
    valid_pre_completion_d2 = json.dumps(
        {
            "date": "2026-12-10",
            "usage_contract_violated": False,
            "reconciliation_hold": False,
            "reconciled_gap_pico_usd": 0,
            "completed_count": 0,
            "completed_reservations": [],
            "calls": [],
        },
        ensure_ascii=False,
    )
    corrupted_d2_raw = '{"date":"2026-12-10","corrupted_truncated_ledger":true}'
    with c.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            ("l1_daily_ledger:2026-12-10", corrupted_d2_raw, "2026-12-10T00:00:01+08:00"),
        )

    raw_ok = L1RawCallResponse(
        raw_content='{"summary":"CrossDayBadLedger","factors":["F1"],"confidence":0.88,"caveats":[],"life":"长青","life_reason":"R"}',
        model_name="deepseek-flash",
        source="live",
        prompt_tokens=300,
        completion_tokens=120,
        has_valid_usage=True,
    )
    settle_1 = c.l1_service.settle_stage_c(
        queue_id=res_d1.queue_id,
        reservation_date=str(res_d1.reservation_date),
        reservation_id=str(res_d1.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert settle_1["status"] == "completed"
    assert settle_1["completion_ledger_corrupted"] is True

    # Corrupted Day 2 raw ledger bytes MUST remain untouched!
    with c.db.read_connection() as conn:
        raw_now = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'l1_daily_ledger:2026-12-10'"
        ).fetchone()[0]
        assert raw_now == corrupted_d2_raw

    # Restore Day 2 ledger to its valid pre-completion record (`completed_count=0`)
    with c.db.write_transaction() as conn:
        conn.execute(
            "UPDATE app_settings SET value_json = ? WHERE key = 'l1_daily_ledger:2026-12-10'",
            (valid_pre_completion_d2,),
        )

    # Replay Stage C with exact same `(reservation_date, reservation_id)` -> deduplicates cost & backfills completed_count=1 once!
    replay_1 = c.l1_service.settle_stage_c(
        queue_id=res_d1.queue_id,
        reservation_date=str(res_d1.reservation_date),
        reservation_id=str(res_d1.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert replay_1["duplicate"] is True
    assert replay_1["reconciled_completion_count"] is True

    # Second replay MUST NOT double-increment `completed_count`
    replay_2 = c.l1_service.settle_stage_c(
        queue_id=res_d1.queue_id,
        reservation_date=str(res_d1.reservation_date),
        reservation_id=str(res_d1.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert replay_2["duplicate"] is True
    assert replay_2["reconciled_completion_count"] is False

    led_d1 = c.l1_service.get_today_ledger_summary("2026-12-09")
    led_d2 = c.l1_service.get_today_ledger_summary("2026-12-10")
    assert led_d1["total_committed_usd"].startswith("0.050000") and led_d1["completed_count"] == 0
    assert led_d2["total_committed_usd"].startswith("0.000000") and led_d2["completed_count"] == 1

    with c.db.read_connection() as conn:
        persisted_d2 = json.loads(
            conn.execute("SELECT value_json FROM app_settings WHERE key = 'l1_daily_ledger:2026-12-10'").fetchone()[0]
        )
        assert persisted_d2["completed_count"] == 1
        assert persisted_d2["completed_reservations"] == [str(res_d1.reservation_id)]

    # New Day 2 task MUST be blocked by `daily_max_count=1` (`l1_quota_exhausted`)!
    clk.set_time(datetime(2026, 12, 10, 9, 0, 0, tzinfo=SHANGHAI_TZ))
    w2_id = _seed_single_boom(c, cid="u_c_d2", wid="w_c_d2", observed_at="2026-12-10T09:00:00+08:00")
    with c.db.read_connection() as conn:
        q2_id = int(
            conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w2_id,)).fetchone()["id"]
        )
    res_d2 = c.l1_service.reserve_stage_a(target_queue_id=q2_id)
    assert res_d2 is not None and res_d2.allowed is False and res_d2.block_reason == "l1_quota_exhausted"

    manual_d2 = client.post(f"/api/v1/works/{w2_id}/analyze/l1")
    assert manual_d2.status_code == 429 and manual_d2.json()["blocked"] == "l1_quota_exhausted"
    assert paid_calls["count"] == 0

    # Also verify reverse recovery order: even if `l1_completion_vouchers` is wiped and Day 2 ledger is restored
    # to `completed_count=0` (`daily_max_count=2`), running `reserve_stage_a` FIRST reconstructs `R1` from
    # `analysis_queue` once, and subsequent `settle_stage_c` replay NEVER double-counts `R1`!
    client.put("/api/v1/settings", json={"l1": {**base_l1_cfg, "daily_max_count": 1}})
    with c.db.write_transaction() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = 'l1_completion_vouchers:2026-12-10'")
        conn.execute(
            "UPDATE app_settings SET value_json = ? WHERE key = 'l1_daily_ledger:2026-12-10'",
            (valid_pre_completion_d2,),
        )
        conn.execute("UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL WHERE id = ?", (q2_id,))

    res_d2_first = c.l1_service.reserve_stage_a(target_queue_id=q2_id)
    assert res_d2_first is not None and res_d2_first.allowed is False and res_d2_first.block_reason == "l1_quota_exhausted"

    replay_after_stage_a = c.l1_service.settle_stage_c(
        queue_id=res_d1.queue_id,
        reservation_date=str(res_d1.reservation_date),
        reservation_id=str(res_d1.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert replay_after_stage_a["duplicate"] is True
    assert replay_after_stage_a["reconciled_completion_count"] is False
    assert c.l1_service.get_today_ledger_summary("2026-12-10")["completed_count"] == 1
    assert paid_calls["count"] == 0


def test_r2_p1_01_douyin_profile_same_nickname_different_uid_and_nickname_only_preserve_known_followers(
    make_client,
) -> None:
    """[R2-P1-01] `opencli douyin profile` returns the logged-in user's own account (`uid=999999`, `nickname=同名AI博主`, `follower_count=77777`).
    - Different UID + identical nickname (`expected_uid=111111`, `name=同名AI博主`) MUST NOT attach `77777` and MUST preserve known followers;
    - Nickname-only (`expected_uid=""`, `name=同名AI博主`, no `sec_uid` in profile) MUST NOT attach `77777` and MUST preserve known followers;
    - Only verifiable identical `uid` or `sec_uid` (without conflict) merges profile `77777`.
    """
    mod = _load_opencli_sync_module()
    token = "TOK_R2_P1_01"
    client, _c = make_client(sub_dir="r2_p1_01", worker_api_token=token)
    headers = {"Authorization": f"Bearer {token}"}

    # Pre-seed known followers in DB for both creators sharing the same display nickname
    client.post(
        "/api/v1/creators",
        json={
            "platform": "douyin",
            "platform_id": "MS4wLjABAAAA_diff_uid_same_nick",
            "name": "同名AI博主",
            "followers": 12000,
        },
    )
    client.post(
        "/api/v1/creators",
        json={
            "platform": "douyin",
            "platform_id": "MS4wLjABAAAA_nick_only_target",
            "name": "同名AI博主",
            "followers": 24000,
        },
    )

    logged_in_profile_env = {
        "ok": True,
        "data": [
            {
                "uid": "999999",
                "nickname": "同名AI博主",
                "follower_count": 77777,
                "following_count": 12,
                "aweme_count": 30,
            }
        ],
    }
    videos_env = {
        "ok": True,
        "data": [
            {"index": 1, "aweme_id": "745001", "title": "Base1", "duration": 30, "digg_count": 100},
            {"index": 2, "aweme_id": "745002", "title": "Base2", "duration": 30, "digg_count": 100},
            {"index": 3, "aweme_id": "745003", "title": "Base3", "duration": 30, "digg_count": 100},
            {"index": 4, "aweme_id": "745099", "title": "TestM", "duration": 60, "digg_count": 1200},
        ],
    }

    # Case 1: Different UID (`111111` != `999999`) + identical nickname -> followers MUST be None (or fallback_followers)
    c_diff_uid, posts_diff = mod.parse_douyin_opencli(
        "MS4wLjABAAAA_diff_uid_same_nick",
        videos_env,
        logged_in_profile_env,
        anchor_epoch=1733700000,
        fallback_name="同名AI博主",
        expected_uid="111111",
    )
    assert c_diff_uid["followers"] is None

    c_diff_with_fb, _ = mod.parse_douyin_opencli(
        "MS4wLjABAAAA_diff_uid_same_nick",
        videos_env,
        logged_in_profile_env,
        anchor_epoch=1733700000,
        fallback_name="同名AI博主",
        fallback_followers=12000,
        expected_uid="111111",
    )
    assert c_diff_with_fb["followers"] == 12000

    # Case 2: Nickname-only (`expected_uid=""`) -> followers MUST be None (never 77777!)
    c_nick_only, _ = mod.parse_douyin_opencli(
        "MS4wLjABAAAA_nick_only_target",
        videos_env,
        logged_in_profile_env,
        anchor_epoch=1733700000,
        fallback_name="同名AI博主",
        expected_uid="",
    )
    assert c_nick_only["followers"] is None

    # Case 3: Matching UID (`999999`) -> followers=77777; conflicting UID + matching sec_uid -> rejected!
    c_same_uid, _ = mod.parse_douyin_opencli(
        "MS4wLjABAAAA_logged_in_self01",
        videos_env,
        logged_in_profile_env,
        anchor_epoch=1733700000,
        fallback_name="OtherName",
        expected_uid="999999",
    )
    assert c_same_uid["followers"] == 77777

    c_conflict, _ = mod.parse_douyin_opencli(
        "MS4wLjABAAAA_conflict_target1",
        videos_env,
        {
            "ok": True,
            "data": [{"uid": "999999", "sec_uid": "MS4wLjABAAAA_conflict_target1", "nickname": "同名AI博主", "follower_count": 77777}],
        },
        anchor_epoch=1733700000,
        expected_uid="111111",
    )
    assert c_conflict["followers"] is None

    # Push Case 1 & Case 2 to backend and assert DB followers (12000 & 24000) and M-value denominator are preserved!
    client.post(
        "/api/v1/sync/creators",
        headers=headers,
        json={"batch_id": "dy-id-b1", "observed_at": "2026-12-09T16:00:00+08:00", "items": [c_diff_uid, c_nick_only]},
    )
    client.post(
        "/api/v1/sync/works",
        headers=headers,
        json={
            "batch_id": "dy-id-b1",
            "observed_at": "2026-12-09T16:00:00+08:00",
            "creators": [{**c_diff_uid, "posts": posts_diff}],
        },
    )
    creators_db = {cr["platform_id"]: cr for cr in client.get("/api/v1/creators?platform=douyin&include_demo=false").json()["items"]}
    assert creators_db["MS4wLjABAAAA_diff_uid_same_nick"]["followers"] == 12000
    assert creators_db["MS4wLjABAAAA_nick_only_target"]["followers"] == 24000
    boom_w = next(w for w in client.get("/api/v1/works?platform=douyin&include_demo=false").json()["items"] if w["platform_work_id"] == "745099")
    # M = 1200 / 12000 = 0.10 (NOT 1200 / 77777 = 0.0154!)
    assert abs(float(boom_w["m_value"]) - 0.10) < 1e-6


def test_r2_p1_02_sync_transcripts_before_works_partial_missing_and_manual_preservation(
    make_client,
) -> None:
    """[R2-P1-02] Verify `/api/v1/sync/transcripts` across:
    1. Transcripts arriving BEFORE works (`missing_works=1` -> NOT marked completed; after work arrives, same `batch_id` writes transcript & completes);
    2. Partial missing works (1 work present, 1 missing -> `completed_with_errors`; after 2nd work arrives, same `batch_id` backfills 2nd & completes);
    3. Manual transcript on target work -> `preserved_manual=1`, `error_count=0`, marked completed without overwriting manual content.
    """
    token = "TOK_R2_P1_02"
    client, _c = make_client(sub_dir="r2_p1_02", worker_api_token=token)
    headers = {"Authorization": f"Bearer {token}"}

    # --- Scenario 1: Transcripts arrive BEFORE work ---
    early_payload = {
        "batch_id": "tr-before-work-B1",
        "items": [{"platform": "youtube", "platform_work_id": "yt_late_w1", "content": "Early arrived subtitle text"}],
    }
    r1 = client.post("/api/v1/sync/transcripts", headers=headers, json=early_payload)
    assert r1.status_code == 200
    assert r1.json()["status"] == "failed"
    assert r1.json()["missing_works"] == 1 and r1.json()["error_count"] == 1
    assert r1.json()["deduplicated_batch"] is False

    # Now import `yt_late_w1`
    client.post(
        "/api/v1/sync/works",
        headers=headers,
        json={
            "batch_id": "work-arrive-B1",
            "creators": [
                {
                    "platform": "youtube",
                    "platform_id": "UC_tr_dep",
                    "name": "TrDepYT",
                    "followers": 10000,
                    "posts": [{"id": "yt_late_w1", "title": "LateWork1", "views": 1500, "likes": 120, "work_url": "https://www.youtube.com/watch?v=yt_late_w1"}],
                }
            ],
        },
    )

    # Replay exact same transcript batch `tr-before-work-B1` -> writes transcript & marks completed!
    r2 = client.post("/api/v1/sync/transcripts", headers=headers, json=early_payload)
    assert r2.status_code == 200
    assert r2.json()["status"] == "ok"
    assert r2.json()["deduplicated_batch"] is False
    assert r2.json()["transcripts_synced"] == 1 and r2.json()["missing_works"] == 0 and r2.json()["error_count"] == 0

    w1_id = next(w["id"] for w in client.get("/api/v1/works?include_demo=false").json()["items"] if w["platform_work_id"] == "yt_late_w1")
    assert client.get(f"/api/v1/works/{w1_id}").json()["transcript"]["content"] == "Early arrived subtitle text"

    # Third replay is now terminally deduplicated
    r3 = client.post("/api/v1/sync/transcripts", headers=headers, json=early_payload)
    assert r3.status_code == 200 and r3.json()["status"] == "ok" and r3.json()["deduplicated_batch"] is True

    # --- Scenario 2: Partial missing works (yt_late_w1 exists, yt_late_w2 missing) ---
    partial_tr_payload = {
        "batch_id": "tr-partial-missing-B2",
        "items": [
            {"platform": "youtube", "platform_work_id": "yt_late_w1", "content": "Updated W1 subtitle"},
            {"platform": "youtube", "platform_work_id": "yt_late_w2", "content": "Backfilled W2 subtitle"},
        ],
    }
    p1 = client.post("/api/v1/sync/transcripts", headers=headers, json=partial_tr_payload)
    assert p1.status_code == 200
    assert p1.json()["status"] == "completed_with_errors"
    assert p1.json()["transcripts_synced"] == 1 and p1.json()["missing_works"] == 1 and p1.json()["error_count"] == 1

    # Import missing `yt_late_w2`
    client.post(
        "/api/v1/sync/works",
        headers=headers,
        json={
            "batch_id": "work-arrive-B2",
            "creators": [
                {
                    "platform": "youtube",
                    "platform_id": "UC_tr_dep",
                    "name": "TrDepYT",
                    "followers": 10000,
                    "posts": [{"id": "yt_late_w2", "title": "LateWork2", "views": 2000, "likes": 180, "work_url": "https://www.youtube.com/watch?v=yt_late_w2"}],
                }
            ],
        },
    )
    p2 = client.post("/api/v1/sync/transcripts", headers=headers, json=partial_tr_payload)
    assert p2.status_code == 200
    assert p2.json()["status"] == "ok"
    assert p2.json()["transcripts_synced"] == 1
    assert p2.json()["skipped_already_succeeded"] == 1
    assert p2.json()["missing_works"] == 0 and p2.json()["error_count"] == 0

    w2_id = next(w["id"] for w in client.get("/api/v1/works?include_demo=false").json()["items"] if w["platform_work_id"] == "yt_late_w2")
    assert client.get(f"/api/v1/works/{w2_id}").json()["transcript"]["content"] == "Backfilled W2 subtitle"

    # --- Scenario 3: Manual transcript preservation marks batch completed cleanly ---
    client.put(f"/api/v1/works/{w2_id}/transcript", json={"content": "人工精校不可覆盖逐字稿"})
    m1 = client.post(
        "/api/v1/sync/transcripts",
        headers=headers,
        json={
            "batch_id": "tr-manual-keep-B3",
            "items": [{"platform": "youtube", "platform_work_id": "yt_late_w2", "content": "Machine overwrite attempt"}],
        },
    )
    assert m1.status_code == 200
    assert m1.json()["status"] == "ok"
    assert m1.json()["preserved_manual"] == 1 and m1.json()["missing_works"] == 0 and m1.json()["error_count"] == 0
    assert client.get(f"/api/v1/works/{w2_id}").json()["transcript"]["content"] == "人工精校不可覆盖逐字稿"

    m2 = client.post(
        "/api/v1/sync/transcripts",
        headers=headers,
        json={
            "batch_id": "tr-manual-keep-B3",
            "items": [{"platform": "youtube", "platform_work_id": "yt_late_w2", "content": "Machine overwrite attempt"}],
        },
    )
    assert m2.status_code == 200 and m2.json()["deduplicated_batch"] is True


def test_r2_p1_03_and_r2_p2_01_docker_script_bcrypt_quoting_env_isolation_and_strict_xml_plist(
    tmp_path: Path,
) -> None:
    """[R2-P1-03] & [R2-P2-01]:
    1. `deploy/launchd/com.viralradar.l2worker.plist` parses cleanly under strict XML 1.0 (`plistlib.loads`, `ElementTree`, `xmllint`);
    2. `scripts/verify_docker_ac16.sh` isolates caller-exported `WORKER_API_TOKEN` / `BASIC_AUTH_HASH` / `PROXY_HTTPS_PORT`
       and single-quotes 60-char bcrypt hashes whose salt starts with ASCII letters (`$2a$14$AbCdEfGhIjKlMnOpQ...`)
       so Docker Compose `.env` variable interpolation NEVER truncates 60 chars to 43 chars.
    """
    # 1) Strict XML 1.0 & plistlib validation ([R2-P2-01])
    plist_path = REPO_ROOT / "deploy" / "launchd" / "com.viralradar.l2worker.plist"
    raw_plist = plist_path.read_bytes()
    parsed_plist = plistlib.loads(raw_plist)
    assert parsed_plist["Label"] == "com.viralradar.l2worker"
    ET.fromstring(raw_plist.decode("utf-8"))
    if Path("/usr/bin/xmllint").is_file():
        xm = subprocess.run(["/usr/bin/xmllint", "--noout", str(plist_path)], capture_output=True, text=True)
        assert xm.returncode == 0, xm.stderr

    # 2) Shell syntax check + real execution of step [1/7] of `scripts/verify_docker_ac16.sh`
    #    against a Compose-compatible `.env` parser shim (reproducing `$AbCd...` unquoted 43-char truncation!)
    script_path = REPO_ROOT / "scripts" / "verify_docker_ac16.sh"
    sh_chk = subprocess.run(["/bin/sh", "-n", str(script_path)], capture_output=True, text=True)
    assert sh_chk.returncode == 0, sh_chk.stderr

    shim_bin = tmp_path / "shim_bin"
    shim_bin.mkdir(parents=True, exist_ok=True)
    docker_shim = shim_bin / "docker"
    # This shim implements official `compose-go/dotenv` single-quote literal vs unquoted/double-quoted `$VAR` interpolation
    # and OS env precedence over `--env-file`, failing `docker info` after step [1/7] so we inspect resolved step [1/7] output!
    docker_shim.write_text(
        """#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["info"]:
    sys.exit(1)
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.39.4-shim")
    sys.exit(0)
if not args or args[0] != "compose":
    sys.exit(1)

env_file = None
compose_files = []
i = 1
while i < len(args):
    if args[i] == "--env-file":
        env_file = Path(args[i + 1])
        i += 2
    elif args[i] == "-f":
        compose_files.append(args[i + 1])
        i += 2
    elif args[i] == "-p":
        i += 2
    else:
        i += 1

if "down" in args:
    sys.exit(0)

# Official Compose dotenv rules: single-quoted values are literal; unquoted/double-quoted expand $VAR; OS env overrides!
file_env = {}
if env_file and env_file.is_file():
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
            val = v[1:-1]  # STRICT LITERAL: no $ expansion!
        else:
            if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
                v = v[1:-1]
            val = re.sub(r"\\$([A-Za-z_][A-Za-z0-9_]*)", lambda m: os.environ.get(m.group(1), file_env.get(m.group(1), "")), v)
        file_env[k] = val

def get_var(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    val = file_env.get(name, "")
    return val if val != "" else default

def get_var_allow_empty(name: str) -> str:
    if name in os.environ:
        return os.environ[name]
    return file_env.get(name, "")

if "--environment" in args:
    for ek, ev in sorted(file_env.items()):
        actual = os.environ.get(ek, ev)
        print(f"{ek}={actual}")
    sys.exit(0)

is_acme = any("acme" in f for f in compose_files)
is_upstream = any("upstream-tls" in f for f in compose_files)
if is_acme:
    ports = [{"host_ip": "0.0.0.0", "published": "80", "target": 80}, {"host_ip": "0.0.0.0", "published": "443", "target": 443}]
elif is_upstream:
    ports = [{"host_ip": "127.0.0.1", "published": get_var("PROXY_HTTP_PORT", "8080"), "target": 80}]
else:
    ports = [{"host_ip": get_var("PROXY_BIND_ADDR", "0.0.0.0"), "published": get_var("PROXY_HTTPS_PORT", "8443"), "target": 443}]

def compose_escape(s: str) -> str:
    # Official Compose v2.39.4 serializes literal `$` as `$$` in `config --format json`
    return s.replace("$", "$$")

out = {
    "services": {
        "proxy": {
            "ports": ports,
            "environment": {
                "BASIC_AUTH_USER": compose_escape(get_var("BASIC_AUTH_USER", "admin")),
                "BASIC_AUTH_HASH": compose_escape(get_var_allow_empty("BASIC_AUTH_HASH")),
            },
        },
        "backend": {
            "ports": [],
            "environment": {
                "WORKER_API_TOKEN": compose_escape(get_var_allow_empty("WORKER_API_TOKEN")),
            },
        },
        "backup": {"ports": []},
    }
}
print(json.dumps(out))
""",
        encoding="utf-8",
    )
    docker_shim.chmod(0o755)

    hostile_env = dict(os.environ)
    hostile_env["PATH"] = f"{shim_bin}:{hostile_env.get('PATH', '')}"
    hostile_env["WORKER_API_TOKEN"] = "CALLER_EXPORTED_TOKEN_SHOULD_BE_UNSET"
    hostile_env["BASIC_AUTH_HASH"] = "CALLER_EXPORTED_HASH_SHOULD_BE_UNSET"
    hostile_env["PROXY_HTTPS_PORT"] = "9999"

    run_res = subprocess.run(
        ["/bin/sh", str(script_path)],
        cwd=str(REPO_ROOT),
        env=hostile_env,
        capture_output=True,
        text=True,
    )
    # Step [1/7] (which embeds `$2a$14$AbCdEfGhIjKlMnOpQrStUu...` salt starting with ASCII letters!) MUST pass
    # before exiting 127 at the live `docker info` daemon check!
    assert run_res.returncode == 127, f"stdout={run_res.stdout}\nstderr={run_res.stderr}"
    assert "Port isolation and literal 60-char bcrypt / empty WORKER_API_TOKEN resolution verified." in run_res.stdout
