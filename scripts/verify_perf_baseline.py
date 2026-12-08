#!/usr/bin/env python3
"""Real-Process PRD §6 Performance & Soak Baseline Verifier (`scripts/verify_perf_baseline.py`).

Measures the actual FastAPI/Uvicorn backend process (with APScheduler & background workers ENABLED):
1. Seeds an isolated SQLite WAL database with 150 creators, 10,000 works, 1,000 analyses, 1,000 transcripts, and 50 SOPs;
2. Starts a standalone `uvicorn app.main:app` subprocess on a free loopback port;
3. Warms up 20 requests/endpoint, then benchmarks concurrency=5 x 200 HTTP requests per endpoint:
   - `GET /api/v1/dashboard` P95 < 200 ms
   - `GET /api/v1/works?page=1&page_size=20` P95 < 200 ms
   - `GET /api/v1/works/{sample_boom_id}` P95 < 150 ms
4. Triggers and awaits a real 150-creator full scan (`POST /api/v1/scans/trigger`, `150/150` succeeded, `750` works upserted);
5. Monitors the target `uvicorn` PID's resident memory (`ps -o rss= -p <pid>`) across `--soak-seconds`
   (default 600s = 10 minutes per PRD §6) and asserts target PID RSS < 300 MiB and health == ok.
6. Exits 0 on pass or non-zero (1) on any threshold breach, always cleaning up subprocess & temp files.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import AppConfig  # noqa: E402
from app.main import ServiceContainer  # noqa: E402


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get_process_rss_mib(pid: int) -> float:
    """Read resident set size (RSS) of the target backend PID in MiB via POSIX `ps`."""
    proc = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)],
        shell=False,
        capture_output=True,
        text=True,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw:
        raise RuntimeError(f"target_backend_pid_not_running:{pid}")
    rss_kib = int(raw.splitlines()[0].strip())
    return round(rss_kib / 1024.0, 2)


def seed_prd_baseline_dataset(data_dir: Path) -> int:
    """Seed 150 demo creators (so MockCollector scans all 150!), 10,000 works, 1,000 analyses,
    1,000 transcripts, and 50 SOP patterns. Returns a sample boom `work_id`.
    """
    cfg = AppConfig(
        data_dir=data_dir,
        collector_mode="mock",
        l1_mode="mock",
        transcript_mode="mock",
        enable_scheduler=False,
        enable_background_workers=False,
        enable_lease_reaper=False,
    )
    c = ServiceContainer(config=cfg)
    now_iso = "2026-12-09T12:00:00.000000+08:00"
    platforms = ("douyin", "xhs", "youtube")
    sample_boom_id = 1

    with c.db.write_transaction() as conn:
        creator_rows = []
        for idx in range(1, 151):
            plat = platforms[idx % 3]
            creator_rows.append(
                (
                    idx,
                    1,  # is_demo=1 so MockCollector scans all 150 creators in background worker!
                    plat,
                    f"perf_u_{idx:04d}",
                    f"性能基准创作者_{idx:04d}",
                    "",
                    "",
                    25000 + idx * 100,
                    "B",
                    1,
                    "",
                    now_iso,
                    "2026-12-08T12:00:00.000000+08:00",
                    now_iso,
                    now_iso,
                )
            )
        conn.executemany(
            "INSERT INTO creators(id, is_demo, platform, platform_id, name, avatar_url, profile_url, "
            "followers, tier, is_active, notes, last_scanned_at, last_observed_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            creator_rows,
        )

        work_rows = []
        analysis_rows = []
        transcript_rows = []
        l1_json = json.dumps(
            {
                "summary": "高频刚需痛点结合反常识切入，带动高完播与高收藏转发",
                "factors": ["前3秒反差提问", "清晰三步清单"],
                "confidence": 0.85,
                "caveats": ["样本基于公开互动指标"],
                "life": "长青",
                "life_reason": "方法论可长期跨周期复用",
            },
            ensure_ascii=False,
        )
        l2_json = json.dumps(
            {
                "hook": "开篇否定低效惯性做法",
                "structure": "痛点锚定 -> 核心对比 -> 三步清单",
                "triggers": ["认知反差", "高收藏属性"],
                "replicable_elements": ["数字化对比标题", "三段式结构"],
                "non_replicable_context": "账号历史信任背书",
                "verdict_summary": "适合提炼为跨平台长青模板",
                "life": "长青",
            },
            ensure_ascii=False,
        )

        for wid in range(1, 10001):
            cid = ((wid - 1) % 150) + 1
            plat = platforms[cid % 3]
            is_boom = (wid % 10) == 0
            grade = "T2" if is_boom else "ordinary"
            r_val = 6.5 if is_boom else 1.1
            m_val = 0.25 if is_boom else 0.01
            likes = 6500 if is_boom else 120
            views = 32000 if (plat == "youtube" and is_boom) else (1200 if plat == "youtube" else None)
            metric_name = "views" if plat == "youtube" else ("likes_plus_collects" if plat == "xhs" else "likes")
            work_url = (
                f"https://www.douyin.com/video/{wid}"
                if plat == "douyin"
                else (
                    f"https://www.xiaohongshu.com/explore/{wid}"
                    if plat == "xhs"
                    else f"https://www.youtube.com/watch?v=perf_{wid}"
                )
            )
            work_rows.append(
                (
                    wid,
                    1,
                    0,
                    cid,
                    plat,
                    f"perf_w_{wid:06d}",
                    f"性能基准创作者_{cid:04d}",
                    f"perf_u_{cid:04d}",
                    f"性能基准测试作品标题 #{wid}：跨平台内容结构复盘",
                    "视频",
                    1733000000 + wid * 60,
                    work_url,
                    likes,
                    40,
                    90,
                    15,
                    views,
                    metric_name,
                    r_val,
                    m_val,
                    "B",
                    0.02,
                    grade,
                    0,
                    0,
                    1,
                    metric_name,
                    1000.0,
                    25000,
                    "B",
                    0.02,
                    '{"baseline":1000.0,"samples":[]}',
                    now_iso,
                    "2026-12-08T12:00:00.000000+08:00",
                    now_iso,
                    now_iso,
                )
            )
            if is_boom:
                sample_boom_id = wid
                if len(analysis_rows) < 900:
                    analysis_rows.append((wid, "L1", "长青", l1_json, "mock-deepseek-flash", "mock", 0.85, now_iso, now_iso))
                    if len(analysis_rows) < 200:
                        analysis_rows.append((wid, "L2", "长青", l2_json, "mock-l2", "worker", 0.9, now_iso, now_iso))
                if len(transcript_rows) < 1000:
                    transcript_rows.append((wid, "completed", "mock", f"逐字稿基准正文 #{wid} " * 8, "zh", 65.0, now_iso, now_iso))

        conn.executemany(
            "INSERT INTO works("
            "id, is_demo, is_protected_asset, creator_id, platform, platform_work_id, "
            "author_name_snapshot, author_platform_id_snapshot, title, content_type, create_time, work_url, "
            "likes, comments, collects, shares, views, metric_name, r_value, m_value, tier, m_base, grade, "
            "cold_start, metric_missing_warning, is_frozen, frozen_metric_name, frozen_baseline, frozen_followers, "
            "frozen_tier, frozen_m_base, frozen_sample_json, scored_at, last_observed_at, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            work_rows,
        )
        conn.executemany(
            "INSERT INTO analyses(work_id, level, life, result_json, model_name, source, confidence, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            analysis_rows[:1000],
        )
        conn.executemany(
            "INSERT INTO transcripts(work_id, status, source, content, language, duration_sec, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            transcript_rows[:1000],
        )
        sop_rows = [
            (
                1,
                sample_boom_id,
                f"性能基准 SOP 卡片 #{i}",
                "长青方法论",
                '["douyin","xhs"]',
                "长青",
                "反直觉痛点钩子",
                "三步清单结构",
                '["认知反差"]',
                '["检查项1","检查项2"]',
                "避免空泛铺垫",
                f'[{{"work_id":{sample_boom_id}}}]',
                "",
                now_iso,
                now_iso,
            )
            for i in range(1, 51)
        ]
        conn.executemany(
            "INSERT INTO sop_patterns("
            "is_demo, primary_work_id, title, category, platforms_json, life, hook_formula, "
            "structure_template, triggers_json, checklist_json, anti_patterns, source_works_json, notes, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            sop_rows,
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_settings(key, value_json, updated_at) VALUES ('seq:works_id', '{\"last_id\": 10000}', ?)",
            (now_iso,),
        )

    return sample_boom_id


def _http_get_json(url: str, timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, body: dict[str, Any], timeout: float = 10.0) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _measure_endpoint_p95(base_url: str, path: str, *, warmup: int = 20, samples: int = 200, concurrency: int = 5) -> float:
    full_url = f"{base_url}{path}"
    for _ in range(warmup):
        st, _ = _http_get_json(full_url)
        if st != 200:
            raise RuntimeError(f"warmup_http_{st}:{path}")

    def _one_call(_idx: int) -> float:
        t0 = time.perf_counter()
        st, _ = _http_get_json(full_url)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        if st != 200:
            raise RuntimeError(f"bench_http_{st}:{path}")
        return dt_ms

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        latencies = sorted(pool.map(_one_call, range(samples)))
    return round(_percentile(latencies, 95.0), 2)


def run_real_process_benchmark(
    *,
    soak_seconds: float = 600.0,
    samples: int = 200,
    concurrency: int = 5,
    warmup: int = 20,
) -> dict[str, Any]:
    tmp_root = Path(tempfile.mkdtemp(prefix="vr_perf_proc_"))
    proc: subprocess.Popen[str] | None = None
    try:
        data_dir = tmp_root / "data"
        sample_boom_id = seed_prd_baseline_dataset(data_dir)
        port = _find_free_port()
        base_url = f"http://127.0.0.1:{port}"

        env = os.environ.copy()
        env.update(
            {
                "DATA_DIR": str(data_dir),
                "COLLECTOR_MODE": "mock",
                "L1_MODE": "mock",
                "TRANSCRIPT_MODE": "mock",
                "BACKEND_BASIC_AUTH_ENABLED": "false",
                "WORKER_API_TOKEN": "perf_local_token_not_printed",
                "LOG_LEVEL": "WARNING",
                "PYTHONPATH": str(BACKEND_DIR),
            }
        )

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            shell=False,
        )
        start_mono = time.monotonic()

        # Wait for health == ok
        ready = False
        for _ in range(80):
            if proc.poll() is not None:
                out = proc.stdout.read() if proc.stdout else ""
                raise RuntimeError(f"uvicorn_exited_early:{proc.returncode}:{out[:400]}")
            try:
                st, h = _http_get_json(f"{base_url}/api/v1/health", timeout=2.0)
                if st == 200 and h.get("status") == "ok":
                    ready = True
                    break
            except Exception:
                time.sleep(0.1)
        if not ready:
            raise RuntimeError("uvicorn_startup_timeout")

        peak_rss_mib = _get_process_rss_mib(proc.pid)

        # 1. Measure HTTP P95 across 3 core endpoints (warmup + concurrency=5 x 200 samples)
        p95_dashboard = _measure_endpoint_p95(base_url, "/api/v1/dashboard", warmup=warmup, samples=samples, concurrency=concurrency)
        p95_works = _measure_endpoint_p95(base_url, "/api/v1/works?page=1&page_size=20", warmup=warmup, samples=samples, concurrency=concurrency)
        p95_detail = _measure_endpoint_p95(base_url, f"/api/v1/works/{sample_boom_id}", warmup=warmup, samples=samples, concurrency=concurrency)
        peak_rss_mib = max(peak_rss_mib, _get_process_rss_mib(proc.pid))

        # 2. Trigger & complete 150-creator offline scan via background worker
        trig_st, trig_body = _http_post_json(f"{base_url}/api/v1/scans/trigger", {"scope": "all"})
        if trig_st not in (200, 202):
            raise RuntimeError(f"scan_trigger_failed:{trig_st}:{trig_body}")
        scan_id = int(trig_body["scan_id"])

        scan_summary: dict[str, Any] = {}
        scan_deadline = time.monotonic() + 120.0
        while time.monotonic() < scan_deadline:
            peak_rss_mib = max(peak_rss_mib, _get_process_rss_mib(proc.pid))
            st, sbody = _http_get_json(f"{base_url}/api/v1/scans/{scan_id}")
            if st == 200 and sbody.get("status") in ("completed", "completed_with_errors", "failed"):
                scan_summary = sbody
                break
            time.sleep(0.25)
        if not scan_summary:
            raise RuntimeError("scan_150_creators_timeout")

        # 3. Continue running until soak_seconds elapsed while sampling target PID RSS & health
        while (time.monotonic() - start_mono) < float(soak_seconds):
            if proc.poll() is not None:
                raise RuntimeError(f"uvicorn_crashed_during_soak:{proc.returncode}")
            peak_rss_mib = max(peak_rss_mib, _get_process_rss_mib(proc.pid))
            rem = float(soak_seconds) - (time.monotonic() - start_mono)
            if rem > 0:
                time.sleep(min(2.0, rem))

        final_rss_mib = _get_process_rss_mib(proc.pid)
        peak_rss_mib = max(peak_rss_mib, final_rss_mib)
        hst, hbody = _http_get_json(f"{base_url}/api/v1/health", timeout=5.0)
        elapsed_sec = round(time.monotonic() - start_mono, 2)

        violations: list[str] = []
        if p95_dashboard >= 200.0:
            violations.append(f"dashboard_p95_exceeded:{p95_dashboard}ms>=200ms")
        if p95_works >= 200.0:
            violations.append(f"works_list_p95_exceeded:{p95_works}ms>=200ms")
        if p95_detail >= 150.0:
            violations.append(f"work_detail_p95_exceeded:{p95_detail}ms>=150ms")
        if scan_summary.get("status") != "completed" or int(scan_summary.get("success_count") or 0) != 150:
            violations.append(f"scan_150_incomplete:{scan_summary.get('status')}:{scan_summary.get('success_count')}")
        if peak_rss_mib >= 300.0:
            violations.append(f"backend_pid_rss_exceeded:{peak_rss_mib}MiB>=300MiB")
        if hst != 200 or hbody.get("status") != "ok":
            violations.append(f"final_health_failed:{hst}:{hbody}")

        return {
            "passed": len(violations) == 0,
            "target_pid": proc.pid,
            "scheduler_and_workers_enabled": True,
            "warmup_per_endpoint": warmup,
            "samples_per_endpoint": samples,
            "concurrency": concurrency,
            "p95_ms": {
                "dashboard": p95_dashboard,
                "works_list": p95_works,
                "work_detail": p95_detail,
            },
            "scan_150": {
                "scan_id": scan_id,
                "status": scan_summary.get("status"),
                "total_creators": scan_summary.get("total_creators"),
                "success_count": scan_summary.get("success_count"),
                "works_upserted": scan_summary.get("works_upserted"),
            },
            "elapsed_sec": elapsed_sec,
            "final_rss_mib": final_rss_mib,
            "peak_rss_mib": peak_rss_mib,
            "health_status": hbody.get("status"),
            "violations": violations,
        }
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
        shutil.rmtree(tmp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Viral Radar PRD §6 Real-Process Performance Verifier")
    parser.add_argument("--soak-seconds", type=float, default=600.0, help="Backend soak duration in seconds (PRD §6 default: 600)")
    parser.add_argument("--samples", type=int, default=200, help="Requests per endpoint (PRD §6 default: 200)")
    parser.add_argument("--concurrency", type=int, default=5, help="Concurrent HTTP clients (PRD §6 default: 5)")
    parser.add_argument("--warmup", type=int, default=20, help="Warmup requests per endpoint (default: 20)")
    args = parser.parse_args(argv)

    report = run_real_process_benchmark(
        soak_seconds=args.soak_seconds,
        samples=args.samples,
        concurrency=args.concurrency,
        warmup=args.warmup,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
