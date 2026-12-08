from __future__ import annotations

import json

from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.scorer import compute_baseline_from_values
from app.schemas.api import ScoringConfig, SettingsUpdatePayload


def test_ac1_three_signal_and_youtube_unit_isolation(make_container) -> None:
    c = make_container(sub_dir="ac1")
    ing = c.ingestion_service

    # 1) C tier (5,000 followers, M_base=0.30), A tier (100,000 followers, M_base=0.08), S tier (1,200,000 followers, M_base=0.04)
    # Seed 20 historical works with core metric = 1000
    a_history = [
        StandardizedPost(id=f"dy_h_{i:02d}", title=f"H{i}", create_time=1700000000 + i * 100, likes=1000)
        for i in range(20)
    ]
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_a_tier",
        account=StandardizedAccount(name="ATier", followers=100_000),
        posts=a_history,
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )

    # A tier (baseline=1000, M_base=0.08): 10,000 likes -> R=10.0, M=0.10 (>= 1.0*0.08=0.08, < 1.5*0.08=0.12) -> T1!
    # 100,000 likes -> R=100.0, M=1.00 (>= 3.0*0.08=0.24) -> T3!
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_a_tier",
        account=StandardizedAccount(name="ATier", followers=100_000),
        posts=[
            StandardizedPost(id="dy_t1", title="T1", create_time=1700010000, likes=10_000),
            StandardizedPost(id="dy_t3", title="T3", create_time=1700020000, likes=100_000),
        ],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    # XHS C tier (5,000 followers, M_base=0.30): metric = likes + collects
    xhs_hist = [
        StandardizedPost(
            id=f"xhs_h_{i:02d}", title=f"XH{i}", create_time=1700000000 + i * 100, likes=60, collects=40, content_type="图文"
        )
        for i in range(20)
    ]
    ing.ingest_creator_batch(
        is_demo=0,
        platform="xhs",
        platform_id="u_c_tier",
        account=StandardizedAccount(name="CTier", followers=5_000),
        posts=xhs_hist + [
            StandardizedPost(id="xhs_t2", title="XT2", create_time=1700030000, likes=2500, collects=2000, content_type="图文")
        ],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    # S tier (1,200,000 followers, M_base=0.04)
    s_hist = [
        StandardizedPost(id=f"dy_s_{i:02d}", title=f"SH{i}", create_time=1700000000 + i * 100, likes=10_000)
        for i in range(20)
    ]
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_s_tier",
        account=StandardizedAccount(name="STier", followers=1_200_000),
        posts=s_hist + [
            StandardizedPost(id="dy_s_lq", title="SLQ", create_time=1700030000, likes=25_000)  # R=2.5, M=0.0208 < 0.04 -> low_quality
        ],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    with c.db.read_connection() as conn:
        w_t1 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'dy_t1'").fetchone()
        w_t3 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'dy_t3'").fetchone()
        w_xt2 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'xhs_t2'").fetchone()
        w_slq = conn.execute("SELECT * FROM works WHERE platform_work_id = 'dy_s_lq'").fetchone()
        assert w_t1["grade"] == "T1" and w_t1["frozen_tier"] == "A"
        assert w_t3["grade"] == "T3"
        assert w_xt2["grade"] == "T2" and w_xt2["frozen_metric_name"] == "likes_plus_collects"
        assert w_slq["grade"] == "low_quality"

    # 2) YouTube strict single-unit baseline (views=NULL works with 99,999 likes must NEVER pollute views baseline!)
    yt_posts = [
        StandardizedPost(id="yt_v1", title="V1", create_time=1700000100, views=1000, likes=100),
        StandardizedPost(id="yt_v2", title="V2", create_time=1700000200, views=2000, likes=100),
        StandardizedPost(id="yt_v3", title="V3", create_time=1700000300, views=2000, likes=100),
        StandardizedPost(id="yt_null1", title="N1", create_time=1700000400, views=None, likes=99999),
        StandardizedPost(id="yt_null2", title="N2", create_time=1700000500, views=None, likes=99999),
    ]
    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_yt_1",
        account=StandardizedAccount(name="YTC", followers=10_000),
        posts=yt_posts,
        batch_observed_at="2026-12-09T12:00:00+08:00",
    )

    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_yt_1",
        account=StandardizedAccount(name="YTC", followers=10_000),
        posts=[StandardizedPost(id="yt_new_views", title="NewV", create_time=1700000600, views=10000, likes=500)],
        batch_observed_at="2026-12-09T12:05:00+08:00",
    )

    with c.db.read_connection() as conn:
        wv = conn.execute("SELECT * FROM works WHERE platform_work_id = 'yt_new_views'").fetchone()
        # Non-null views are [10000, 2000, 2000, 1000] -> median = 2000.0, R = 10000 / 2000 = 5.00
        assert wv["is_frozen"] == 1
        assert wv["frozen_metric_name"] == "views"
        assert wv["frozen_baseline"] == 2000.0
        assert wv["r_value"] == 5.00

    # 3) Switch youtube_core_metric to 'likes': new work freezes on 'likes', old frozen work keeps 'views'
    c.settings_service.update_settings(
        SettingsUpdatePayload(scoring=ScoringConfig(youtube_core_metric="likes"))
    )
    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_yt_1",
        account=StandardizedAccount(name="YTC", followers=10_000),
        posts=[StandardizedPost(id="yt_new_likes", title="NewL", create_time=1700000700, views=8000, likes=2000)],
        batch_observed_at="2026-12-09T12:10:00+08:00",
    )
    with c.db.read_connection() as conn:
        wv_after = conn.execute("SELECT * FROM works WHERE platform_work_id = 'yt_new_views'").fetchone()
        wl = conn.execute("SELECT * FROM works WHERE platform_work_id = 'yt_new_likes'").fetchone()
        assert wv_after["frozen_metric_name"] == "views"
        assert wv_after["frozen_baseline"] == 2000.0
        assert wl["is_frozen"] == 1
        assert wl["frozen_metric_name"] == "likes"


def test_ac2_cold_start_lower_bound_and_zero_followers(make_container) -> None:
    # 1) Pure function empty sample []
    base_empty, cs_empty = compute_baseline_from_values([])
    assert base_empty == 1.0 and cs_empty is True

    c = make_container(sub_dir="ac2")
    ing = c.ingestion_service

    # 2) 0, 1, 2, 3 old history items [100...] + new work 500
    cases = [
        ("u_h0", [], 500.0, 1.00, "ordinary"),
        ("u_h1", [100], 300.0, 1.67, "ordinary"),
        ("u_h2", [100, 100], 100.0, 5.00, "T2"),  # followers=10,000 (B, M_base=0.15), likes=500 -> M=0.05 < 0.15 -> wait: likes=3000 gives M=0.30! With likes=500, M=0.05 -> low_quality!
        ("u_h3", [100, 100, 100], 100.0, 5.00, "low_quality"),
    ]
    # Note: For followers=10,000 (M_base=0.15) and likes=500, M=0.05 < 0.15 -> low_quality when R>=2.0!
    cases[2] = ("u_h2", [100, 100], 100.0, 5.00, "low_quality")

    for uid, hist_vals, exp_base, exp_r, exp_grade in cases:
        if hist_vals:
            ing.ingest_creator_batch(
                is_demo=0,
                platform="douyin",
                platform_id=uid,
                account=StandardizedAccount(name=uid, followers=10_000),
                posts=[
                    StandardizedPost(id=f"{uid}_old_{i}", title="Old", create_time=1700000100 + i, likes=v)
                    for i, v in enumerate(hist_vals)
                ],
                batch_observed_at="2026-12-09T10:00:00+08:00",
            )
        ing.ingest_creator_batch(
            is_demo=0,
            platform="douyin",
            platform_id=uid,
            account=StandardizedAccount(name=uid, followers=10_000),
            posts=[StandardizedPost(id=f"{uid}_new", title="New", create_time=1700009999, likes=500)],
            batch_observed_at="2026-12-09T10:05:00+08:00",
        )
        with c.db.read_connection() as conn:
            w = conn.execute("SELECT * FROM works WHERE platform_work_id = ?", (f"{uid}_new",)).fetchone()
            assert w["frozen_baseline"] == exp_base
            assert w["r_value"] == exp_r
            assert w["grade"] == exp_grade
            assert w["cold_start"] == 1

    # 3) All-zero history [0, 0, 0] + new work 500 -> median 0 -> lower-bound 1.0, R=500.00
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_zeros",
        account=StandardizedAccount(name="Zeros", followers=10_000),
        posts=[
            StandardizedPost(id=f"z_{i}", title="Z", create_time=1700000100 + i, likes=0)
            for i in range(3)
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_zeros",
        account=StandardizedAccount(name="Zeros", followers=10_000),
        posts=[StandardizedPost(id="z_new", title="ZN", create_time=1700009999, likes=500)],
        batch_observed_at="2026-12-09T10:05:00+08:00",
    )
    with c.db.read_connection() as conn:
        wz = conn.execute("SELECT * FROM works WHERE platform_work_id = 'z_new'").fetchone()
        assert wz["frozen_baseline"] == 1.0
        assert wz["r_value"] == 500.00

    # 4) Zero followers (followers = 0) with 2 old history [100, 100] + new 500:
    # R=5.00, M forced to 0.0, grade='low_quality', is_frozen=0, frozen_baseline=NULL, 0 queue rows!
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_zero_fan",
        account=StandardizedAccount(name="ZeroFan", followers=0),
        posts=[
            StandardizedPost(id="zf_1", title="1", create_time=1700000100, likes=100),
            StandardizedPost(id="zf_2", title="2", create_time=1700000200, likes=100),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_zero_fan",
        account=StandardizedAccount(name="ZeroFan", followers=0),
        posts=[StandardizedPost(id="zf_new", title="New", create_time=1700000300, likes=500)],
        batch_observed_at="2026-12-09T10:05:00+08:00",
    )
    with c.db.read_connection() as conn:
        wzf = conn.execute("SELECT * FROM works WHERE platform_work_id = 'zf_new'").fetchone()
        assert wzf["r_value"] == 5.00
        assert wzf["m_value"] == 0.0
        assert wzf["grade"] == "low_quality"
        assert wzf["is_frozen"] == 0
        assert wzf["frozen_baseline"] is None
        q_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM analysis_queue WHERE work_id = ?", (wzf["id"],)).fetchone()["cnt"]
        assert q_cnt == 0


def test_ac3_evidence_freezing_and_rescan_sequence(make_container) -> None:
    c = make_container(sub_dir="ac3")
    ing = c.ingestion_service

    # Part 1: Douyin W1 starts at followers=0, likes=500 (with [100, 100] history) -> unfrozen
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_seq_dy",
        account=StandardizedAccount(name="SeqDY", followers=0),
        posts=[
            StandardizedPost(id="h1", title="H1", create_time=1700000100, likes=100),
            StandardizedPost(id="h2", title="H2", create_time=1700000200, likes=100),
            StandardizedPost(id="W1", title="W1", create_time=1700000300, likes=500),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )

    # First valid followers=20,000 (B tier, M_base=0.15) & likes=3,000 -> freezes permanently!
    c.clock.set_time("2026-12-09T11:00:00+08:00")
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_seq_dy",
        account=StandardizedAccount(name="SeqDY", followers=20_000),
        posts=[StandardizedPost(id="W1", title="W1", create_time=1700000300, likes=3_000)],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    with c.db.read_connection() as conn:
        w1 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W1'").fetchone()
        assert w1["is_frozen"] == 1
        assert w1["frozen_metric_name"] == "likes"
        assert w1["frozen_baseline"] == 100.0
        assert w1["frozen_followers"] == 20_000
        assert w1["frozen_tier"] == "B"
        assert w1["frozen_m_base"] == 0.15
        sample = json.loads(w1["frozen_sample_json"])
        assert [s["metric_value"] for s in sample["samples"]] == [3000, 100, 100]
        scored_at_1 = w1["scored_at"]
        assert scored_at_1 is not None
        assert w1["r_value"] == 30.00 and w1["m_value"] == 0.15 and w1["grade"] == "T1"
        q_types_1 = {
            r["task_type"]
            for r in conn.execute("SELECT task_type FROM analysis_queue WHERE work_id = ?", (w1["id"],)).fetchall()
        }
        assert q_types_1 == {"L1", "transcript"}

    # Later creator surges to 150,000 followers & new history 5,000, and W1 reaches likes=9,000
    c.clock.set_time("2026-12-09T15:00:00+08:00")
    ing.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_seq_dy",
        account=StandardizedAccount(name="SeqDY", followers=150_000),
        posts=[
            StandardizedPost(id=f"nh_{i}", title="NH", create_time=1700001000 + i, likes=5000)
            for i in range(10)
        ] + [StandardizedPost(id="W1", title="W1", create_time=1700000300, likes=9_000)],
        batch_observed_at="2026-12-09T15:00:00+08:00",
    )

    with c.db.read_connection() as conn:
        w1_after = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W1'").fetchone()
        assert w1_after["frozen_baseline"] == 100.0
        assert w1_after["frozen_followers"] == 20_000
        assert w1_after["frozen_tier"] == "B"
        assert w1_after["frozen_m_base"] == 0.15
        assert w1_after["scored_at"] == scored_at_1
        assert w1_after["r_value"] == 90.00
        assert w1_after["m_value"] == 0.45
        assert w1_after["grade"] == "T3"
        q_types_2 = {
            r["task_type"]
            for r in conn.execute("SELECT task_type FROM analysis_queue WHERE work_id = ?", (w1_after["id"],)).fetchall()
        }
        assert q_types_2 == {"L1", "transcript", "L2"}

    # Part 2: YouTube W2 starts with views=None -> unfrozen ordinary; then views=8000 -> freezes;
    # then views=None glitch -> retains R=8.00 & T1; then global switch to 'likes' + views=10000 -> still uses frozen 'views' (R=10.00)!
    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_seq_yt",
        account=StandardizedAccount(name="SeqYT", followers=20_000),
        posts=[
            StandardizedPost(id="yh1", title="YH1", create_time=1700000100, views=1000, likes=50),
            StandardizedPost(id="yh2", title="YH2", create_time=1700000200, views=1000, likes=50),
            StandardizedPost(id="yh3", title="YH3", create_time=1700000300, views=1000, likes=50),
            StandardizedPost(id="W2", title="W2", create_time=1700000400, views=None, likes=3000),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        w2_0 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W2'").fetchone()
        assert w2_0["is_frozen"] == 0 and w2_0["grade"] == "ordinary"
        assert conn.execute("SELECT COUNT(*) FROM analysis_queue WHERE work_id = ?", (w2_0["id"],)).fetchone()[0] == 0

    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_seq_yt",
        account=StandardizedAccount(name="SeqYT", followers=20_000),
        posts=[StandardizedPost(id="W2", title="W2", create_time=1700000400, views=8000, likes=3000)],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        w2_1 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W2'").fetchone()
        assert w2_1["is_frozen"] == 1 and w2_1["frozen_metric_name"] == "views"
        assert w2_1["frozen_baseline"] == 1000.0 and w2_1["r_value"] == 8.00 and w2_1["grade"] == "T1"

    # Rescan with temporary upstream glitch views=None
    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_seq_yt",
        account=StandardizedAccount(name="SeqYT", followers=20_000),
        posts=[StandardizedPost(id="W2", title="W2", create_time=1700000400, views=None, likes=3000)],
        batch_observed_at="2026-12-09T12:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        w2_2 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W2'").fetchone()
        assert w2_2["r_value"] == 8.00 and w2_2["grade"] == "T1" and w2_2["metric_missing_warning"] == 1

    # Switch global youtube_core_metric='likes', rescan with views=10000, likes=3000 -> MUST still use frozen 'views' -> R=10.00!
    c.settings_service.update_settings(
        SettingsUpdatePayload(scoring=ScoringConfig(youtube_core_metric="likes"))
    )
    ing.ingest_creator_batch(
        is_demo=0,
        platform="youtube",
        platform_id="UC_seq_yt",
        account=StandardizedAccount(name="SeqYT", followers=20_000),
        posts=[StandardizedPost(id="W2", title="W2", create_time=1700000400, views=10_000, likes=3000)],
        batch_observed_at="2026-12-09T13:00:00+08:00",
    )
    with c.db.read_connection() as conn:
        w2_3 = conn.execute("SELECT * FROM works WHERE platform_work_id = 'W2'").fetchone()
        assert w2_3["frozen_metric_name"] == "views"
        assert w2_3["r_value"] == 10.00
