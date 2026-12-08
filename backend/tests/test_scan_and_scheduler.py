from __future__ import annotations

from app.core.clock import ManualClock
from app.services.recovery_service import run_startup_recovery


def test_ac4_scan_dedup_mock_isolation_and_restart_recovery(make_client) -> None:
    client, container = make_client(
        sub_dir="ac4",
        collector_mode="mock",
        enable_background_workers=False,
    )

    # Import 3 demo creators (1 per platform, 20,000 followers) + 1 real creator C_real_idle (5,000 followers)
    r_demo = client.post(
        "/api/v1/creators/import",
        json={
            "is_demo": True,
            "items": [
                {"platform": "douyin", "platform_id": "d_dy_1", "name": "DemoDY", "followers": 20000},
                {"platform": "xhs", "platform_id": "d_xhs_1", "name": "DemoXHS", "followers": 20000},
                {"platform": "youtube", "platform_id": "UC_d_yt_1", "name": "DemoYT", "followers": 20000},
            ],
        },
    )
    assert r_demo.status_code == 200

    r_real = client.post(
        "/api/v1/creators",
        json={
            "platform": "douyin",
            "platform_id": "C_real_idle",
            "name": "RealIdle",
            "followers": 5000,
            "is_demo": False,
        },
    )
    assert r_real.status_code == 201
    real_cid = r_real.json()["id"]

    # 1) Trigger scan 3 times while first is pending/running -> deduplicated to the exact same scan_id
    t1 = client.post("/api/v1/scans/trigger", json={"scope": "all"})
    t2 = client.post("/api/v1/scans/trigger", json={"scope": "all"})
    t3 = client.post("/api/v1/scans/trigger", json={"scope": "all"})
    assert t1.status_code == 202 and t1.json()["deduplicated"] is False
    scan_id = t1.json()["scan_id"]
    assert t2.status_code == 200 and t2.json()["scan_id"] == scan_id and t2.json()["deduplicated"] is True
    assert t3.status_code == 200 and t3.json()["scan_id"] == scan_id and t3.json()["deduplicated"] is True

    # 2) Run single-consumer ScanWorker
    scan_result = container.scan_service.process_one_pending_scan()
    assert scan_result is not None
    assert scan_result["status"] == "completed"
    assert scan_result["total_creators"] == 3
    assert scan_result["success_count"] == 3

    with container.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM scan_log").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM creator_snapshots").fetchone()[0] == 3
        assert conn.execute("SELECT COUNT(*) FROM works WHERE is_demo = 1").fetchone()[0] == 15
        assert conn.execute("SELECT COUNT(*) FROM work_snapshots").fetchone()[0] == 15
        # [P0-04] AC-4: All 3 platform demo booms are video booms -> 3 L1 + 3 L2 + 3 transcript = 9 analysis_queue rows!
        assert conn.execute("SELECT COUNT(*) FROM analysis_queue").fetchone()[0] == 9
        booms = conn.execute("SELECT id, platform, content_type, grade, r_value, m_value FROM works WHERE is_demo = 1 AND grade = 'T2'").fetchall()
        assert len(booms) == 3
        for b in booms:
            assert b["content_type"] == "视频"
            assert b["r_value"] == 45.00 and b["m_value"] == 0.225
            q_types = {
                r["task_type"]
                for r in conn.execute("SELECT task_type FROM analysis_queue WHERE work_id = ?", (b["id"],)).fetchall()
            }
            assert q_types == {"L1", "L2", "transcript"}

        # 3) Verify C_real_idle (is_demo=0) has ZERO simulated snapshots or works!
        c_real = conn.execute("SELECT * FROM creators WHERE id = ?", (real_cid,)).fetchone()
        assert c_real["followers"] == 5000
        assert conn.execute("SELECT COUNT(*) FROM creator_snapshots WHERE creator_id = ?", (real_cid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM works WHERE creator_id = ?", (real_cid,)).fetchone()[0] == 0

    # 4) Verify orphaned `running` scan_log is recovered to `failed` on startup recovery, unlocking scope dedup
    now_iso = container.clock.now_shanghai_iso()
    with container.db.write_transaction() as conn:
        stuck_id = conn.execute(
            "INSERT INTO scan_log(scope, trigger_type, status, created_at, started_at) "
            "VALUES ('all', 'manual', 'running', ?, ?)",
            (now_iso, now_iso),
        ).lastrowid

    rec = run_startup_recovery(container.db, container.clock)
    assert rec["scans_recovered"] == 1
    t_new = client.post("/api/v1/scans/trigger", json={"scope": "all"})
    assert t_new.status_code == 202
    assert t_new.json()["scan_id"] != stuck_id


def test_ac5_shanghai_staggered_schedule_hot_reload(make_client) -> None:
    clock = ManualClock("2026-12-09T19:00:00.000000+08:00")
    client, _container = make_client(
        sub_dir="ac5",
        clock=clock,
        enable_scheduler=True,
        enable_background_workers=False,
    )

    s1 = client.get("/api/v1/settings").json()
    runs1 = s1["next_scheduled_runs"]
    assert runs1["douyin"].startswith("2026-12-09T20:00:00")
    assert runs1["xhs"].startswith("2026-12-09T20:10:00")
    assert runs1["youtube"].startswith("2026-12-09T20:20:00")

    # Update Douyin schedule from 20:00 to 21:30
    upd = client.put(
        "/api/v1/settings",
        json={
            "scan_schedule": {
                "douyin": "21:30",
                "xhs": "20:10",
                "youtube": "20:20",
                "enabled": True,
            }
        },
    )
    assert upd.status_code == 200
    body = upd.json()
    assert body["config"]["scan_schedule"]["douyin"] == "21:30"
    runs2 = body["next_scheduled_runs"]
    assert runs2["douyin"].startswith("2026-12-09T21:30:00")
    assert runs2["xhs"].startswith("2026-12-09T20:10:00")
    assert runs2["youtube"].startswith("2026-12-09T20:20:00")
