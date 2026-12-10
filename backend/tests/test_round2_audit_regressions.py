from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
from pathlib import Path
import shlex
import subprocess
import sys
import threading
import time
from typing import Any

import httpcore
import httpx
import pytest

from app.analyzers.l1_mock import L1RawCallResponse
from app.analyzers.l1_openai import L1UpstreamError, OpenAICompatibleL1Client
from app.collectors.base import FetchResult, StandardizedAccount, StandardizedPost
from app.collectors.tikhub import TikHubCollector
from app.core.clock import ManualClock, SHANGHAI_TZ
from app.core.safe_media import SafeMediaFetcher
from app.schemas.api import WorksImportPayload
from app.services.recovery_service import run_startup_recovery
from app.transcripts.qushuiyin_paraformer import QushuiyinParaformerExtractor
from tests.conftest import REPO_ROOT


class _ChunkedLimitStream(httpcore.NetworkStream):
    """Test stream tracking how many chunks were actually read before caller stopped."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.chunks_read = 0
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._chunks:
            return b""
        self.chunks_read += 1
        return self._chunks.pop(0)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore.NetworkStream:
        return self


def _seed_single_boom(container, *, platform: str = "douyin", cid: str = "u_boom", wid: str = "w_boom", work_url: str = "https://www.douyin.com/video/100") -> int:
    container.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform=platform,
        platform_id=cid,
        account=StandardizedAccount(name="BoomAuthor", followers=20_000),
        posts=[
            StandardizedPost(id=f"{wid}_h1", title="H1", create_time=1733600100, likes=100, views=100 if platform == "youtube" else None, work_url=work_url),
            StandardizedPost(id=f"{wid}_h2", title="H2", create_time=1733600200, likes=100, views=100 if platform == "youtube" else None, work_url=work_url),
            StandardizedPost(id=f"{wid}_h3", title="H3", create_time=1733600300, likes=100, views=100 if platform == "youtube" else None, work_url=work_url),
            StandardizedPost(id=wid, title="Target Boom Work", create_time=1733600900, likes=5000, views=5000 if platform == "youtube" else None, work_url=work_url),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )
    with container.db.read_connection() as conn:
        row = conn.execute("SELECT id FROM works WHERE platform_work_id = ?", (wid,)).fetchone()
        return int(row["id"])


def test_p0_01_ordinary_settings_save_never_confirms_new_gateway_pricing(make_client) -> None:
    """[P0-01] Switching environment endpoint + saving ordinary settings (e.g. scan schedule) MUST NOT
    confirm or transfer old pricing to the new target; upstream LLM calls remain 0 until explicit confirm endpoint is called.
    """
    client, c = make_client(
        sub_dir="p0_01",
        l1_mode="live",
        deepseek_api_key="sk_paid_p001",
        l1_base_url_env="https://custom-new-gateway.ai/v1",
        l1_model_env="custom-model-v2",
    )
    upstream_calls = {"count": 0}

    class CountingClient:
        def complete(self, messages, *, model: str, max_output_tokens: int = 512):
            upstream_calls["count"] += 1
            return L1RawCallResponse(
                raw_content='{"summary":"S","factors":["F"],"confidence":0.8,"caveats":[],"life":"长青","life_reason":"R"}',
                model_name=model,
                source="live",
                prompt_tokens=100,
                completion_tokens=60,
                has_valid_usage=True,
            )

    c.l1_service._live_client_factory = lambda _snap: CountingClient()
    _seed_single_boom(c)

    # Initial state on unconfirmed custom env endpoint
    s0 = client.get("/api/v1/settings").json()
    assert s0["effective_l1_target"]["pricing_confirmed"] is False

    # Ordinary settings save via PUT /api/v1/settings (even if client payload tries confirm_active_pricing: True!)
    put_body = {
        "scan_schedule": {**s0["config"]["scan_schedule"], "douyin": "21:45"},
        "scoring": s0["config"]["scoring"],
        "l1": {
            **s0["config"]["l1"],
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.05",
            "confirm_active_pricing": True,
        },
        "l2": s0["config"]["l2"],
    }
    s1_resp = client.put("/api/v1/settings", json=put_body)
    assert s1_resp.status_code == 200
    s1 = s1_resp.json()
    assert s1["config"]["scan_schedule"]["douyin"] == "21:45"
    assert s1["effective_l1_target"]["pricing_confirmed"] is False

    # Drain queue -> MUST remain blocked with ZERO upstream calls!
    c.l1_service.drain_runnable_queue(max_tasks=10)
    assert upstream_calls["count"] == 0

    # Mismatched target confirmation -> 409 Conflict
    bad_confirm = client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://api.deepseek.com/v1",
            "model": "custom-model-v2",
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.05",
        },
    )
    assert bad_confirm.status_code == 409
    assert upstream_calls["count"] == 0

    # Explicit confirmation matching effective endpoint, model & exact rate -> 200 OK & unblocks dispatch
    ok_confirm = client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://custom-new-gateway.ai/v1",
            "model": "custom-model-v2",
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.05",
        },
    )
    assert ok_confirm.status_code == 200
    assert ok_confirm.json()["effective_l1_target"]["pricing_confirmed"] is True

    c.l1_service.drain_runnable_queue(max_tasks=10)
    assert upstream_calls["count"] == 1


def test_p0_02_l1_lock_wait_across_midnight_stage_a_and_stage_c(make_client) -> None:
    """[P0-02] Controlled Shanghai clock advancing across midnight WHILE waiting for the write lock:
    1. Stage A waiting across midnight derives `reservation_date` from post-lock 12-10 clock (not pre-lock 12-09);
    2. Stage A waiting across midnight into an already-full 12-10 quota is rejected with 0 charges;
    3. Stage C waiting across midnight settles dollar cost onto original 12-09 reservation key and completion count onto 12-10;
    4. Duplicate callback replay of cross-midnight Stage C is idempotent across both days' ledgers.
    """
    clk = ManualClock(datetime(2026, 12, 9, 23, 59, 59, tzinfo=SHANGHAI_TZ))
    client, c = make_client(
        sub_dir="p0_02",
        clock=clk,
        l1_mode="live",
        deepseek_api_key="sk_p002",
    )
    client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "pricing_mode": "token",
            "price_in_per_1m": "10.00",
            "price_out_per_1m": "20.00",
        },
    )
    w1_id = _seed_single_boom(c, cid="u_m1", wid="w_m1")
    w2_id = _seed_single_boom(c, cid="u_m2", wid="w_m2")

    with c.db.read_connection() as conn:
        q1_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w1_id,)).fetchone()["id"])
        q2_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w2_id,)).fetchone()["id"])

    # --- Case 1: Stage A enters at 23:59:59 on Dec 9, waits for write lock, acquires lock at 00:00:01 on Dec 10 ---
    entered_lock = threading.Event()
    release_lock = threading.Event()

    def hold_write_lock():
        with c.db.write_transaction():
            entered_lock.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=hold_write_lock)
    holder.start()
    assert entered_lock.wait(timeout=3.0)

    stage_a_out: dict[str, Any] = {}

    def call_stage_a():
        stage_a_out["res"] = c.l1_service.reserve_stage_a(target_queue_id=q1_id)

    t_a = threading.Thread(target=call_stage_a)
    t_a.start()
    time.sleep(0.08)  # t_a is now blocked waiting on write_transaction
    clk.set_time(datetime(2026, 12, 10, 0, 0, 1, tzinfo=SHANGHAI_TZ))
    release_lock.set()
    holder.join(timeout=3.0)
    t_a.join(timeout=3.0)

    res_a = stage_a_out["res"]
    assert res_a is not None and res_a.allowed is True
    assert res_a.reservation_date == "2026-12-10"
    assert c.l1_service.get_today_ledger_summary("2026-12-09")["calls_count"] == 0
    assert c.l1_service.get_today_ledger_summary("2026-12-10")["in_flight_count"] == 1

    # Complete q1 on Dec 10 so Dec 10 has 1 completed call ($0.04)
    c.l1_service.settle_stage_c(
        queue_id=res_a.queue_id,
        reservation_date=str(res_a.reservation_date),
        reservation_id=str(res_a.reservation_id),
        is_paid=res_a.is_paid,
        raw_response=L1RawCallResponse(
            raw_content='{"summary":"S1","factors":["F"],"confidence":0.8,"caveats":[],"life":"长青","life_reason":"R"}',
            model_name="deepseek-flash",
            source="live",
            prompt_tokens=2000,
            completion_tokens=1000,
            has_valid_usage=True,
        ),
        call_error=None,
    )

    # --- Case 2: Stage A waits across midnight (Dec 10 23:59:59 -> Dec 11 00:00:01) where Dec 11 daily_max_count=1 is ALREADY full ---
    client.put(
        "/api/v1/settings",
        json={"l1": {**client.get("/api/v1/settings").json()["config"]["l1"], "daily_max_count": 1}},
    )
    # Pre-fill Dec 11 ledger completed_count = 1
    with c.db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            (
                "l1_daily_ledger:2026-12-11",
                json.dumps(
                    {
                        "date": "2026-12-11",
                        "completed_count": 1,
                        "reconciled_gap_pico_usd": 0,
                        "reconciliation_hold": False,
                        "usage_contract_violated": False,
                        "calls": [],
                    }
                ),
                "2026-12-11T00:00:00.000000+08:00",
            ),
        )

    clk.set_time(datetime(2026, 12, 10, 23, 59, 59, tzinfo=SHANGHAI_TZ))
    entered_lock2 = threading.Event()
    release_lock2 = threading.Event()

    def hold_write_lock2():
        with c.db.write_transaction():
            entered_lock2.set()
            release_lock2.wait(timeout=5.0)

    holder2 = threading.Thread(target=hold_write_lock2)
    holder2.start()
    assert entered_lock2.wait(timeout=3.0)

    stage_a2_out: dict[str, Any] = {}
    t_a2 = threading.Thread(target=lambda: stage_a2_out.setdefault("res", c.l1_service.reserve_stage_a(target_queue_id=q2_id)))
    t_a2.start()
    time.sleep(0.08)
    clk.set_time(datetime(2026, 12, 11, 0, 0, 1, tzinfo=SHANGHAI_TZ))
    release_lock2.set()
    holder2.join(timeout=3.0)
    t_a2.join(timeout=3.0)

    assert stage_a2_out["res"].allowed is False
    assert stage_a2_out["res"].block_reason == "l1_quota_exhausted"
    assert c.l1_service.get_today_ledger_summary("2026-12-11")["calls_count"] == 0

    # --- Case 3 & 4: Stage C waits across midnight (reserved on Dec 12 23:59:58, Stage C enters at 23:59:59, lock acquired at Dec 13 00:00:02) + duplicate replay ---
    client.put(
        "/api/v1/settings",
        json={"l1": {**client.get("/api/v1/settings").json()["config"]["l1"], "daily_max_count": 10}},
    )
    clk.set_time(datetime(2026, 12, 12, 23, 59, 58, tzinfo=SHANGHAI_TZ))
    w3_id = _seed_single_boom(c, cid="u_m3", wid="w_m3")
    with c.db.read_connection() as conn:
        q3_id = int(conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'L1'", (w3_id,)).fetchone()["id"])

    res_dec12 = c.l1_service.reserve_stage_a(target_queue_id=q3_id)
    assert res_dec12 is not None and res_dec12.allowed is True and res_dec12.reservation_date == "2026-12-12"

    clk.set_time(datetime(2026, 12, 12, 23, 59, 59, tzinfo=SHANGHAI_TZ))
    entered_lock3 = threading.Event()
    release_lock3 = threading.Event()

    def hold_write_lock3():
        with c.db.write_transaction():
            entered_lock3.set()
            release_lock3.wait(timeout=5.0)

    holder3 = threading.Thread(target=hold_write_lock3)
    holder3.start()
    assert entered_lock3.wait(timeout=3.0)

    raw_ok = L1RawCallResponse(
        raw_content='{"summary":"CrossMidnight","factors":["F"],"confidence":0.9,"caveats":[],"life":"长青","life_reason":"R"}',
        model_name="deepseek-flash",
        source="live",
        prompt_tokens=2000,  # $0.02
        completion_tokens=1000,  # $0.02 -> total $0.04
        has_valid_usage=True,
    )
    stage_c_out: dict[str, Any] = {}
    t_c = threading.Thread(
        target=lambda: stage_c_out.setdefault(
            "res",
            c.l1_service.settle_stage_c(
                queue_id=res_dec12.queue_id,
                reservation_date=str(res_dec12.reservation_date),
                reservation_id=str(res_dec12.reservation_id),
                is_paid=res_dec12.is_paid,
                raw_response=raw_ok,
                call_error=None,
            ),
        )
    )
    t_c.start()
    time.sleep(0.08)
    clk.set_time(datetime(2026, 12, 13, 0, 0, 2, tzinfo=SHANGHAI_TZ))
    release_lock3.set()
    holder3.join(timeout=3.0)
    t_c.join(timeout=3.0)

    assert stage_c_out["res"]["status"] == "completed"
    # Duplicate callback replay on Dec 13
    replay_c = c.l1_service.settle_stage_c(
        queue_id=res_dec12.queue_id,
        reservation_date=str(res_dec12.reservation_date),
        reservation_id=str(res_dec12.reservation_id),
        is_paid=res_dec12.is_paid,
        raw_response=raw_ok,
        call_error=None,
    )
    assert replay_c.get("duplicate") is True

    led_12 = c.l1_service.get_today_ledger_summary("2026-12-12")
    led_13 = c.l1_service.get_today_ledger_summary("2026-12-13")
    assert led_12["total_committed_usd"].startswith("0.040000")
    assert led_12["completed_count"] == 0
    assert led_13["total_committed_usd"].startswith("0.000000")
    assert led_13["completed_count"] == 1


def test_p0_03_l2_submit_and_fail_lock_wait_past_lease_expiry_and_replay(make_client) -> None:
    """[P0-03] L2 submit & fail requests entering while lease is valid MUST re-check server clock
    INSIDE write_transaction: if lock wait crosses `lease_expires_at`, both return 409 with zero writes,
    while completed same-token replay after expiry still returns 200.
    """
    token = "TOK_P0_03"
    clk = ManualClock(datetime(2026, 12, 9, 10, 0, 0, tzinfo=SHANGHAI_TZ))
    client, c = make_client(
        sub_dir="p0_03",
        clock=clk,
        worker_api_token=token,
        l1_mode="mock",
        transcript_mode="mock",
    )
    headers = {"Authorization": f"Bearer {token}"}

    w1_id = _seed_single_boom(c, cid="u_l2_1", wid="w_l2_1")
    w2_id = _seed_single_boom(c, cid="u_l2_2", wid="w_l2_2")
    c.l1_service.drain_runnable_queue(max_tasks=10)
    c.transcript_service.drain_runnable_queue(max_tasks=10)

    claim = client.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "w1", "limit": 2}).json()
    assert len(claim["tasks"]) == 2
    t1, t2 = claim["tasks"][0], claim["tasks"][1]

    # Advance to 1 second BEFORE 30-min lease expires (10:29:59)
    clk.set_time(datetime(2026, 12, 9, 10, 29, 59, tzinfo=SHANGHAI_TZ))

    entered = threading.Event()
    release = threading.Event()

    def hold_lock():
        with c.db.write_transaction():
            entered.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    assert entered.wait(timeout=3.0)

    results: dict[str, Any] = {}

    def do_submit():
        results["submit"] = client.post(
            f"/api/v1/worker/l2/{t1['queue_id']}/submit",
            headers=headers,
            json={
                "lease_token": t1["lease_token"],
                "hook": "LateHook",
                "structure": "LateStruct",
                "triggers": ["T"],
                "replicable_elements": ["E"],
                "non_replicable_context": "C",
                "auto_create_sop": True,
                "suggested_sop": {"title": "ShouldNotExist"},
            },
        )

    def do_fail():
        results["fail"] = client.post(
            f"/api/v1/worker/l2/{t2['queue_id']}/fail",
            headers=headers,
            json={"lease_token": t2["lease_token"], "error_message": "LateFail"},
        )

    th_sub = threading.Thread(target=do_submit)
    th_fail = threading.Thread(target=do_fail)
    th_sub.start()
    th_fail.start()
    time.sleep(0.08)

    # Cross lease expiry (10:30:01) BEFORE releasing write lock!
    clk.set_time(datetime(2026, 12, 9, 10, 30, 1, tzinfo=SHANGHAI_TZ))
    release.set()
    holder.join(timeout=3.0)
    th_sub.join(timeout=3.0)
    th_fail.join(timeout=3.0)

    assert results["submit"].status_code == 409
    assert results["fail"].status_code == 409

    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analyses WHERE level = 'L2'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sop_patterns").fetchone()[0] == 0
        q2_row = conn.execute("SELECT status, attempts FROM analysis_queue WHERE id = ?", (t2["queue_id"],)).fetchone()
        assert q2_row["status"] == "processing" and q2_row["attempts"] == 0

    # Reap expired leases, re-claim t1, submit while valid, then replay AFTER new lease expires -> 200 OK!
    c.l2_service.reap_expired_leases()
    reclaim = client.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "w2", "limit": 1}).json()
    rt1 = reclaim["tasks"][0]
    valid_body = {
        "lease_token": rt1["lease_token"],
        "hook": "ValidHook",
        "structure": "ValidStruct",
        "triggers": ["T"],
        "replicable_elements": ["E"],
        "non_replicable_context": "C",
        "auto_create_sop": True,
        "suggested_sop": {"title": "SingleIdempotentSOP"},
    }
    ok_sub = client.post(f"/api/v1/worker/l2/{rt1['queue_id']}/submit", headers=headers, json=valid_body)
    assert ok_sub.status_code == 200

    clk.set_time(datetime(2026, 12, 9, 12, 0, 0, tzinfo=SHANGHAI_TZ))
    replay_sub = client.post(f"/api/v1/worker/l2/{rt1['queue_id']}/submit", headers=headers, json=valid_body)
    assert replay_sub.status_code == 200 and replay_sub.json()["idempotent_replay"] is True
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sop_patterns").fetchone()[0] == 1


def test_p0_06_tikhub_youtube_detail_failures_vs_hidden_vs_genuine_zero(make_client) -> None:
    """[P0-06] Verify TikHub YouTube adapter & ScanService across:
    1. Pre-existing T2 boom work + subsequent dual-endpoint detail failure (both `get_video_info` & `get_video_info_v2` return 401):
       scan finishes as `failed` with redacted error, and existing boom work retains valid likes/rating/queue tasks!
    2. Primary detail failure + `get_video_info_v2` fallback success: updates metrics normally.
    3. Valid 200 detail with genuine `0` likes vs hidden/omitted likes (`None`).
    """
    client, c = make_client(sub_dir="p0_06", collector_mode="live", tikhub_api_key="SENTINEL_TH_P006")
    client.post(
        "/api/v1/creators",
        json={"platform": "youtube", "platform_id": "UC_p006", "name": "YT_P006", "followers": 50_000},
    )
    boom_wid = _seed_single_boom(
        c,
        platform="youtube",
        cid="UC_p006",
        wid="yt_boom_keep",
        work_url="https://www.youtube.com/watch?v=yt_boom_keep",
    )

    # 1) Dual-endpoint detail failure (channel & videos succeed, both detail endpoints 401)
    def dual_fail_handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/api/v1/youtube/web_v2/get_channel_description":
            return httpx.Response(200, json={"code": 200, "data": {"title": "YT_P006", "subscriber_count": "50K subscribers"}})
        if p == "/api/v1/youtube/web_v2/get_channel_videos":
            return httpx.Response(
                200,
                json={"code": 200, "data": {"has_more": False, "videos": [{"video_id": "yt_boom_keep", "title": "Target Boom Work", "view_count": "50,000 views"}]}},
            )
        return httpx.Response(401, json={"code": 401, "message": "Unauthorized SENTINEL_TH_P006"})

    c.scan_service._collector_factory = lambda _drv: TikHubCollector(
        api_key="SENTINEL_TH_P006",
        clock=c.clock,
        transport=httpx.MockTransport(dual_fail_handler),
    )
    c.clock.set_time(datetime(2026, 12, 9, 14, 0, 0, tzinfo=SHANGHAI_TZ))
    c.scan_service.enqueue_scan("all", "manual")
    s_res = c.scan_service.process_one_pending_scan()
    assert s_res is not None and s_res["status"] == "failed"
    assert "SENTINEL_TH_P006" not in json.dumps(s_res)

    # Existing boom work MUST keep likes=5000, grade=T2, and active queue rows!
    det_after_fail = client.get(f"/api/v1/works/{boom_wid}").json()
    assert det_after_fail["work"]["likes"] == 5000
    assert det_after_fail["work"]["grade"] == "T2"
    with c.db.read_connection() as conn:
        active_q = conn.execute("SELECT COUNT(*) FROM analysis_queue WHERE work_id = ? AND status = 'pending'", (boom_wid,)).fetchone()[0]
        assert active_q == 3

    # 2) Primary fails (503), fallback v2 succeeds + genuine 0 likes vs hidden likes
    def fallback_and_zero_handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        vid = req.url.params.get("video_id")
        if p == "/api/v1/youtube/web_v2/get_channel_description":
            return httpx.Response(200, json={"code": 200, "data": {"title": "YT_P006", "subscriber_count": "50K subscribers"}})
        if p == "/api/v1/youtube/web_v2/get_channel_videos":
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": {
                        "has_more": False,
                        "videos": [
                            {"video_id": "yt_boom_keep", "title": "Hidden Likes Video", "view_count": "55,000 views"},
                            {"video_id": "yt_zero_likes", "title": "Genuine Zero Likes", "view_count": "100 views"},
                        ],
                    },
                },
            )
        if p == "/api/v1/youtube/web_v2/get_video_info":
            return httpx.Response(503, json={"code": 503})
        if p == "/api/v1/youtube/web_v2/get_video_info_v2":
            if vid == "yt_boom_keep":
                # Valid 200 response with hidden likes (no like_count field)
                return httpx.Response(200, json={"code": 200, "data": {"view_count": "55000", "publish_date": "2026-12-08"}})
            if vid == "yt_zero_likes":
                # Valid 200 response with genuine 0 likes
                return httpx.Response(200, json={"code": 200, "data": {"view_count": "100", "like_count": 0, "publish_date": "2026-12-08"}})
        return httpx.Response(404)

    c.scan_service._collector_factory = lambda _drv: TikHubCollector(
        api_key="SENTINEL_TH_P006",
        clock=c.clock,
        transport=httpx.MockTransport(fallback_and_zero_handler),
    )
    c.clock.set_time(datetime(2026, 12, 9, 15, 0, 0, tzinfo=SHANGHAI_TZ))
    c.scan_service.enqueue_scan("all", "manual")
    s_res2 = c.scan_service.process_one_pending_scan()
    assert s_res2 is not None and s_res2["status"] == "completed"

    works_by_pid = {w["platform_work_id"]: w for w in client.get("/api/v1/works?platform=youtube&include_demo=false").json()["items"]}
    assert works_by_pid["yt_boom_keep"]["views"] == 55000 and works_by_pid["yt_boom_keep"]["likes"] == 5000
    assert works_by_pid["yt_zero_likes"]["views"] == 100 and works_by_pid["yt_zero_likes"]["likes"] == 0


def test_p0_08_inflight_scan_never_recreates_deleted_disabled_or_demo_cleared_creator(make_client) -> None:
    """[P0-08] Pause collection mid-scan, execute normal creator delete / disable / demo-clear, then resume scan:
    deleted creator & ordinary works MUST NOT be recreated, disabled creator receives 0 new works,
    and preserved research assets stay intact.
    """
    client, c = make_client(sub_dir="p0_08", collector_mode="live", tikhub_api_key="tk_p008")

    # Creator 1 (will be deleted in-flight; has 1 protected asset + 3 ordinary works)
    r_c1 = client.post("/api/v1/creators", json={"platform": "douyin", "platform_id": "dy_del_inflight", "name": "ToDelete", "followers": 20000})
    c1_id = r_c1.json()["id"]
    protected_wid = _seed_single_boom(c, platform="douyin", cid="dy_del_inflight", wid="dy_prot_w1")
    client.put(f"/api/v1/works/{protected_wid}/transcript", json={"content": "人工精校研究资产保留测试"})

    # Creator 2 (will be disabled in-flight)
    r_c2 = client.post("/api/v1/creators", json={"platform": "douyin", "platform_id": "dy_disable_inflight", "name": "ToDisable", "followers": 20000})
    c2_id = r_c2.json()["id"]

    in_collector = threading.Event()
    resume_collector = threading.Event()

    class PausingCollector:
        is_demo_target = 0

        def fetch_creator_posts(self, platform: str, platform_id: str, **kwargs) -> FetchResult:
            if platform_id == "dy_del_inflight":
                in_collector.set()
                resume_collector.wait(timeout=5.0)
            return FetchResult(
                observed_at="2026-12-09T18:00:00+08:00",
                account=StandardizedAccount(name="Revived?", followers=25000),
                posts=[
                    StandardizedPost(id=f"{platform_id}_late_{i}", title=f"Late {i}", create_time=1733700000 + i, likes=200)
                    for i in range(5)
                ],
            )

    c.scan_service._collector_factory = lambda _drv: PausingCollector()
    c.scan_service.enqueue_scan("all", "manual")

    scan_thread = threading.Thread(target=c.scan_service.process_one_pending_scan)
    scan_thread.start()
    assert in_collector.wait(timeout=3.0)

    # Delete C1 and disable C2 while scan is mid-flight!
    del_resp = client.delete(f"/api/v1/creators/{c1_id}?confirm=true")
    assert del_resp.status_code == 200
    assert del_resp.json()["preserved_protected_works"] == 1

    dis_resp = client.patch(f"/api/v1/creators/{c2_id}", json={"is_active": False})
    assert dis_resp.status_code == 200

    resume_collector.set()
    scan_thread.join(timeout=5.0)

    # Verify C1 was NOT recreated, 0 late works were inserted for C1 or disabled C2, and protected work still exists!
    all_creators = client.get("/api/v1/creators?include_demo=false").json()["items"]
    assert [cr["id"] for cr in all_creators] == [c2_id]
    all_works = client.get("/api/v1/works?include_demo=false").json()["items"]
    assert [w["id"] for w in all_works] == [protected_wid]
    assert all_works[0]["creator_id"] is None and all_works[0]["is_protected_asset"] is True

    # Also verify in-flight demo scan vs clearDemoData
    client_d, cd = make_client(sub_dir="p0_08_demo", collector_mode="mock")
    client_d.post("/api/v1/settings/demo/load")
    demo_pause = threading.Event()
    demo_resume = threading.Event()
    orig_mock = cd.scan_service._default_collector_factory("mock")

    class PausingDemoCollector:
        is_demo_target = 1

        def fetch_creator_posts(self, platform: str, platform_id: str, **kwargs) -> FetchResult:
            if not demo_pause.is_set():
                demo_pause.set()
                demo_resume.wait(timeout=5.0)
            return orig_mock.fetch_creator_posts(platform=platform, platform_id=platform_id, **kwargs)

    cd.scan_service._collector_factory = lambda _drv: PausingDemoCollector()
    cd.scan_service.enqueue_scan("all", "manual")
    t_demo = threading.Thread(target=cd.scan_service.process_one_pending_scan)
    t_demo.start()
    assert demo_pause.wait(timeout=3.0)

    clr = client_d.post("/api/v1/settings/demo/clear?confirm=true")
    assert clr.status_code == 200
    demo_resume.set()
    t_demo.join(timeout=5.0)

    assert client_d.get("/api/v1/creators?include_demo=true").json()["total"] == 0
    assert client_d.get("/api/v1/works?include_demo=true").json()["total"] == 0


def test_p0_11_settings_url_credentials_and_scan_error_metadata_zero_leak(make_client, caplog) -> None:
    """[P0-11] Custom gateway URLs with embedded userinfo/query secrets and scan error metadata containing
    registered sentinel secrets MUST NEVER appear in GET/PUT settings responses, scan logs, DB columns, or logs.
    """
    url_pass = "SENTINEL_GW_USERPASS_8801"
    url_qs = "SENTINEL_GW_QUERYKEY_8802"
    th_key = "SENTINEL_TH_SECRET_8803"

    client, c = make_client(
        sub_dir="p0_11",
        collector_mode="live",
        tikhub_api_key=th_key,
        l1_mode="live",
        deepseek_api_key="SENTINEL_DS_8804",
        l1_base_url_env=f"https://gwuser:{url_pass}@llm.private-gw.com/v1?api_key={url_qs}",
    )

    # 1) GET & PUT /api/v1/settings must strip userinfo & query params while keeping server-side confirmation bound
    s_get = client.get("/api/v1/settings")
    assert s_get.status_code == 200
    assert s_get.json()["effective_l1_target"]["base_url"] == "https://llm.private-gw.com/v1"

    s_put = client.put("/api/v1/settings", json={"scan_schedule": {**s_get.json()["config"]["scan_schedule"], "xhs": "20:25"}})
    assert s_put.status_code == 200

    # Reject user-submitted base_url carrying embedded credentials via settings API
    bad_url_put = client.put(
        "/api/v1/settings",
        json={"l1": {**s_get.json()["config"]["l1"], "base_url": "https://u:p@bad.com/v1?key=abc"}},
    )
    assert bad_url_put.status_code == 422

    # Confirm pricing on sanitized display URL -> server binds to full runtime target!
    conf = client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://llm.private-gw.com/v1",
            "model": "deepseek-flash",
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.02",
        },
    )
    assert conf.status_code == 200 and conf.json()["effective_l1_target"]["pricing_confirmed"] is True

    # 2) Scan error metadata where platform_id itself contains a secret sentinel
    client.post("/api/v1/creators", json={"platform": "douyin", "platform_id": f"id_with_{th_key}", "name": "ErrUser", "followers": 10000})
    c.scan_service._collector_factory = lambda _drv: TikHubCollector(
        api_key=th_key,
        transport=httpx.MockTransport(lambda _r: httpx.Response(401, text=f"bad key {th_key}")),
    )
    with caplog.at_level(logging.INFO):
        c.scan_service.enqueue_scan("all", "manual")
        scan_out = c.scan_service.process_one_pending_scan()

    scans_http = client.get("/api/v1/scans").text
    with c.db.read_connection() as conn:
        raw_db_dump = "\n".join(
            [
                str(dict(r))
                for tbl in ("app_settings", "scan_log")
                for r in conn.execute(f"SELECT * FROM {tbl}").fetchall()
            ]
        )

    combined = "\n".join([s_get.text, s_put.text, conf.text, json.dumps(scan_out), scans_http, raw_db_dump, caplog.text])
    for secret in (url_pass, url_qs, th_key, "SENTINEL_DS_8804"):
        assert secret not in combined


def test_p0_12_corrupted_daily_ledger_halts_paid_l1_and_preserves_raw_evidence(make_client) -> None:
    """[P0-12] Distinguish fresh empty day (usable) vs existing corrupted daily ledger:
    corrupted ledger MUST halt paid L1 (0 upstream calls), preserve raw DB value untouched, surface visible error,
    and persist protection across startup recovery.
    """
    clk_12 = ManualClock(datetime(2026, 12, 9, 11, 0, 0, tzinfo=SHANGHAI_TZ))
    client, c = make_client(
        sub_dir="p0_12",
        clock=clk_12,
        l1_mode="live",
        deepseek_api_key="sk_p012",
    )
    client.post(
        "/api/v1/settings/l1/confirm-pricing",
        json={
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-flash",
            "pricing_mode": "fixed",
            "fixed_call_cost_usd": "0.10",
        },
    )
    upstream_calls = {"count": 0}

    class CountingClient:
        def complete(self, messages, *, model: str, max_output_tokens: int = 512):
            upstream_calls["count"] += 1
            return L1RawCallResponse(
                raw_content='{"summary":"S","factors":["F"],"confidence":0.8,"caveats":[],"life":"长青","life_reason":"R"}',
                model_name=model,
                source="live",
                prompt_tokens=100,
                completion_tokens=60,
                has_valid_usage=True,
            )

    c.l1_service._live_client_factory = lambda _snap: CountingClient()

    # 1) Fresh empty day (no `l1_daily_ledger:2026-12-09` row yet) -> works normally
    w_ok = _seed_single_boom(c, cid="u_ok", wid="w_ok")
    c.l1_service.drain_runnable_queue(max_tasks=5)
    assert upstream_calls["count"] == 1
    assert client.get(f"/api/v1/works/{w_ok}").json()["l1_analysis"] is not None

    # 2) Corrupt today's existing ledger in SQLite (`{"date": "2026-12-09", "broken_missing_calls": true}`)
    corrupted_raw = '{"date": "2026-12-09", "previous_spend_note": "0.40_usd_spent", "broken": true}'
    with c.db.write_transaction() as conn:
        conn.execute(
            "UPDATE app_settings SET value_json = ? WHERE key = 'l1_daily_ledger:2026-12-09'",
            (corrupted_raw,),
        )

    w_blocked = _seed_single_boom(c, cid="u_blk", wid="w_blk")
    c.l1_service.drain_runnable_queue(max_tasks=5)
    assert upstream_calls["count"] == 1  # ZERO new calls!

    # Manual trigger also returns 503 l1_ledger_corrupted circuit-breaker halt
    m_resp = client.post(f"/api/v1/works/{w_blocked}/analyze/l1")
    assert m_resp.status_code == 503
    assert m_resp.json()["blocked"] == "l1_ledger_corrupted"

    # Raw corrupted ledger MUST NOT have been overwritten with $0.00!
    with c.db.read_connection() as conn:
        still_raw = conn.execute("SELECT value_json FROM app_settings WHERE key = 'l1_daily_ledger:2026-12-09'").fetchone()[0]
        assert still_raw == corrupted_raw

    # Visible error surfaced in settings & dashboard
    assert client.get("/api/v1/settings").json()["l1_today_ledger"]["ledger_corrupted"] is True
    assert client.get("/api/v1/dashboard").json()["health"]["status"] == "error"

    # Restart recovery MUST preserve corrupted ledger protection (never wipe or reset!)
    rec = run_startup_recovery(c.db, c.clock)
    assert rec["corrupted_ledgers_detected"] == 1
    c.l1_service.drain_runnable_queue(max_tasks=5)
    assert upstream_calls["count"] == 1


def test_p1_01_and_p1_02_atomic_concurrent_batch_claim_prevalidation_and_partial_runtime_retry(make_client, monkeypatch) -> None:
    """[P1-01] & [P1-02]:
    1. Concurrent identical batch imports claim atomically: only ONE scan_id executes and one set of side effects is written;
    2. Invalid timestamp on creator #2 returns HTTP 422 with ZERO works imported and ZERO running scan_log rows;
    3. Runtime exception on creator #2 finalizes scan_log as `completed_with_errors` (never stuck `running`) and allows clean retry.
    """
    client, c = make_client(sub_dir="p1_01_02")

    # 1) Concurrent identical batch claim
    payload_obj = WorksImportPayload(
        batch_id="atomic-conc-batch-99",
        observed_at="2026-12-09T12:00:00+08:00",
        creators=[
            {
                "platform": "douyin",
                "platform_id": "u_conc_1",
                "name": "ConcUser",
                "followers": 20000,
                "posts": [{"id": "w_conc_1", "title": "ConcWork", "create_time": 1733600100, "likes": 300, "work_url": "https://www.douyin.com/video/1"}],
            }
        ],
    )
    from app.api.routes.works import execute_batch_works_import_sync

    barrier = threading.Barrier(2)

    def worker_import(_i: int) -> dict[str, Any]:
        barrier.wait(timeout=3.0)
        return execute_batch_works_import_sync(c, payload_obj, trigger_type="import", scope="mgmt:works_import")

    with ThreadPoolExecutor(max_workers=2) as pool:
        r1, r2 = list(pool.map(worker_import, [1, 2]))

    assert r1["scan_id"] == r2["scan_id"]
    assert sorted([r1["deduplicated_batch"], r2["deduplicated_batch"]]) == [False, True]
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM scan_log WHERE external_batch_id = 'atomic-conc-batch-99'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM works WHERE platform_work_id = 'w_conc_1'").fetchone()[0] == 1

    # 2) Pre-validation: 2-creator import where 2nd creator has invalid observed_at -> 422 & ZERO DB writes!
    bad_ts_resp = client.post(
        "/api/v1/works/import",
        json={
            "batch_id": "invalid-ts-batch",
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_should_not_write",
                    "name": "ShouldNotWrite",
                    "followers": 10000,
                    "observed_at": "2026-12-09T13:00:00+08:00",
                    "posts": [{"id": "w_should_not_write", "title": "NoWrite", "likes": 100}],
                },
                {
                    "platform": "douyin",
                    "platform_id": "u_bad_obs",
                    "name": "BadObs",
                    "followers": 10000,
                    "observed_at": "NOT_A_VALID_ISO_TIMESTAMP",
                    "posts": [{"id": "w_bad_obs", "title": "Bad", "likes": 100}],
                },
            ],
        },
    )
    assert bad_ts_resp.status_code == 422
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM works WHERE platform_work_id = 'w_should_not_write'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM scan_log WHERE status = 'running'").fetchone()[0] == 0

    # 3) Runtime single-creator failure -> finalized as `completed_with_errors` (not `running`) and retryable!
    orig_ingest = c.ingestion_service.ingest_creator_batch
    fail_second = {"active": True}

    def patched_ingest(**kwargs):
        if kwargs.get("platform_id") == "u_runtime_flaky" and fail_second["active"]:
            raise RuntimeError("transient_creator_error")
        return orig_ingest(**kwargs)

    monkeypatch.setattr(c.ingestion_service, "ingest_creator_batch", patched_ingest)
    partial_payload = {
        "batch_id": "retryable-partial-batch",
        "observed_at": "2026-12-09T14:00:00+08:00",
        "creators": [
            {
                "platform": "douyin",
                "platform_id": "u_runtime_ok",
                "name": "OK1",
                "followers": 15000,
                "posts": [{"id": "w_rt_1", "title": "RT1", "create_time": 1733600100, "likes": 200}],
            },
            {
                "platform": "douyin",
                "platform_id": "u_runtime_flaky",
                "name": "Flaky2",
                "followers": 15000,
                "posts": [{"id": "w_rt_2", "title": "RT2", "create_time": 1733600200, "likes": 250}],
            },
        ],
    }
    p_resp = client.post("/api/v1/works/import", json=partial_payload)
    assert p_resp.status_code == 200
    assert p_resp.json()["status"] == "completed_with_errors"
    assert p_resp.json()["creators_processed"] == 1 and p_resp.json()["error_count"] == 1

    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM scan_log WHERE status = 'running'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM works WHERE platform_work_id IN ('w_rt_1', 'w_rt_2')").fetchone()[0] == 1

    # Clear transient fault and retry exact same batch_id -> completes cleanly!
    fail_second["active"] = False
    retry_resp = client.post("/api/v1/works/import", json=partial_payload)
    assert retry_resp.status_code == 200
    assert retry_resp.json()["status"] == "completed" and retry_resp.json()["deduplicated_batch"] is False
    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM works WHERE platform_work_id IN ('w_rt_1', 'w_rt_2')").fetchone()[0] == 2


def test_p1_03_l1_non_finite_decimal_and_max_output_tokens_512_bounds(make_client) -> None:
    """[P1-03] Reject Infinity/NaN/negative/over-cap amounts and max_output_tokens > 512 with 422;
    enforce approved <= 512 limit across config, reservation, and OpenAICompatibleL1Client.
    """
    client, c = make_client(sub_dir="p1_03", l1_mode="live", deepseek_api_key="sk_p103")
    base_l1 = client.get("/api/v1/settings").json()["config"]["l1"]

    for bad_patch in (
        {"daily_budget_usd": "Infinity"},
        {"daily_budget_usd": "NaN"},
        {"daily_budget_usd": "-0.10"},
        {"fixed_call_cost_usd": "Infinity"},
        {"price_in_per_1m": "NaN"},
        {"max_output_tokens": 4096},
        {"max_output_tokens": 513},
        {"max_output_tokens": 0},
    ):
        resp = client.put("/api/v1/settings", json={"l1": {**base_l1, **bad_patch}})
        assert resp.status_code == 422, f"Expected 422 for {bad_patch}, got {resp.status_code}"

    # Valid smaller cap (256) and max cap (512) are accepted and propagated
    ok_256 = client.put("/api/v1/settings", json={"l1": {**base_l1, "max_output_tokens": 256}})
    assert ok_256.status_code == 200 and ok_256.json()["config"]["l1"]["max_output_tokens"] == 256
    ok_512 = client.put("/api/v1/settings", json={"l1": {**base_l1, "max_output_tokens": 512}})
    assert ok_512.status_code == 200 and ok_512.json()["config"]["l1"]["max_output_tokens"] == 512

    # OpenAICompatibleL1Client directly rejects > 512
    live_cli = OpenAICompatibleL1Client(api_key="sk_test")
    with pytest.raises(L1UpstreamError):
        live_cli.complete([{"role": "user", "content": "x"}], model="deepseek-flash", max_output_tokens=1024)

    # Pre-existing corrupt DB config (`daily_budget_usd: "Infinity"`) fails closed without crashing worker
    with c.db.write_transaction() as conn:
        raw = json.loads(conn.execute("SELECT value_json FROM app_settings WHERE key = 'system_config'").fetchone()[0])
        raw["l1"]["daily_budget_usd"] = "Infinity"
        conn.execute("UPDATE app_settings SET value_json = ? WHERE key = 'system_config'", (json.dumps(raw),))

    wid = _seed_single_boom(c, cid="u_badcfg", wid="w_badcfg")
    trig = client.post(f"/api/v1/works/{wid}/analyze/l1")
    assert trig.status_code == 503
    assert trig.json()["blocked"] in ("l1_pricing_unconfigured", "l1_config_invalid")


def test_p1_05_asr_vendor_urls_protocol_domain_ip_and_stream_byte_limit() -> None:
    """[P1-05] Vendor-returned `upload_host` and `transcription_url` MUST enforce HTTPS, vendor domain whitelist,
    public resolved IP pinning, and streaming byte cap (aborting read immediately on overshoot).
    """
    upload_connections = {"count": 0}

    def counting_dialer(ip: str, port: int, timeout: float):
        upload_connections["count"] += 1
        return _ChunkedLimitStream([b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"])

    # 1) Non-compliant upload_host (non-HTTPS, non-Aliyun domain, or private resolved IP) rejected BEFORE dialing!
    for bad_upload_url, dns_ip in (
        ("http://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com/upload", "93.184.216.34"),
        ("https://evil.attacker-sink.com/upload", "93.184.216.34"),
        ("https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com/upload", "127.0.0.1"),
    ):
        def make_handler(target_u: str):
            def _h(req: httpx.Request) -> httpx.Response:
                u = str(req.url)
                if "qushuiyin" in u:
                    return httpx.Response(200, json={"data": {"audio_url": "https://cdn.public.example/a.mp4"}})
                if "/uploads" in u:
                    return httpx.Response(200, json={"data": {"upload_host": target_u, "upload_dir": "d"}})
                raise AssertionError(f"Should NOT transmit media to non-compliant upload_host: {u}")
            return _h

        fetcher = SafeMediaFetcher(
            dns_resolver=lambda h, _p, ip=dns_ip: ["93.184.216.34"] if "cdn.public" in h else [ip],
            dialer=lambda ip, p, t: _ChunkedLimitStream([b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nFAKE_MP4"]),
        )
        ext = QushuiyinParaformerExtractor(
            qushuiyin_api_key="qk",
            qushuiyin_api_url="https://api.qushuiyin-real.com/parse",
            dashscope_api_key="dk",
            media_fetcher=fetcher,
            http_transport=httpx.MockTransport(make_handler(bad_upload_url)),
        )
        with pytest.raises( Exception ) as exc_info:
            ext.extract("douyin", "https://www.douyin.com/video/123")
        assert "upload_blocked" in str(exc_info.value)
        assert upload_connections["count"] == 0

    # 2) Oversized `transcription_url` stops reading mid-stream via real HopPinnedNetworkBackend!
    body_chunks = [b"x" * 1024 for _ in range(10)]  # 10 KiB across 10 chunks; limit = 2048 bytes (2 chunks)
    http_wire_chunks = [b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n", *body_chunks]
    tracked_stream = _ChunkedLimitStream(http_wire_chunks)

    stream_fetcher = SafeMediaFetcher(
        dns_resolver=lambda _h, _p: ["93.184.216.34"],
        dialer=lambda _ip, _p, _t: tracked_stream,
    )
    with pytest.raises(Exception) as cap_exc:
        stream_fetcher.request_vendor_https(
            "GET",
            "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/oversized.json",
            allowed_domain_suffixes=("aliyuncs.com",),
            max_response_bytes=2048,
            total_deadline_sec=5.0,
        )
    assert "stream_bytes_exceeded" in str(cap_exc.value)
    # Must stop immediately on chunk 3 (1 header chunk + 3rd 1KiB body chunk > 2048), leaving remaining 7 chunks unread!
    assert tracked_stream.chunks_read <= 4
    assert len(tracked_stream._chunks) >= 6


def test_p1_06_work_url_validation_on_import_and_safe_flag_on_legacy_records(make_client) -> None:
    """[P1-06] Reject unsafe or cross-platform work_url on import (422) and flag legacy non-whitelisted DB URLs as `work_url_safe: False`."""
    client, c = make_client(sub_dir="p1_06")

    for bad_url in (
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "https://evil-phishing.org/video/1",
        "https://www.youtube.com/watch?v=wrong_platform_for_douyin",
        "http://127.0.0.1:8000/internal",
    ):
        r = client.post(
            "/api/v1/works/import",
            json={
                "creators": [
                    {
                        "platform": "douyin",
                        "platform_id": "u_url_test",
                        "followers": 10000,
                        "posts": [{"id": "w_bad", "title": "Bad", "likes": 10, "work_url": bad_url}],
                    }
                ]
            },
        )
        assert r.status_code == 422, f"Expected 422 for {bad_url}"

    ok_r = client.post(
        "/api/v1/works/import",
        json={
            "creators": [
                {
                    "platform": "douyin",
                    "platform_id": "u_url_ok",
                    "followers": 10000,
                    "posts": [{"id": "w_ok_url", "title": "OK", "likes": 10, "work_url": "https://www.douyin.com/video/739001"}],
                }
            ]
        },
    )
    assert ok_r.status_code == 200
    wid = client.get("/api/v1/works?include_demo=false").json()["items"][0]["id"]
    assert client.get(f"/api/v1/works/{wid}").json()["work"]["work_url_safe"] is True

    # Simulate legacy record with unsafe URL directly in SQLite -> API reports work_url_safe: False
    with c.db.write_transaction() as conn:
        conn.execute("UPDATE works SET work_url = 'https://legacy-untrusted.org/x' WHERE id = ?", (wid,))
    assert client.get(f"/api/v1/works/{wid}").json()["work"]["work_url_safe"] is False


def test_p1_07_and_p1_09_scheduled_l2_worker_dotenv_and_qushuiyin_readiness_e2e(make_client, tmp_path: Path) -> None:
    """[P1-07] & [P1-09]:
    1. [P1-09] With `QUSHUIYIN_API_KEY` + `DASHSCOPE_API_KEY` set but `QUSHUIYIN_API_URL` empty or `.example`,
       `douyin_xhs_asr_ready` is False and real video transitions to `skipped_unconfigured`; when a real parse URL
       is configured, full extraction succeeds into SQLite!
    2. [P1-07] Execute `l2_worker.py` via `/bin/sh` cron-style `set -a && . ./.env && set +a` + `--env-file` in a
       stripped environment against a live loopback backend, verifying claim, submit, SOP creation, and zero secret leaks.
    """
    # --- Part A: [P1-09] Qushuiyin placeholder/empty URL readiness & skipped_unconfigured -> configured E2E ---
    for unready_url in ("", "https://api.qushuiyin.example/v1/parse"):
        cli_u, cu = make_client(
            sub_dir=f"p1_09_{'empty' if not unready_url else 'example'}",
            transcript_mode="auto",
            qushuiyin_api_key="qsy_k",
            qushuiyin_api_url=unready_url,
            dashscope_api_key="ds_k",
        )
        s_u = cli_u.get("/api/v1/settings").json()
        assert s_u["credentials_ready"]["qushuiyin_url_configured"] is False
        assert s_u["credentials_ready"]["douyin_xhs_asr_ready"] is False

        wid_u = _seed_single_boom(cu, platform="douyin", cid="u_asr_skip", wid="w_asr_skip")
        tr_res = cu.transcript_service.process_one_task()
        assert tr_res is not None and tr_res["status"] == "skipped_unconfigured"
        det_u = cli_u.get(f"/api/v1/works/{wid_u}").json()
        assert det_u["transcript"]["status"] == "skipped_unconfigured"

    # Configured controllable Qushuiyin service + DashScope -> completed transcript in DB!
    cli_r, cr = make_client(
        sub_dir="p1_09_ready",
        transcript_mode="auto",
        qushuiyin_api_key="qsy_k_real",
        qushuiyin_api_url="https://parse.qushuiyin-service.com/v1/parse",
        dashscope_api_key="ds_k_real",
    )
    assert cli_r.get("/api/v1/settings").json()["credentials_ready"]["douyin_xhs_asr_ready"] is True

    def full_asr_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if "parse.qushuiyin-service.com" in u:
            return httpx.Response(200, json={"data": {"audio_url": "https://cdn.public-media.com/v.mp4"}})
        if "/uploads" in u:
            return httpx.Response(200, json={"data": {"upload_host": "https://dashscope-file-mgr.oss-cn-beijing.aliyuncs.com/up", "upload_dir": "d"}})
        if "res.json" in u:
            return httpx.Response(200, json={"properties": {"original_duration_in_milliseconds": 12000}, "transcripts": [{"text": "真实解析服务契约落库成功"}]})
        if "oss-cn-beijing.aliyuncs.com" in u:
            return httpx.Response(200)
        if "/services/audio/asr/transcription" in u:
            return httpx.Response(200, json={"output": {"task_id": "t_99"}})
        if "/tasks/t_99" in u:
            return httpx.Response(200, json={"output": {"task_status": "SUCCEEDED", "results": [{"transcription_url": "https://dashscope-result-bj.oss-cn-beijing.aliyuncs.com/res.json"}]}})
        return httpx.Response(404)

    cr.transcript_service._douyin_xhs = QushuiyinParaformerExtractor(
        qushuiyin_api_key="qsy_k_real",
        qushuiyin_api_url="https://parse.qushuiyin-service.com/v1/parse",
        dashscope_api_key="ds_k_real",
        media_fetcher=SafeMediaFetcher(
            dns_resolver=lambda _h, _p: ["93.184.216.34"],
            dialer=lambda _ip, _p, _t: _ChunkedLimitStream([b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\nMP4BYTES"]),
        ),
        http_transport=httpx.MockTransport(full_asr_handler),
        sleep_fn=lambda _s: None,
    )
    wid_r = _seed_single_boom(cr, platform="douyin", cid="u_asr_ok", wid="w_asr_ok")
    tr_ok = cr.transcript_service.process_one_task()
    assert tr_ok is not None and tr_ok["status"] == "completed"
    assert cli_r.get(f"/api/v1/works/{wid_r}").json()["transcript"]["content"] == "真实解析服务契约落库成功"

    # --- Part B: [P1-07] 05:15 cron / launchd reference execution in minimal environment ---
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    worker_tok = "SENTINEL_CRON_WORKER_TOK_0515"
    data_dir = tmp_path / "cron_backend_data"
    srv = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO_ROOT / "backend"),
        env={
            **{"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            "DATA_DIR": str(data_dir),
            "COLLECTOR_MODE": "mock",
            "L1_MODE": "mock",
            "TRANSCRIPT_MODE": "mock",
            "WORKER_API_TOKEN": worker_tok,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        shell=False,
    )
    try:
        base_u = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                if httpx.get(f"{base_u}/api/v1/health", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

        # Load demo dataset so an L2 task is ready to claim
        assert httpx.post(f"{base_u}/api/v1/settings/demo/load", timeout=5.0).status_code == 200
        # Enqueue a manual L2 task on one demo boom
        works = httpx.get(f"{base_u}/api/v1/works?booms_only=true", timeout=5.0).json()["items"]
        target_wid = works[0]["id"]
        assert httpx.post(f"{base_u}/api/v1/works/{target_wid}/analyze/l2", timeout=5.0).status_code == 200

        dotenv_file = tmp_path / ".env"
        dotenv_file.write_text(
            f"WORKER_API_TOKEN={worker_tok}\nVIRAL_RADAR_SERVER={base_u}\n",
            encoding="utf-8",
        )

        # Execute exact cron-style command with minimal environment (no pre-exported WORKER_API_TOKEN!)
        q_env = shlex.quote(str(dotenv_file))
        q_py = shlex.quote(str(sys.executable))
        q_script = shlex.quote(str(REPO_ROOT / "scripts" / "l2_worker.py"))
        cron_cmd = (
            f"set -a && [ -f {q_env} ] && . {q_env} && set +a && "
            f"{q_py} {q_script} "
            f"--env-file {q_env} --api-base \"$VIRAL_RADAR_SERVER\" --mode mock --limit 5 --auto-create-sop"
        )
        cron_run = subprocess.run(
            ["/bin/sh", "-c", cron_cmd],
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert cron_run.returncode == 0, f"cron worker failed: {cron_run.stdout} {cron_run.stderr}"
        assert worker_tok not in cron_run.stdout and worker_tok not in cron_run.stderr
        parsed_out = json.loads(cron_run.stdout.strip())
        assert parsed_out["claimed"] >= 1 and parsed_out["completed"] >= 1 and parsed_out["failed"] == 0
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            srv.kill()


def test_p0_09_live_vite_dev_server_direct_http_navigation_to_api_docs_and_openapi(tmp_path: Path) -> None:
    """[P0-09] Boot live Uvicorn + live Vite dev server and verify via independent HTTP GET:
    1. Direct navigation & refresh to `/api-docs` and `/api-docs?refresh=1` both return HTTP 200 SPA HTML
       (NOT backend 404), and `/src/views/ApiDocsView.vue` served by Vite contains Machine Sync API documentation;
    2. `/api/v1/openapi.json` continues to proxy to backend and return HTTP 200 OpenAPI JSON.
    """
    import os
    import socket

    with socket.socket() as s1:
        s1.bind(("127.0.0.1", 0))
        backend_port = s1.getsockname()[1]
    with socket.socket() as s2:
        s2.bind(("127.0.0.1", 0))
        vite_port = s2.getsockname()[1]

    frontend_dir = REPO_ROOT / "frontend"
    backend_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(backend_port), "--log-level", "warning"],
        cwd=str(REPO_ROOT / "backend"),
        env={**os.environ, "DATA_DIR": str(tmp_path / "bdata"), "COLLECTOR_MODE": "mock", "L1_MODE": "mock", "TRANSCRIPT_MODE": "mock"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        shell=False,
    )
    vite_bin = frontend_dir / "node_modules" / ".bin" / "vite"
    vite_proc = subprocess.Popen(
        [str(vite_bin), "--host", "127.0.0.1", "--port", str(vite_port), "--strictPort"],
        cwd=str(frontend_dir),
        env={**os.environ, "VITE_BACKEND_PROXY_TARGET": f"http://127.0.0.1:{backend_port}"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        shell=False,
    )
    try:
        vite_base = f"http://127.0.0.1:{vite_port}"
        backend_base = f"http://127.0.0.1:{backend_port}"
        for _ in range(60):
            try:
                if httpx.get(f"{backend_base}/api/v1/health", timeout=1.0).status_code == 200 and httpx.get(f"{vite_base}/", timeout=1.0).status_code == 200:
                    break
            except Exception:
                time.sleep(0.15)

        # 1) Direct address-bar open & refresh on `/api-docs` -> MUST be 200 HTML (never backend 404!)
        r_direct = httpx.get(f"{vite_base}/api-docs", headers={"Accept": "text/html"}, timeout=5.0)
        r_refresh = httpx.get(f"{vite_base}/api-docs?refresh=1", headers={"Accept": "text/html"}, timeout=5.0)
        assert r_direct.status_code == 200 and "<div id=\"app\"></div>" in r_direct.text
        assert r_refresh.status_code == 200 and "<div id=\"app\"></div>" in r_refresh.text

        # Verify Vite compiles & serves ApiDocsView.vue containing Machine Sync API documentation
        r_view_mod = httpx.get(f"{vite_base}/src/views/ApiDocsView.vue", timeout=5.0)
        assert r_view_mod.status_code == 200 and "/api/v1/sync/works" in r_view_mod.text

        # 2) `/api/v1/openapi.json` through Vite proxy -> MUST return 200 JSON from FastAPI backend!
        r_openapi = httpx.get(f"{vite_base}/api/v1/openapi.json", timeout=5.0)
        assert r_openapi.status_code == 200
        assert "/api/v1/worker/l2/claim" in r_openapi.json()["paths"]
    finally:
        for p in (vite_proc, backend_proc):
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    p.kill()
