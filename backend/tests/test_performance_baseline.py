from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import platform
import resource
import time


def _get_current_rss_mb() -> float:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # On macOS ru_maxrss is in bytes; on Linux ru_maxrss is in kilobytes
    if platform.system() == "Darwin":
        return usage / (1024 * 1024)
    return usage / 1024.0


def test_performance_baseline_10k_works_p95_and_rss(make_client) -> None:
    """PRD §6 Non-functional Performance & Memory Baseline:
    150 creators, 10,000 works, 1,000 analyses & transcripts, 50 SOP patterns on disk WAL SQLite;
    Concurrency = 5, 20 warmup + 200 sampled requests -> P95 < 200ms and RSS < 512MB.
    """
    client, c = make_client(sub_dir="perf_10k", enable_background_workers=False, enable_scheduler=False)
    now_iso = c.clock.now_shanghai_iso()

    l1_sample = json.dumps(
        {
            "summary": "压测样本快评",
            "factors": ["高反差", "清单结构"],
            "confidence": 0.88,
            "caveats": [],
            "life": "长青",
            "life_reason": "长期有效",
        },
        ensure_ascii=False,
    )

    platforms = ("douyin", "xhs", "youtube")
    grades = ("ordinary", "ordinary", "ordinary", "ordinary", "low_quality", "T1", "T2", "T3")

    with c.db.write_transaction() as conn:
        creator_rows = [
            (
                cid,
                0,
                platforms[cid % 3],
                f"perf_u_{cid}",
                f"PerfCreator_{cid}",
                25000,
                "B",
                1,
                now_iso,
                now_iso,
                now_iso,
                now_iso,
            )
            for cid in range(1, 151)
        ]
        conn.executemany(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, followers, tier, is_active, "
            "last_scanned_at, last_observed_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            creator_rows,
        )

        work_rows = []
        for wid in range(1, 10_001):
            cid = ((wid - 1) % 150) + 1
            plat = platforms[cid % 3]
            gr = grades[wid % len(grades)]
            likes = 5000 if gr in ("T3", "T2", "T1") else 120
            r_val = 50.0 if gr in ("T3", "T2", "T1") else 1.2
            m_val = 0.20 if gr in ("T3", "T2", "T1") else 0.0048
            work_rows.append(
                (
                    wid,
                    0,
                    0,
                    cid,
                    plat,
                    f"perf_w_{wid}",
                    f"PerfCreator_{cid}",
                    f"perf_u_{cid}",
                    f"性能压测作品标题 #{wid}",
                    "视频",
                    1730000000 + wid * 10,
                    f"https://www.douyin.com/video/{wid}",
                    likes,
                    25,
                    60,
                    10,
                    12000 if plat == "youtube" else None,
                    "views" if plat == "youtube" else "likes",
                    r_val,
                    m_val,
                    "B",
                    0.15,
                    gr,
                    1,
                    "views" if plat == "youtube" else "likes",
                    100.0,
                    25000,
                    "B",
                    0.15,
                    now_iso,
                    now_iso,
                    now_iso,
                    now_iso,
                )
            )
        conn.executemany(
            "INSERT INTO works("
            "id, is_demo, is_protected_asset, creator_id, platform, platform_work_id, "
            "author_name_snapshot, author_platform_id_snapshot, title, content_type, create_time, work_url, "
            "likes, comments, collects, shares, views, metric_name, r_value, m_value, tier, m_base, grade, "
            "is_frozen, frozen_metric_name, frozen_baseline, frozen_followers, frozen_tier, frozen_m_base, "
            "scored_at, last_observed_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            work_rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings(key, value_json, updated_at) VALUES ('seq:works_id', '{\"last_id\": 10000}', ?)",
            (now_iso,),
        )

        analyses_rows = [
            (wid, "L1", l1_sample, "长青", 0.88, "mock-l1", "mock", now_iso, now_iso)
            for wid in range(9_001, 10_001)
        ]
        conn.executemany(
            "INSERT INTO analyses(work_id, level, result_json, life, confidence, model_name, source, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            analyses_rows,
        )

        tr_rows = [
            (wid, "completed", "mock", f"逐字稿正文样本 #{wid}", "zh", now_iso, now_iso)
            for wid in range(9_001, 10_001)
        ]
        conn.executemany(
            "INSERT INTO transcripts(work_id, status, source, content, language, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            tr_rows,
        )

        sop_rows = [
            (
                0,
                9950 + i,
                f"压测长青SOP #{i}",
                "通用",
                '["douyin"]',
                "长青",
                "钩子公式",
                "结构模板",
                '["反差"]',
                '["检查项"]',
                now_iso,
                now_iso,
            )
            for i in range(1, 51)
        ]
        conn.executemany(
            "INSERT INTO sop_patterns(is_demo, primary_work_id, title, category, platforms_json, life, "
            "hook_formula, structure_template, triggers_json, checklist_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sop_rows,
        )

    endpoints = [
        "/api/v1/dashboard",
        "/api/v1/works?page=1&page_size=20",
        "/api/v1/works/9995",
    ]

    def hit_once(path: str) -> float:
        t0 = time.perf_counter()
        resp = client.get(path)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert resp.status_code == 200
        return elapsed_ms

    for ep in endpoints:
        # Warmup 20 requests
        for _ in range(20):
            hit_once(ep)

        # Sample 200 requests at concurrency = 5
        with ThreadPoolExecutor(max_workers=5) as pool:
            latencies_ms = list(pool.map(hit_once, [ep] * 200))

        latencies_ms.sort()
        p95_ms = latencies_ms[int(len(latencies_ms) * 0.95) - 1]
        assert p95_ms < 200.0, f"{ep} P95 latency {p95_ms:.2f}ms exceeded 200ms baseline"

    rss_mb = _get_current_rss_mb()
    assert rss_mb < 512.0, f"Process RSS {rss_mb:.1f}MB exceeded 512MB baseline"
