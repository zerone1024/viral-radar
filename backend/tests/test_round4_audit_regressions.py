from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any

from fastapi.testclient import TestClient

from app.analyzers.l1_mock import L1RawCallResponse
from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import ManualClock, SHANGHAI_TZ
from app.core.config import AppConfig
from app.db.sqlite import SCHEMA_SQL_PATH
from app.main import create_app
from tests.conftest import REPO_ROOT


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
    cid: str = "u_r4",
    wid: str = "w_r4_boom",
    followers: int = 20_000,
    boom_likes: int = 4_500,
    observed_at: str = "2026-12-09T14:00:00+08:00",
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


def test_r3_p0_01_upgrade_7fbde98_db_with_live_unique_index_and_32f771d_db_twice_reentrant(
    tmp_path: Path,
) -> None:
    """[R3-P0-01] Verify upgrade & consecutive 2-boot re-entrancy on BOTH:
    1. A `7fbde98` database that ALREADY has `idx_scan_log_unique_batch_claim` AND holds multiple `completed`/`running`
       rows for the SAME `batch_id` across `7fbde98` alias scopes (`/sync/works` -> `'sync:works'`,
       `/sync/import` -> `'sync:import'`, `/works/import` -> `'mgmt:works_import'`, plus `'sync:creators'` &
       `'mgmt:creators_import'`);
    2. A `32f771d` database without `idx_scan_log_unique_batch_claim` containing duplicate `'import'` `completed` rows.
    Asserts zero `IntegrityError` across two consecutive startups, zero audit/business row deletion, and zero-side-effect
    deduplication when replaying the batch across all equivalent endpoints.
    """
    # --- 1) `7fbde98` DB with live `idx_scan_log_unique_batch_claim` ---
    dir_7fb = tmp_path / "r3_p0_01_7fbde98"
    dir_7fb.mkdir(parents=True, exist_ok=True)
    db_7fb = dir_7fb / "viral_radar.db"

    ddl_7fb = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    conn = sqlite3.connect(str(db_7fb))
    try:
        conn.executescript(ddl_7fb)
        # Confirm `idx_scan_log_unique_batch_claim` is already live BEFORE inserting `7fbde98` rows!
        idx_row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'idx_scan_log_unique_batch_claim'"
        ).fetchone()
        assert idx_row is not None

        t1 = "2026-12-08T10:00:00.000000+08:00"
        t2 = "2026-12-08T10:05:00.000000+08:00"
        conn.execute(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, followers, tier, is_active, last_observed_at, created_at, updated_at) "
            "VALUES (1, 0, 'douyin', 'dy_7fb_u1', 'User7fb', 20000, 'B', 1, ?, ?, ?)",
            (t2, t1, t2),
        )
        conn.execute(
            "INSERT INTO works(id, is_demo, is_protected_asset, creator_id, platform, platform_work_id, "
            "author_name_snapshot, author_platform_id_snapshot, title, content_type, create_time, likes, "
            "grade, is_frozen, last_observed_at, last_batch_id, created_at, updated_at) "
            "VALUES (1, 0, 1, 1, 'douyin', 'w_7fb_1', 'User7fb', 'dy_7fb_u1', 'AssetWork', '视频', "
            "1733600100, 4800, 'T2', 1, ?, 'batch-B', ?, ?)",
            (t2, t1, t2),
        )
        # Same batch 'batch-A' completed on `/sync/works` AND `/sync/import`, plus running on `/works/import`
        conn.execute(
            "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, works_upserted, booms_found, started_at, finished_at, created_at) "
            "VALUES (1, 'sync:works', 'sync', 'mock', 0, 'batch-A', 'completed', 1, 1, 1, 0, ?, ?, ?)",
            (t1, t1, t1),
        )
        conn.execute(
            "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, works_upserted, booms_found, started_at, finished_at, created_at) "
            "VALUES (2, 'sync:import', 'sync', 'mock', 0, 'batch-A', 'completed', 1, 1, 1, 0, ?, ?, ?)",
            (t1, t1, t1),
        )
        conn.execute(
            "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, started_at, created_at) "
            "VALUES (3, 'mgmt:works_import', 'import', 'mock', 0, 'batch-A', 'running', 1, ?, ?)",
            (t1, t1),
        )
        # Same creator batch 'creator-C' completed on `/sync/creators` AND `/creators/import`
        conn.execute(
            "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, started_at, finished_at, created_at) "
            "VALUES (4, 'sync:creators', 'sync', 'mock', 0, 'creator-C', 'completed', 1, 1, ?, ?, ?)",
            (t1, t1, t1),
        )
        conn.execute(
            "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, started_at, finished_at, created_at) "
            "VALUES (5, 'mgmt:creators_import', 'import', 'mock', 0, 'creator-C', 'completed', 1, 1, ?, ?, ?)",
            (t1, t1, t1),
        )
        conn.commit()
    finally:
        conn.close()

    tok = "TOK_R3_P0_01"
    hdrs = {"Authorization": f"Bearer {tok}"}

    def _boot_and_verify_7fb() -> list[dict[str, Any]]:
        app = create_app(
            config=AppConfig(
                data_dir=dir_7fb,
                collector_mode="mock",
                l1_mode="mock",
                transcript_mode="mock",
                worker_api_token=tok,
                enable_background_workers=False,
                enable_scheduler=False,
            )
        )
        with TestClient(app) as client:
            assert client.get("/api/v1/health").json()["status"] == "ok"
            stale_a = {
                "batch_id": "batch-A",
                "creators": [
                    {
                        "platform": "douyin",
                        "platform_id": "dy_7fb_u1",
                        "name": "User7fb",
                        "followers": 20000,
                        "posts": [{"id": "w_7fb_1", "title": "Stale100", "likes": 100}],
                    }
                ],
            }
            for path, h in (
                ("/api/v1/works/import", {}),
                ("/api/v1/sync/works", hdrs),
                ("/api/v1/sync/import", hdrs),
            ):
                resp = client.post(path, headers=h, json=stale_a)
                assert resp.status_code == 200
                assert resp.json()["deduplicated_batch"] is True
                assert resp.json()["scan_id"] == 1

            c_resp = client.post(
                "/api/v1/creators/import",
                json={
                    "batch_id": "creator-C",
                    "items": [{"platform": "douyin", "platform_id": "dy_7fb_u1", "name": "Stale", "followers": 100}],
                },
            )
            assert c_resp.status_code == 200 and c_resp.json()["deduplicated_batch"] is True and c_resp.json()["scan_id"] == 4

            w_det = client.get("/api/v1/works/1").json()["work"]
            assert w_det["likes"] == 4800 and w_det["is_protected_asset"] is True
            with app.state.container.db.read_connection() as rconn:
                return [dict(r) for r in rconn.execute("SELECT * FROM scan_log ORDER BY id ASC").fetchall()]

    scans_boot1 = _boot_and_verify_7fb()
    scans_boot2 = _boot_and_verify_7fb()

    assert len(scans_boot1) == 5
    assert scans_boot1 == scans_boot2
    assert scans_boot1[0]["scope"] == "import" and scans_boot1[0]["status"] == "completed"
    assert scans_boot1[1]["scope"] == "import:legacy_dup:2" and scans_boot1[1]["status"] == "completed"
    assert json.loads(scans_boot1[1]["error_details_json"])[-1]["original_scope"] == "sync:import"
    assert scans_boot1[2]["scope"] == "import" and scans_boot1[2]["status"] == "failed"
    assert scans_boot1[3]["scope"] == "sync:creators" and scans_boot1[3]["status"] == "completed"
    assert scans_boot1[4]["scope"] == "sync:creators:legacy_dup:5" and scans_boot1[4]["status"] == "completed"

    # --- 2) `32f771d` DB without unique index + duplicate `'import'` completed rows (2 consecutive boots) ---
    dir_32f = tmp_path / "r3_p0_01_32f771d"
    dir_32f.mkdir(parents=True, exist_ok=True)
    db_32f = dir_32f / "viral_radar.db"
    conn32 = sqlite3.connect(str(db_32f))
    try:
        conn32.executescript(_build_legacy_round1_schema_sql())
        ts = "2026-12-07T09:00:00.000000+08:00"
        for idx in (1, 2):
            conn32.execute(
                "INSERT INTO scan_log(id, scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
                "status, total_creators, success_count, works_upserted, started_at, finished_at, created_at) "
                "VALUES (?, 'import', 'import', 'mock', 0, 'b-32f', 'completed', 1, 1, 1, ?, ?, ?)",
                (idx, ts, ts, ts),
            )
        conn32.commit()
    finally:
        conn32.close()

    for _ in range(2):
        app32 = create_app(
            config=AppConfig(
                data_dir=dir_32f,
                collector_mode="mock",
                l1_mode="mock",
                transcript_mode="mock",
                worker_api_token=tok,
                enable_background_workers=False,
                enable_scheduler=False,
            )
        )
        with TestClient(app32) as cl32:
            assert cl32.get("/api/v1/health").json()["status"] == "ok"

    # --- 3) Authentic `git archive 7fbde98` live program DB generation + 2x Round 4 startup upgrade ---
    if (REPO_ROOT / ".git").exists():
        import sys as _sys

        arch_dir = tmp_path / "git_arch_7fbde98"
        arch_dir.mkdir(parents=True, exist_ok=True)
        real_7fb_data = tmp_path / "real_7fbde98_data"
        real_7fb_data.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            f"git archive 7fbde98 | tar -x -C '{arch_dir}'",
            cwd=str(REPO_ROOT),
            shell=True,
            check=True,
        )
        gen_code = """
import sys
from pathlib import Path
from fastapi.testclient import TestClient

arch_backend = Path(sys.argv[1])
data_dir = Path(sys.argv[2])
sys.path.insert(0, str(arch_backend))

from app.core.config import AppConfig
from app.main import create_app

cfg = AppConfig(
    data_dir=data_dir,
    collector_mode="mock",
    l1_mode="mock",
    transcript_mode="mock",
    worker_api_token="TOK_REAL_7FB",
    enable_background_workers=False,
    enable_scheduler=False,
)
app = create_app(config=cfg)
hdrs = {"Authorization": "Bearer TOK_REAL_7FB"}
payload = {
    "batch_id": "real-7fb-same-batch",
    "creators": [{
        "platform": "douyin",
        "platform_id": "dy_real_7fb",
        "name": "Real7fb",
        "followers": 20000,
        "posts": [{"id": "w_real_7fb", "title": "T", "create_time": 1733600100, "likes": 500}],
    }],
}
with TestClient(app) as client:
    assert client.post("/api/v1/sync/works", headers=hdrs, json=payload).status_code == 200
    assert client.post("/api/v1/sync/import", headers=hdrs, json=payload).status_code == 200
    # Also trigger `7fbde98` missing-work transcript batch (`R3-P1-01`)
    tr_r = client.post("/api/v1/sync/transcripts", headers=hdrs, json={
        "batch_id": "real-7fb-miss-tr",
        "items": [{"platform": "douyin", "platform_work_id": "w_late_after_upgrade", "content": "Real7fbBackfilledTr"}],
    })
    assert tr_r.status_code == 200 and tr_r.json()["missing_works"] == 1
"""
        subprocess.run([_sys.executable, "-B", "-c", gen_code, str(arch_dir / "backend"), str(real_7fb_data)], check=True)

        # Boot current Round 4 application TWICE on the genuine `7fbde98`-generated DB!
        for boot_no in (1, 2):
            app_upg = create_app(
                config=AppConfig(
                    data_dir=real_7fb_data,
                    collector_mode="mock",
                    l1_mode="mock",
                    transcript_mode="mock",
                    worker_api_token="TOK_REAL_7FB",
                    enable_background_workers=False,
                    enable_scheduler=False,
                )
            )
            with TestClient(app_upg) as cl_upg:
                assert cl_upg.get("/api/v1/health").json()["status"] == "ok"
                rep = cl_upg.post(
                    "/api/v1/works/import",
                    json={
                        "batch_id": "real-7fb-same-batch",
                        "creators": [
                            {
                                "platform": "douyin",
                                "platform_id": "dy_real_7fb",
                                "name": "Real7fb",
                                "followers": 20000,
                                "posts": [{"id": "w_real_7fb", "title": "Stale", "likes": 10}],
                            }
                        ],
                    },
                )
                assert rep.status_code == 200 and rep.json()["deduplicated_batch"] is True
                if boot_no == 1:
                    # Import missing work and replay `real-7fb-miss-tr` -> must backfill transcript!
                    cl_upg.post(
                        "/api/v1/works/import",
                        json={
                            "batch_id": "add-late-work",
                            "creators": [
                                {
                                    "platform": "douyin",
                                    "platform_id": "dy_real_7fb",
                                    "name": "Real7fb",
                                    "followers": 20000,
                                    "posts": [{"id": "w_late_after_upgrade", "title": "LateW", "likes": 200}],
                                }
                            ],
                        },
                    )
                    tr_backfill = cl_upg.post(
                        "/api/v1/sync/transcripts",
                        headers={"Authorization": "Bearer TOK_REAL_7FB"},
                        json={
                            "batch_id": "real-7fb-miss-tr",
                            "items": [{"platform": "douyin", "platform_work_id": "w_late_after_upgrade", "content": "Real7fbBackfilledTr"}],
                        },
                    )
                    assert tr_backfill.status_code == 200 and tr_backfill.json()["transcripts_synced"] == 1


def test_r3_p0_02_same_creator_multi_group_import_preserves_per_work_and_creator_observed_at_both_orders(
    make_client,
) -> None:
    """[R3-P0-02] When a creator already has a T2 boom work X at 14:00 (likes=4500, 3 pending tasks),
    submitting two groups for the same creator in ONE request:
      - Group A: `observed_at=10:00`, work X (`likes=100`, omitting work-level `observed_at`), `followers=8000`
      - Group B: `observed_at=18:00`, work Y (`likes=300`, omitting work-level `observed_at`), `followers=22000`
    in EITHER order (`[A, B]` or `[B, A]`) MUST:
      - Keep work X at 14:00's `likes=4500`, `grade='T2'`, daily snapshot `likes=4500`, and all 3 `pending` tasks;
      - Insert work Y with `18:00` timestamp (`likes=300`);
      - Select creator profile/followers from the newer `18:00` record (`22000`, `"NameAt18"`), never regressing to `8000`.
    """
    group_10am_stale_x = {
        "platform": "douyin",
        "platform_id": "u_r3_p0_02",
        "name": "StaleName10",
        "followers": 8000,
        "observed_at": "2026-12-09T10:00:00+08:00",
        "posts": [
            # Work-level `observed_at` intentionally omitted -> must inherit 10:00!
            {"id": "w_x_boom", "title": "StaleX10", "create_time": 1733609999, "likes": 100}
        ],
    }
    group_18pm_new_y = {
        "platform": "douyin",
        "platform_id": "u_r3_p0_02",
        "name": "NewestName18",
        "followers": 22000,
        "observed_at": "2026-12-09T18:00:00+08:00",
        "posts": [
            # Work-level `observed_at` intentionally omitted -> must inherit 18:00!
            {"id": "w_y_fresh", "title": "FreshY18", "create_time": 1733615000, "likes": 300}
        ],
    }

    for label, creators_list in (
        ("forward_10_then_18", [group_10am_stale_x, group_18pm_new_y]),
        ("reverse_18_then_10", [group_18pm_new_y, group_10am_stale_x]),
    ):
        clk = ManualClock(datetime(2026, 12, 9, 19, 0, 0, tzinfo=SHANGHAI_TZ))
        client, c = make_client(sub_dir=f"r3_p0_02_{label}", clock=clk)

        x_wid = _seed_single_boom(
            c,
            platform="douyin",
            cid="u_r3_p0_02",
            wid="w_x_boom",
            followers=20_000,
            boom_likes=4_500,
            observed_at="2026-12-09T14:00:00+08:00",
        )
        before_x = client.get(f"/api/v1/works/{x_wid}").json()
        assert before_x["work"]["likes"] == 4500 and before_x["work"]["grade"] == "T2"
        with c.db.read_connection() as conn:
            pending_before = conn.execute(
                "SELECT COUNT(*) FROM analysis_queue WHERE work_id = ? AND status = 'pending'",
                (x_wid,),
            ).fetchone()[0]
        assert pending_before == 3

        resp = client.post(
            "/api/v1/works/import",
            json={
                "batch_id": f"mixed-order-{label}",
                "creators": creators_list,
            },
        )
        assert resp.status_code == 200 and resp.json()["status"] == "completed"

        after_x = client.get(f"/api/v1/works/{x_wid}").json()
        assert after_x["work"]["likes"] == 4500, f"Order {label} regressed X likes!"
        assert after_x["work"]["grade"] == "T2", f"Order {label} downgraded X grade!"
        assert after_x["work"]["last_observed_at"].startswith("2026-12-09T14:00:00")
        assert len(after_x["snapshots"]) == 1 and after_x["snapshots"][0]["likes"] == 4500

        with c.db.read_connection() as conn:
            pending_after = conn.execute(
                "SELECT COUNT(*) FROM analysis_queue WHERE work_id = ? AND status = 'pending'",
                (x_wid,),
            ).fetchone()[0]
        assert pending_after == 3, f"Order {label} cancelled pending tasks on X!"

        works_map = {
            w["platform_work_id"]: w
            for w in client.get("/api/v1/works?include_demo=false&page_size=20").json()["items"]
        }
        assert "w_y_fresh" in works_map
        assert works_map["w_y_fresh"]["likes"] == 300
        assert works_map["w_y_fresh"]["last_observed_at"].startswith("2026-12-09T18:00:00")

        cr = client.get("/api/v1/creators?include_demo=false").json()["items"][0]
        assert cr["followers"] == 22000 and cr["name"] == "NewestName18"

    # Also test same business key `w_same` appearing twice at 10:00 (100) and 18:00 (6000) in reverse order `[18:00, 10:00]`
    client_dup, _c_dup = make_client(sub_dir="r3_p0_02_same_work_dup")
    r_dup = client_dup.post(
        "/api/v1/works/import",
        json={
            "batch_id": "same-work-two-obs",
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_dup_obs",
                    "name": "N18",
                    "followers": 20000,
                    "observed_at": "2026-12-09T18:00:00+08:00",
                    "posts": [{"id": "w_same", "title": "At18", "create_time": 1733600500, "likes": 6000}],
                },
                {
                    "platform": "douyin",
                    "platform_id": "u_dup_obs",
                    "name": "N10",
                    "followers": 10000,
                    "observed_at": "2026-12-09T10:00:00+08:00",
                    "posts": [{"id": "w_same", "title": "At10", "create_time": 1733600500, "likes": 100}],
                },
            ],
        },
    )
    assert r_dup.status_code == 200
    w_same = client_dup.get("/api/v1/works?include_demo=false").json()["items"][0]
    assert w_same["likes"] == 6000 and w_same["title"] == "At18"


def test_r3_p0_03_failed_l1_reservation_late_replay_never_consumes_second_completion_slot(
    make_client,
) -> None:
    """[R3-P0-03] Reproduce:
    1. Queue task Q1 reserves A on Day 1 -> A fails and returns Q1 to `pending`;
    2. Q1 reserves B on Day 1 -> B succeeds across midnight on Day 2 while Day 2 ledger is corrupted `{}`;
    3. Restore Day 2 ledger to valid pre-completion JSON (`completed_count=0`, `daily_max_count=2`);
    4. Replay B twice -> Day 2 `completed_count` becomes `1` and stays `1`;
    5. Out-of-order late replay of failed reservation A -> monetary cost stays deduplicated AND Day 2
       `completed_count` MUST stay `1` (A never receives a completion voucher);
    6. Under `daily_max_count=2`, a 2nd normal task Q2 on Day 2 MUST be admitted (`allowed=True`) and complete!
    Covers both paid live mode (`is_paid=True`) and mock mode (`is_paid=False`), with ZERO external network calls.
    """
    clk = ManualClock(datetime(2026, 12, 9, 23, 58, 0, tzinfo=SHANGHAI_TZ))
    client, c = make_client(
        sub_dir="r3_p0_03_paid",
        clock=clk,
        l1_mode="live",
        deepseek_api_key="sk_local_r3_p0_03",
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
    base_l1 = client.get("/api/v1/settings").json()["config"]["l1"]
    client.put("/api/v1/settings", json={"l1": {**base_l1, "daily_max_count": 2}})

    w1_id = _seed_single_boom(c, cid="u_l1_1", wid="w_l1_1", observed_at="2026-12-09T23:50:00+08:00")
    with c.db.read_connection() as conn:
        q1_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w1_id,)).fetchone()["id"])

    # 1) Reservation A fails -> Q1 returns to `pending`
    res_a = c.l1_service.reserve_stage_a(target_queue_id=q1_id)
    assert res_a is not None and res_a.allowed is True and res_a.reservation_date == "2026-12-09"
    settle_a = c.l1_service.settle_stage_c(
        queue_id=q1_id,
        reservation_date=str(res_a.reservation_date),
        reservation_id=str(res_a.reservation_id),
        is_paid=True,
        raw_response=None,
        call_error="upstream_timeout_on_attempt_1",
    )
    assert settle_a["status"] == "pending"

    # 2) Reservation B reserved on Day 1, completes across midnight on Day 2 while Day 2 ledger is `{}`
    clk.set_time(datetime(2026, 12, 9, 23, 59, 30, tzinfo=SHANGHAI_TZ))
    res_b = c.l1_service.reserve_stage_a(target_queue_id=q1_id)
    assert res_b is not None and res_b.allowed is True and res_b.reservation_id != res_a.reservation_id

    clk.set_time(datetime(2026, 12, 10, 0, 0, 15, tzinfo=SHANGHAI_TZ))
    with c.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value_json, updated_at) VALUES ('l1_daily_ledger:2026-12-10', '{}', '2026-12-10T00:00:01+08:00')"
        )

    raw_ok = L1RawCallResponse(
        raw_content='{"summary":"RetrySuccess","factors":["F1"],"confidence":0.9,"caveats":[],"life":"长青","life_reason":"R"}',
        model_name="deepseek-flash",
        source="live",
        prompt_tokens=200,
        completion_tokens=100,
        has_valid_usage=True,
    )
    settle_b = c.l1_service.settle_stage_c(
        queue_id=q1_id,
        reservation_date=str(res_b.reservation_date),
        reservation_id=str(res_b.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert settle_b["status"] == "completed" and settle_b["completion_ledger_corrupted"] is True
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT value_json FROM app_settings WHERE key = 'l1_daily_ledger:2026-12-10'").fetchone()[0] == "{}"

    # 3) Restore Day 2 ledger to valid pre-completion JSON (`completed_count=0`)
    valid_d2 = json.dumps(
        {
            "date": "2026-12-10",
            "usage_contract_violated": False,
            "reconciliation_hold": False,
            "reconciled_gap_pico_usd": 0,
            "completed_count": 0,
            "completed_reservations": [],
            "calls": [],
        }
    )
    with c.db.write_transaction() as conn:
        conn.execute("UPDATE app_settings SET value_json = ? WHERE key = 'l1_daily_ledger:2026-12-10'", (valid_d2,))

    # 4) Replay B twice -> credits 1 and stays 1
    rep_b1 = c.l1_service.settle_stage_c(
        queue_id=q1_id,
        reservation_date=str(res_b.reservation_date),
        reservation_id=str(res_b.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    rep_b2 = c.l1_service.settle_stage_c(
        queue_id=q1_id,
        reservation_date=str(res_b.reservation_date),
        reservation_id=str(res_b.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert rep_b1["duplicate"] is True and rep_b1["reconciled_completion_count"] is True
    assert rep_b2["duplicate"] is True and rep_b2["reconciled_completion_count"] is False
    assert c.l1_service.get_today_ledger_summary("2026-12-10")["completed_count"] == 1

    # 5) Late replay of FAILED reservation A -> MUST NOT increment `completed_count` or issue voucher for A!
    rep_a_late = c.l1_service.settle_stage_c(
        queue_id=q1_id,
        reservation_date=str(res_a.reservation_date),
        reservation_id=str(res_a.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert rep_a_late["duplicate"] is True
    assert rep_a_late["reconciled_completion_count"] is False

    led_d1 = c.l1_service.get_today_ledger_summary("2026-12-09")
    led_d2 = c.l1_service.get_today_ledger_summary("2026-12-10")
    assert led_d1["total_committed_usd"].startswith("0.100000")  # A ($0.05) + B ($0.05), zero double charge
    assert led_d2["completed_count"] == 1

    with c.db.read_connection() as conn:
        d2_stored = json.loads(
            conn.execute("SELECT value_json FROM app_settings WHERE key = 'l1_daily_ledger:2026-12-10'").fetchone()[0]
        )
        assert d2_stored["completed_count"] == 1
        assert d2_stored["completed_reservations"] == [str(res_b.reservation_id)]

    # 6) Under `daily_max_count=2`, 2nd task Q2 on Day 2 MUST be admitted and complete!
    clk.set_time(datetime(2026, 12, 10, 9, 0, 0, tzinfo=SHANGHAI_TZ))
    w2_id = _seed_single_boom(c, cid="u_l1_2", wid="w_l1_2", observed_at="2026-12-10T09:00:00+08:00")
    with c.db.read_connection() as conn:
        q2_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w2_id,)).fetchone()["id"])

    res_q2 = c.l1_service.reserve_stage_a(target_queue_id=q2_id)
    assert res_q2 is not None and res_q2.allowed is True, f"2nd task wrongly blocked: {res_q2}"
    settle_q2 = c.l1_service.settle_stage_c(
        queue_id=q2_id,
        reservation_date=str(res_q2.reservation_date),
        reservation_id=str(res_q2.reservation_id),
        is_paid=True,
        raw_response=raw_ok,
        call_error=None,
    )
    assert settle_q2["status"] == "completed"
    assert c.l1_service.get_today_ledger_summary("2026-12-10")["completed_count"] == 2

    # And also verify `is_paid=False` (mock mode `if not qrow:` branch) out-of-order replay of failed A after B!
    clk_m = ManualClock(datetime(2026, 12, 10, 10, 0, 0, tzinfo=SHANGHAI_TZ))
    _cl_m, cm = make_client(sub_dir="r3_p0_03_mock", clock=clk_m, l1_mode="mock")
    wm_id = _seed_single_boom(cm, cid="u_m1", wid="w_m1", observed_at="2026-12-10T10:00:00+08:00")
    with cm.db.read_connection() as conn:
        qm_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (wm_id,)).fetchone()["id"])
    ra_m = cm.l1_service.reserve_stage_a(target_queue_id=qm_id)
    cm.l1_service.settle_stage_c(
        queue_id=qm_id,
        reservation_date=str(ra_m.reservation_date),
        reservation_id=str(ra_m.reservation_id),
        is_paid=False,
        raw_response=None,
        call_error="mock_fail_1",
    )
    rb_m = cm.l1_service.reserve_stage_a(target_queue_id=qm_id)
    cm.l1_service.settle_stage_c(
        queue_id=qm_id,
        reservation_date=str(rb_m.reservation_date),
        reservation_id=str(rb_m.reservation_id),
        is_paid=False,
        raw_response=raw_ok,
        call_error=None,
    )
    late_m = cm.l1_service.settle_stage_c(
        queue_id=qm_id,
        reservation_date=str(ra_m.reservation_date),
        reservation_id=str(ra_m.reservation_id),
        is_paid=False,
        raw_response=raw_ok,
        call_error=None,
    )
    assert late_m["duplicate"] is True and late_m["reconciled_completion_count"] is False
    assert cm.l1_service.get_today_ledger_summary("2026-12-10")["completed_count"] == 1


def test_r3_p1_01_upgrade_legacy_7fbde98_transcript_batches_all_missing_partial_and_completed(
    tmp_path: Path,
) -> None:
    """[R3-P1-01] Upgrade a `7fbde98` database containing three `scope='sync:transcripts'` batches:
    1. `leg-tr-all-miss`: `status='completed', total_creators=1, success_count=0` (work was missing in `7fbde98`);
    2. `leg-tr-partial`: `status='completed', total_creators=3, success_count=2` (1 manual work, 1 work subsequently
       updated to newer caption V2, 1 missing work);
    3. `leg-tr-full-ok`: `status='completed', total_creators=1, success_count=1` (genuinely completed in `7fbde98`).
    After upgrade and importing the missing works, replaying the original `batch_id`s MUST backfill all missing
    transcripts while preserving manual transcripts, newer V2 updates, and full-ok deduplication.
    """
    data_dir = tmp_path / "r3_p1_01_legacy_tr"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "viral_radar.db"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA_SQL_PATH.read_text(encoding="utf-8"))
        ts = "2026-12-08T16:00:00.000000+08:00"
        conn.execute(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, followers, tier, is_active, created_at, updated_at) "
            "VALUES (1, 0, 'youtube', 'UC_leg_tr', 'LegYT', 15000, 'B', 1, ?, ?)",
            (ts, ts),
        )
        # Existing works from `7fbde98`: `yt_p_manual` (id=1), `yt_p_updated` (id=2), `yt_full_ok` (id=3)
        for wid, pwid in ((1, "yt_p_manual"), (2, "yt_p_updated"), (3, "yt_full_ok")):
            conn.execute(
                "INSERT INTO works(id, is_demo, creator_id, platform, platform_work_id, author_name_snapshot, "
                "author_platform_id_snapshot, title, content_type, create_time, likes, views, grade, is_frozen, "
                "last_observed_at, created_at, updated_at) "
                "VALUES (?, 0, 1, 'youtube', ?, 'LegYT', 'UC_leg_tr', ?, '视频', 1733600100, 100, 1000, 'ordinary', 1, ?, ?, ?)",
                (wid, pwid, pwid, ts, ts, ts),
            )
        conn.execute("INSERT INTO app_settings(key, value_json, updated_at) VALUES ('seq:works_id', '{\"last_id\": 3}', ?)", (ts,))
        conn.execute(
            "INSERT INTO transcripts(work_id, status, source, content, language, created_at, updated_at) "
            "VALUES (1, 'completed', 'manual', '人工精校保留稿', 'zh', ?, ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO transcripts(work_id, status, source, content, language, created_at, updated_at) "
            "VALUES (2, 'completed', 'whisper', 'Newer V2 Caption Must Stay', 'en', ?, ?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO transcripts(work_id, status, source, content, language, created_at, updated_at) "
            "VALUES (3, 'completed', 'whisper', 'Original Full OK Caption', 'en', ?, ?)",
            (ts, ts),
        )

        # Three `7fbde98` `scan_log` rows (all stored as `status='completed'`, `error_count=0`, no `batch_meta`!)
        conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, error_count, works_upserted, started_at, finished_at, created_at) "
            "VALUES ('sync:transcripts', 'sync', 'mock', 0, 'leg-tr-all-miss', 'completed', 1, 0, 0, 0, ?, ?, ?)",
            (ts, ts, ts),
        )
        conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, error_count, works_upserted, started_at, finished_at, created_at) "
            "VALUES ('sync:transcripts', 'sync', 'mock', 0, 'leg-tr-partial', 'completed', 3, 2, 0, 1, ?, ?, ?)",
            (ts, ts, ts),
        )
        conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
            "status, total_creators, success_count, error_count, works_upserted, started_at, finished_at, created_at) "
            "VALUES ('sync:transcripts', 'sync', 'mock', 0, 'leg-tr-full-ok', 'completed', 1, 1, 0, 1, ?, ?, ?)",
            (ts, ts, ts),
        )
        conn.commit()
    finally:
        conn.close()

    tok = "TOK_R3_P1_01"
    hdrs = {"Authorization": f"Bearer {tok}"}
    app = create_app(
        config=AppConfig(
            data_dir=data_dir,
            collector_mode="mock",
            l1_mode="mock",
            transcript_mode="mock",
            worker_api_token=tok,
            enable_background_workers=False,
            enable_scheduler=False,
        )
    )
    with TestClient(app) as client:
        # Import the 2 missing works (`yt_all_miss_1` and `yt_p_missing`)
        imp = client.post(
            "/api/v1/sync/works",
            headers=hdrs,
            json={
                "batch_id": "backfill-missing-yt-works",
                "creators": [
                    {
                        "platform": "youtube",
                        "platform_id": "UC_leg_tr",
                        "name": "LegYT",
                        "followers": 15000,
                        "posts": [
                            {"id": "yt_all_miss_1", "title": "Miss1", "views": 1200, "likes": 80, "work_url": "https://www.youtube.com/watch?v=yt_all_miss_1"},
                            {"id": "yt_p_missing", "title": "Miss2", "views": 1400, "likes": 90, "work_url": "https://www.youtube.com/watch?v=yt_p_missing"},
                        ],
                    }
                ],
            },
        )
        assert imp.status_code == 200

        # 1) Replay `leg-tr-all-miss` -> backfills `yt_all_miss_1`!
        r_all = client.post(
            "/api/v1/sync/transcripts",
            headers=hdrs,
            json={
                "batch_id": "leg-tr-all-miss",
                "items": [{"platform": "youtube", "platform_work_id": "yt_all_miss_1", "content": "Backfilled All-Miss Transcript"}],
            },
        )
        assert r_all.status_code == 200
        assert r_all.json()["deduplicated_batch"] is False
        assert r_all.json()["status"] == "ok" and r_all.json()["transcripts_synced"] == 1

        # 2) Replay `leg-tr-partial` -> backfills ONLY `yt_p_missing`, preserving manual AND newer V2 update!
        r_part = client.post(
            "/api/v1/sync/transcripts",
            headers=hdrs,
            json={
                "batch_id": "leg-tr-partial",
                "items": [
                    {"platform": "youtube", "platform_work_id": "yt_p_manual", "content": "Stale Overwrite Attempt 1"},
                    {"platform": "youtube", "platform_work_id": "yt_p_updated", "content": "Stale V1 Overwrite Attempt 2"},
                    {"platform": "youtube", "platform_work_id": "yt_p_missing", "content": "Backfilled Partial Missing Transcript"},
                ],
            },
        )
        assert r_part.status_code == 200
        assert r_part.json()["deduplicated_batch"] is False
        assert r_part.json()["status"] == "ok"
        assert r_part.json()["transcripts_synced"] == 1
        assert r_part.json()["preserved_manual"] == 1
        assert r_part.json()["skipped_already_succeeded"] == 1

        # 3) Replay `leg-tr-full-ok` -> remains deduplicated!
        r_ok = client.post(
            "/api/v1/sync/transcripts",
            headers=hdrs,
            json={
                "batch_id": "leg-tr-full-ok",
                "items": [{"platform": "youtube", "platform_work_id": "yt_full_ok", "content": "Should Not Overwrite Full OK"}],
            },
        )
        assert r_ok.status_code == 200 and r_ok.json()["deduplicated_batch"] is True

        works_by_pwid = {
            w["platform_work_id"]: w["id"]
            for w in client.get("/api/v1/works?include_demo=false&page_size=20").json()["items"]
        }
        assert client.get(f"/api/v1/works/{works_by_pwid['yt_all_miss_1']}").json()["transcript"]["content"] == "Backfilled All-Miss Transcript"
        assert client.get(f"/api/v1/works/{works_by_pwid['yt_p_missing']}").json()["transcript"]["content"] == "Backfilled Partial Missing Transcript"
        assert client.get(f"/api/v1/works/{works_by_pwid['yt_p_manual']}").json()["transcript"]["content"] == "人工精校保留稿"
        assert client.get(f"/api/v1/works/{works_by_pwid['yt_p_updated']}").json()["transcript"]["content"] == "Newer V2 Caption Must Stay"
        assert client.get(f"/api/v1/works/{works_by_pwid['yt_full_ok']}").json()["transcript"]["content"] == "Original Full OK Caption"


def test_r3_p1_02_verify_docker_ac16_accepts_compose_v239_63_char_double_dollar_json_and_rejects_truncation(
    tmp_path: Path,
) -> None:
    """[R3-P1-02] Official Compose v2.39.4 outputs 60-char raw bcrypt hash in `config --environment`
    while serializing all 3 `$` signs as `$$` (63 chars) in `config --format json`.
    Verify `scripts/verify_docker_ac16.sh` passes pre-flight with 63-char `$$`-escaped JSON + hostile caller env vars,
    AND fails closed if a hash is genuinely truncated (e.g., 43 chars).
    """
    script_path = REPO_ROOT / "scripts" / "verify_docker_ac16.sh"
    shim_dir = tmp_path / "compose_v239_shim"
    shim_dir.mkdir(parents=True, exist_ok=True)
    docker_bin = shim_dir / "docker"

    shim_code = """#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["info"]:
    sys.exit(1)
if args[:2] == ["compose", "version"]:
    print("Docker Compose version v2.39.4")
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

force_corrupt = os.environ.get("TEST_SIMULATE_TRUNCATED_HASH") == "1"
file_env = {}
if env_file and env_file.is_file():
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == "'" and v[-1] == "'" and not force_corrupt:
            val = v[1:-1]
        else:
            if len(v) >= 2 and v[0] in ("'", '"') and v[-1] == v[0]:
                v = v[1:-1]
            val = re.sub(r"\\$([A-Za-z_][A-Za-z0-9_]*)", lambda m: os.environ.get(m.group(1), ""), v)
        file_env[k] = val

def get_var(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    v = file_env.get(name, "")
    return v if v != "" else default

def get_var_allow_empty(name: str) -> str:
    if name in os.environ:
        return os.environ[name]
    return file_env.get(name, "")

if "--environment" in args:
    for k in sorted(set(file_env.keys()) | {"BASIC_AUTH_HASH", "BASIC_AUTH_USER", "WORKER_API_TOKEN"}):
        print(f"{k}={get_var_allow_empty(k)}")
    sys.exit(0)

is_acme = any("acme" in f for f in compose_files)
is_upstream = any("upstream-tls" in f for f in compose_files)
if is_acme:
    ports = [{"host_ip": "0.0.0.0", "published": "80", "target": 80}, {"host_ip": "0.0.0.0", "published": "443", "target": 443}]
elif is_upstream:
    ports = [{"host_ip": "127.0.0.1", "published": get_var("PROXY_HTTP_PORT", "8080"), "target": 80}]
else:
    ports = [{"host_ip": get_var("PROXY_BIND_ADDR", "0.0.0.0"), "published": get_var("PROXY_HTTPS_PORT", "8443"), "target": 443}]

raw_hash = get_var_allow_empty("BASIC_AUTH_HASH")
escaped_hash = raw_hash.replace("$", "$$")  # Official Compose v2.39.4: 60 chars -> 63 chars!

print(json.dumps({
    "services": {
        "proxy": {
            "ports": ports,
            "environment": {
                "BASIC_AUTH_USER": get_var("BASIC_AUTH_USER", "admin").replace("$", "$$"),
                "BASIC_AUTH_HASH": escaped_hash,
            },
        },
        "backend": {
            "ports": [],
            "environment": {
                "WORKER_API_TOKEN": get_var_allow_empty("WORKER_API_TOKEN").replace("$", "$$"),
            },
        },
        "backup": {"ports": []},
    }
}))
"""
    docker_bin.write_text(shim_code, encoding="utf-8")
    docker_bin.chmod(0o755)

    # 1) Valid single-quoted 60-char letter-salt bcrypt serialized as 63-char `$$2a$$14$$AbCd...` in JSON -> PASSES step [1/7]!
    ok_env = dict(os.environ)
    ok_env["PATH"] = f"{shim_dir}:{ok_env.get('PATH', '')}"
    ok_env["WORKER_API_TOKEN"] = "HOSTILE_CALLER_TOKEN"
    ok_env["BASIC_AUTH_HASH"] = "HOSTILE_CALLER_HASH"
    ok_res = subprocess.run(["/bin/sh", str(script_path)], cwd=str(REPO_ROOT), env=ok_env, capture_output=True, text=True)
    assert ok_res.returncode == 127, f"stdout={ok_res.stdout}\nstderr={ok_res.stderr}"
    assert "Port isolation and literal 60-char bcrypt / empty WORKER_API_TOKEN resolution verified." in ok_res.stdout

    # 2) Simulated 43-char truncated hash -> MUST FAIL pre-flight with exit code 1!
    bad_env = dict(ok_env)
    bad_env["TEST_SIMULATE_TRUNCATED_HASH"] = "1"
    bad_res = subprocess.run(["/bin/sh", str(script_path)], cwd=str(REPO_ROOT), env=bad_env, capture_output=True, text=True)
    assert bad_res.returncode == 1

    # 3) Drive Steps [1/7] -> [2/7] -> [3/7] -> [4/7] (testing ALL THREE Compose pre-flight assertion blocks
    #    in `scripts/verify_docker_ac16.sh` with 63-char `$$`-escaped random letter-salt PAIRED_HASH + active token!)
    full_shim_dir = tmp_path / "compose_v239_all3_blocks"
    full_shim_dir.mkdir(parents=True, exist_ok=True)
    paired_letter_hash = "$2a$14$ZyXwVuTsRqPoNmLkJiHgFe0123456789abcdefABCDEF012345678"
    assert len(paired_letter_hash) == 60

    (full_shim_dir / "docker").write_text(
        shim_code.replace(
            'if args == ["info"]:\n    sys.exit(1)',
            f'''if args == ["info"]:
    sys.exit(0)
if "build" in args or ("up" in args and "-d" in args):
    sys.exit(0)
if "hash-password" in args:
    print("{paired_letter_hash}")
    sys.exit(0)
if "exec" in args and "proxy" in args:
    sys.stdout.write("{paired_letter_hash}")
    sys.exit(0)
if "cp" in args and "proxy:/data/caddy/pki/authorities/local/root.crt" in args:
    Path(args[-1]).write_text("DUMMY_CA_CERT", encoding="utf-8")
    sys.exit(0)''',
        ),
        encoding="utf-8",
    )
    (full_shim_dir / "docker").chmod(0o755)

    # Curl shim returns 200 on /health, 503 before token update (`MARKER_ACTIVE` absent), and fails cleanly after
    # Block 3 (`[4/7]` active-token Compose pre-flight) passes!
    marker_file = tmp_path / "backend_recreated_with_active_tok"
    (full_shim_dir / "docker").write_text(
        (full_shim_dir / "docker")
        .read_text(encoding="utf-8")
        .replace(
            'if "build" in args or ("up" in args and "-d" in args):\n    sys.exit(0)',
            f'''if "build" in args:
    sys.exit(0)
if "up" in args and "-d" in args:
    if args[-1] == "backend":
        Path("{marker_file}").write_text("ACTIVE_TOK_PREFLIGHT_PASSED", encoding="utf-8")
        sys.exit(99)
    sys.exit(0)''',
        ),
        encoding="utf-8",
    )
    (full_shim_dir / "docker").chmod(0o755)

    (full_shim_dir / "curl").write_text(
        """#!/usr/bin/env python3
import sys
url = sys.argv[-1]
if url.endswith("/api/v1/health"):
    sys.stdout.write("200")
else:
    sys.stdout.write("503")
""",
        encoding="utf-8",
    )
    (full_shim_dir / "curl").chmod(0o755)

    all3_env = dict(ok_env)
    all3_env["PATH"] = f"{full_shim_dir}:{ok_env.get('PATH', '')}"
    all3_res = subprocess.run(["/bin/sh", str(script_path)], cwd=str(REPO_ROOT), env=all3_env, capture_output=True, text=True)
    assert all3_res.returncode == 99, f"stdout={all3_res.stdout}\nstderr={all3_res.stderr}"
    assert marker_file.is_file() and marker_file.read_text(encoding="utf-8") == "ACTIVE_TOK_PREFLIGHT_PASSED"


def test_r3_p1_03_demo_clear_purges_demo_batch_checkpoints_allowing_reimport_while_preserving_real_and_protected(
    make_client,
) -> None:
    """[R3-P1-03] After importing a demo batch (`is_demo=True, batch_id='demo-reimport-B1'`) and calling
    `POST /api/v1/settings/demo/clear?confirm=true`, explicitly re-importing the exact same demo batch MUST
    write 1 work (`works_upserted == 1`, queryable by `platform_work_id`), while preserving real-domain
    `batch_meta:0:*` deduplication and protected demo assets.
    """
    client, c = make_client(sub_dir="r3_p1_03")

    # 1) Import real-domain batch with same `batch_id` (`is_demo=False`)
    real_payload = {
        "batch_id": "demo-reimport-B1",
        "is_demo": False,
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "real_u1",
                "name": "RealCreator",
                "followers": 20000,
                "posts": [{"id": "real_w1", "title": "RealWork1", "create_time": 1733600100, "likes": 300}],
            }
        ],
    }
    r_real1 = client.post("/api/v1/works/import", json=real_payload)
    assert r_real1.status_code == 200 and r_real1.json()["works_upserted"] == 1

    # 2) Import demo-domain ordinary batch (`is_demo=True`) + protected demo work (`demo_prot_w2`)
    demo_payload = {
        "batch_id": "demo-reimport-B1",
        "is_demo": True,
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "demo_u1",
                "name": "DemoCreator1",
                "followers": 15000,
                "posts": [{"id": "demo_reimport_w1", "title": "DemoReimportWork", "create_time": 1733600200, "likes": 250}],
            }
        ],
    }
    r_demo1 = client.post("/api/v1/works/import", json=demo_payload)
    assert r_demo1.status_code == 200 and r_demo1.json()["works_upserted"] == 1

    r_demo_prot = client.post(
        "/api/v1/works/import",
        json={
            "batch_id": "demo-prot-B2",
            "is_demo": True,
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "demo_u2",
                    "name": "DemoCreator2",
                    "followers": 15000,
                    "posts": [{"id": "demo_prot_w2", "title": "ProtectedDemoAsset", "create_time": 1733600300, "likes": 400}],
                }
            ],
        },
    )
    assert r_demo_prot.status_code == 200
    prot_wid = next(
        w["id"]
        for w in client.get("/api/v1/works?include_demo=true&page_size=20").json()["items"]
        if w["platform_work_id"] == "demo_prot_w2"
    )
    client.put(f"/api/v1/works/{prot_wid}/transcript", json={"content": "人工精校研究资产保留"})

    # 3) Clear demo data (`confirm=true`)
    clr = client.post("/api/v1/settings/demo/clear?confirm=true")
    assert clr.status_code == 200
    assert clr.json()["deleted_demo_works"] == 1
    assert clr.json()["preserved_protected_works"] == 1

    with c.db.read_connection() as conn:
        demo_metas = conn.execute("SELECT COUNT(*) FROM app_settings WHERE key LIKE 'batch_meta:1:%'").fetchone()[0]
        real_metas = conn.execute("SELECT COUNT(*) FROM app_settings WHERE key LIKE 'batch_meta:0:%'").fetchone()[0]
        assert demo_metas == 0
        assert real_metas == 1

    # 4) Explicitly re-import original demo batch `demo-reimport-B1` -> MUST write 1 work (NOT 0!)
    r_demo2 = client.post("/api/v1/works/import", json=demo_payload)
    assert r_demo2.status_code == 200
    d2 = r_demo2.json()
    assert d2["status"] == "completed"
    assert d2["deduplicated_batch"] is False
    assert d2["creators_processed"] == 1
    assert d2["works_upserted"] == 1

    found_demo = [
        w
        for w in client.get("/api/v1/works?include_demo=true&page_size=20").json()["items"]
        if w["platform_work_id"] == "demo_reimport_w1"
    ]
    assert len(found_demo) == 1 and found_demo[0]["likes"] == 250

    # Protected demo asset and real-domain batch deduplication remain intact!
    assert client.get(f"/api/v1/works/{prot_wid}").json()["transcript"]["content"] == "人工精校研究资产保留"
    r_real_replay = client.post("/api/v1/works/import", json=real_payload)
    assert r_real_replay.status_code == 200 and r_real_replay.json()["deduplicated_batch"] is True
