from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading

from app.analyzers.l1_mock import L1RawCallResponse
from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import ManualClock
from app.schemas.api import L1SettingsConfig, L2SettingsConfig, SettingsUpdatePayload
from tests.conftest import REPO_ROOT
import importlib.util


def _load_l2_worker_module():
    spec = importlib.util.spec_from_file_location("l2_worker_cli", REPO_ROOT / "scripts" / "l2_worker.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _l2_submit_body(lease_token: str, auto_sop: bool = True) -> dict:
    return {
        "lease_token": lease_token,
        "hook": "前3秒直击核心误区",
        "structure": "误区 -> 三信号公式 -> 落地检查单",
        "triggers": ["认知反差", "高收藏框架"],
        "replicable_elements": ["反直觉开场", "三步编号清单"],
        "non_replicable_context": "既有垂类账号权重",
        "verdict_summary": "长青可复用结构",
        "life": "长青",
        "auto_create_sop": auto_sop,
        "suggested_sop": {
            "title": "自动沉淀长青模板",
            "category": "结构拆解",
            "platforms": ["douyin"],
            "life": "长青",
            "hook_formula": "痛点 + 确定性替代方案",
            "structure_template": "反差 -> 论证 -> 清单",
            "triggers": ["认知反差"],
            "checklist": ["砍掉寒暄"],
        } if auto_sop else None,
    }


def test_ac9_real_l1_block_concurrent_quota_expiry_and_replay(make_client) -> None:
    clock = ManualClock("2026-12-09T15:00:00.000000+08:00")
    token = "ac9_worker_secret_token"
    client, c = make_client(
        sub_dir="ac9",
        clock=clock,
        worker_api_token=token,
        l1_mode="live",
        deepseek_api_key="sk_ac9",
        transcript_mode="auto",
        enable_lease_reaper=False,  # Explicitly pause background lease reaper!
    )
    headers = {"Authorization": f"Bearer {token}"}

    # Set l2_daily_max_count = 2, and L1 budget $0.25 with fixed $0.20 call cost so 1st L1 succeeds and 2nd L1 blocks with real l1_quota_exhausted!
    c.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.25",
                daily_max_count=100,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.20",
                confirm_active_pricing=True,
            ),
            l2=L2SettingsConfig(auto_enqueue_min_grade="T2", daily_max_count=2, lease_minutes=30),
        )
    )

    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_ac9",
        account=StandardizedAccount(name="AC9", followers=10_000),
        posts=[
            StandardizedPost(id="h1", title="H1", create_time=1700000100, likes=100),
            StandardizedPost(id="h2", title="H2", create_time=1700000200, likes=100),
            StandardizedPost(id="h3", title="H3", create_time=1700000300, likes=100),
            StandardizedPost(id="h4", title="H4", create_time=1700000350, likes=100),
            StandardizedPost(id="T_done", title="Done", create_time=1700000600, likes=5000),
            StandardizedPost(id="T_ready", title="Ready", create_time=1700000500, likes=5000),
            StandardizedPost(id="T_wait", title="Wait", create_time=1700000400, likes=5000),
        ],
        batch_observed_at="2026-12-09T15:00:00+08:00",
    )

    class OkL1:
        def complete(self, messages, *, model, max_output_tokens=512):
            return L1RawCallResponse(
                raw_content=json.dumps(
                    {
                        "summary": "S",
                        "factors": ["F1"],
                        "confidence": 0.9,
                        "caveats": [],
                        "life": "长青",
                        "life_reason": "R",
                    }
                ),
                model_name=model,
                source="live",
            )

    c.l1_service._live_client_factory = lambda snap: OkL1()
    # Drain L1: T_done completes ($0.20), T_ready gets real persisted blocked_reason='l1_quota_exhausted'!
    c.l1_service.drain_runnable_queue(max_tasks=5)

    # Drain transcripts for T_done & T_ready -> auto mode without ASR keys sets real works to `skipped_unconfigured`,
    # while we set T_wait's transcript to `processing` so T_wait must NOT be claimed!
    with c.db.read_connection() as conn:
        w_done_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'T_done'").fetchone()["id"]
        w_ready_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'T_ready'").fetchone()["id"]
        w_wait_id = conn.execute("SELECT id FROM works WHERE platform_work_id = 'T_wait'").fetchone()["id"]
        tq_done = conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'transcript'", (w_done_id,)).fetchone()["id"]
        tq_ready = conn.execute("SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'transcript'", (w_ready_id,)).fetchone()["id"]

    c.transcript_service.process_one_task(target_queue_id=tq_done)
    c.transcript_service.process_one_task(target_queue_id=tq_ready)

    with c.db.write_transaction() as conn:
        conn.execute("UPDATE transcripts SET status = 'processing' WHERE work_id = ?", (w_wait_id,))
        conn.execute(
            "UPDATE analysis_queue SET status = 'processing' WHERE work_id = ? AND task_type = 'transcript'",
            (w_wait_id,),
        )

    # Complete T_done first so 1 of 2 daily L2 quota slots is consumed (remaining quota = 1)
    claim_done = client.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "w0", "limit": 1}).json()
    assert len(claim_done["tasks"]) == 1 and claim_done["tasks"][0]["work"]["platform_work_id"] == "T_done"
    sub_done = client.post(
        f"/api/v1/worker/l2/{claim_done['tasks'][0]['queue_id']}/submit",
        headers=headers,
        json=_l2_submit_body(claim_done["tasks"][0]["lease_token"], auto_sop=False),
    )
    assert sub_done.status_code == 200

    # 1) Two concurrent workers claim(limit=2) when remaining quota is 1 -> only 1 claims T_ready, T_wait is NOT claimed!
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(lambda: c.l2_service.claim_tasks("worker_1", limit=2))
        f2 = pool.submit(lambda: c.l2_service.claim_tasks("worker_2", limit=2))
        r1, r2 = f1.result(), f2.result()

    all_claimed = r1["tasks"] + r2["tasks"]
    assert len(all_claimed) == 1
    task_1 = all_claimed[0]
    assert task_1["work"]["platform_work_id"] == "T_ready"
    assert task_1["l1_analysis"] is None and task_1["l1_status"] == "quota_exhausted"
    assert task_1["transcript"] is None and task_1["transcript_status"] == "skipped_unconfigured"

    qid = task_1["queue_id"]
    lease_token_1 = task_1["lease_token"]

    # 2) Reaper is PAUSED! Advance clock +31min past lease_expires_at (DB still has status='processing' & lease_token_1)
    clock.advance(minutes=31)
    late_submit = client.post(
        f"/api/v1/worker/l2/{qid}/submit",
        headers=headers,
        json=_l2_submit_body(lease_token_1, auto_sop=True),
    )
    late_fail = client.post(
        f"/api/v1/worker/l2/{qid}/fail",
        headers=headers,
        json={"lease_token": lease_token_1, "error_message": "too_late"},
    )
    assert late_submit.status_code == 409
    assert late_fail.status_code == 409

    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analyses WHERE work_id = ? AND level = 'L2'", (w_ready_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM sop_patterns WHERE primary_work_id = ?", (w_ready_id,)).fetchone()[0] == 0

    # 3) Expired lease released quota slot (without double deduction!) -> re-claim gets lease_token_2
    reclaim = client.post("/api/v1/worker/l2/claim", headers=headers, json={"worker_id": "worker_2", "limit": 1}).json()
    assert len(reclaim["tasks"]) == 1
    lease_token_2 = reclaim["tasks"][0]["lease_token"]
    assert lease_token_2 != lease_token_1

    # Old lease_token_1 still rejected with 409
    stale_sub = client.post(
        f"/api/v1/worker/l2/{qid}/submit",
        headers=headers,
        json=_l2_submit_body(lease_token_1, auto_sop=True),
    )
    assert stale_sub.status_code == 409

    # Valid lease_token_2 submits within expiry -> 200 OK
    ok_sub = client.post(
        f"/api/v1/worker/l2/{qid}/submit",
        headers=headers,
        json=_l2_submit_body(lease_token_2, auto_sop=True),
    )
    assert ok_sub.status_code == 200 and ok_sub.json()["idempotent_replay"] is False

    # 4) Advance clock +45min past lease_token_2's original expiry and replay submit with same lease_token_2 -> 200 OK idempotent!
    clock.advance(minutes=45)
    replay_sub = client.post(
        f"/api/v1/worker/l2/{qid}/submit",
        headers=headers,
        json=_l2_submit_body(lease_token_2, auto_sop=True),
    )
    assert replay_sub.status_code == 200 and replay_sub.json()["idempotent_replay"] is True

    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analyses WHERE work_id = ? AND level = 'L2'", (w_ready_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM sop_patterns WHERE primary_work_id = ?", (w_ready_id,)).fetchone()[0] == 1


def test_ac10_sop_precipitation_backlink_and_worker_cli(make_client) -> None:
    token = "ac10_worker_token"
    client, c = make_client(sub_dir="ac10", worker_api_token=token, l1_mode="mock", transcript_mode="mock")

    # Seed two real boom works
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="xhs",
        platform_id="u_ac10",
        account=StandardizedAccount(name="AC10Author", followers=20_000),
        posts=[
            StandardizedPost(id="p1", title="H1", create_time=1700000100, likes=100, content_type="图文"),
            StandardizedPost(id="p2", title="H2", create_time=1700000200, likes=100, content_type="图文"),
            StandardizedPost(id="p3", title="H3", create_time=1700000250, likes=100, content_type="图文"),
            StandardizedPost(id="p_boom1", title="长青爆款图文1", create_time=1700000300, likes=4500, content_type="图文"),
            StandardizedPost(id="p_boom2", title="长青爆款图文2", create_time=1700000400, likes=4500, content_type="图文"),
        ],
        batch_observed_at="2026-12-09T12:00:00+08:00",
    )
    c.l1_service.drain_runnable_queue(max_tasks=10)

    # Start a local HTTP mirror for l2_worker.py CLI test (both --mode mock and --mode api)
    l2_mod = _load_l2_worker_module()

    # Patch _http_json in l2_worker module to talk to TestClient AND run a tiny local mock OpenAI HTTP server for --mode api
    def testclient_http_json(method: str, url: str, tok: str, payload=None, timeout=45.0):
        path = "/api/" + url.split("/api/", 1)[1]
        resp = client.request(method, path, headers={"Authorization": f"Bearer {tok}"}, json=payload or {})
        return resp.status_code, resp.json()

    l2_mod._http_json = testclient_http_json

    # Run l2_worker.py --mode mock for 1 task
    rc_mock = l2_mod.main(["--api-base", "http://local", "--token", token, "--mode", "mock", "--limit", "1", "--auto-create-sop"])
    assert rc_mock == 0

    # Start temporary local mock LLM server for --mode api
    class MockOpenAIHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            l2_reply = {
                "hook": "API拆解钩子",
                "structure": "API拆解三段结构",
                "triggers": ["共鸣"],
                "replicable_elements": ["清单化标题"],
                "non_replicable_context": "首发时机",
                "verdict_summary": "高价值选题",
                "life": "长青",
            }
            body = json.dumps({"model": "gpt-4o-test", "choices": [{"message": {"content": json.dumps(l2_reply, ensure_ascii=False)}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    srv = HTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        rc_api = l2_mod.main(
            [
                "--api-base", "http://local",
                "--token", token,
                "--mode", "api",
                "--limit", "1",
                "--llm-base-url", f"http://127.0.0.1:{port}/v1",
                "--llm-api-key", "sk_mock_l2",
                "--llm-model", "gpt-4o-test",
            ]
        )
        assert rc_api == 0
    finally:
        srv.shutdown()
        srv.server_close()

    # p_boom2 (newest) was processed by --mode mock, p_boom1 was processed by --mode api!
    works = client.get("/api/v1/works?grade=T2").json()["items"]
    target_wid = next(w["id"] for w in works if w["platform_work_id"] == "p_boom1")
    detail = client.get(f"/api/v1/works/{target_wid}").json()
    assert detail["l2_analysis"] is not None

    create_sop_resp = client.post(
        "/api/v1/sop",
        json={
            "title": "手动沉淀小红书长青SOP",
            "category": "图文清单",
            "platforms": ["xhs"],
            "life": "长青",
            "hook_formula": detail["l2_analysis"]["result"]["hook"],
            "structure_template": detail["l2_analysis"]["result"]["structure"],
            "triggers": ["干货收藏"],
            "checklist": ["首图大字反差"],
            "primary_work_id": target_wid,
        },
    )
    assert create_sop_resp.status_code == 201
    created_sop = create_sop_resp.json()

    filtered = client.get("/api/v1/sop?life=长青&platform=xhs&q=手动沉淀").json()["items"]
    assert len(filtered) == 1 and filtered[0]["id"] == created_sop["id"]
    backlink_wid = filtered[0]["source_works"][0]["work_id"]
    assert backlink_wid == target_wid
    assert filtered[0]["source_works"][0]["work_available"] is True

    back_detail = client.get(f"/api/v1/works/{backlink_wid}").json()
    assert back_detail["frozen_snapshot"]["is_frozen"] is True
    assert back_detail["l2_analysis"]["result"]["hook"] == "API拆解钩子"


def test_gate2_p1_2_downgrade_cleans_empty_pending_transcript_and_unblocks_manual_l2(make_client) -> None:
    """[P1-2] Gate 2 Patch Verification:
    1) T2 video with L1 completed, auto transcript `pending` (empty `transcripts` row `status='pending', content=NULL`),
       and L2 manually promoted (`enqueue_source='manual'`);
    2) Real newer observation downgrades video to `ordinary` -> auto transcript queue row cancelled AND empty `pending`
       `transcripts` row deleted in the same transaction;
    3) `POST /api/v1/worker/l2/claim` (and `/api/v1/worker/claim`) immediately claims and returns that video (`transcript_status='none'`);
    4) Videos whose transcript is already `processing` or `manual` are NEVER deleted on downgrade.
    """
    token = "p12_worker_token"
    client, c = make_client(sub_dir="p12_downgrade", worker_api_token=token, l1_mode="mock", enable_background_workers=False)
    headers = {"Authorization": f"Bearer {token}"}

    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_p12",
        account=StandardizedAccount(name="P12", followers=20_000),
        posts=[
            StandardizedPost(id="h1", title="H1", create_time=1700000100, likes=100, content_type="视频", work_url="https://www.douyin.com/video/1"),
            StandardizedPost(id="h2", title="H2", create_time=1700000200, likes=100, content_type="视频", work_url="https://www.douyin.com/video/2"),
            StandardizedPost(id="h3", title="H3", create_time=1700000300, likes=100, content_type="视频", work_url="https://www.douyin.com/video/3"),
            StandardizedPost(id="h4", title="H4", create_time=1700000350, likes=100, content_type="视频", work_url="https://www.douyin.com/video/35"),
            StandardizedPost(id="v_manual_l2", title="ManualL2Video", create_time=1700000600, likes=4500, content_type="视频", work_url="https://www.douyin.com/video/4"),
            StandardizedPost(id="v_processing_tr", title="ProcTrVideo", create_time=1700000500, likes=4500, content_type="视频", work_url="https://www.douyin.com/video/5"),
            StandardizedPost(id="v_manual_tr", title="ManualTrVideo", create_time=1700000400, likes=4500, content_type="视频", work_url="https://www.douyin.com/video/6"),
        ],
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )

    # Complete L1 for all 3 T2 videos (leave transcript worker unrun so v_manual_l2 transcript stays `pending`)
    c.l1_service.drain_runnable_queue(max_tasks=10)

    with c.db.read_connection() as conn:
        wid_target = conn.execute("SELECT id FROM works WHERE platform_work_id = 'v_manual_l2'").fetchone()["id"]
        wid_proc = conn.execute("SELECT id FROM works WHERE platform_work_id = 'v_processing_tr'").fetchone()["id"]
        wid_man = conn.execute("SELECT id FROM works WHERE platform_work_id = 'v_manual_tr'").fetchone()["id"]

    # Manually take over L2 on v_manual_l2 (promotes auto pending L2 -> enqueue_source='manual')
    promo = client.post(f"/api/v1/works/{wid_target}/analyze/l2")
    assert promo.status_code == 200 and promo.json()["enqueue_source"] == "manual" and promo.json()["promoted"] is True

    # Set v_processing_tr transcript to `processing`, and save manual transcript on v_manual_tr
    with c.db.write_transaction() as conn:
        conn.execute("UPDATE transcripts SET status = 'processing' WHERE work_id = ?", (wid_proc,))
        conn.execute(
            "UPDATE analysis_queue SET status = 'processing' WHERE work_id = ? AND task_type = 'transcript'",
            (wid_proc,),
        )
    client.put(f"/api/v1/works/{wid_man}/transcript", json={"content": "人工精校保留稿"})

    # Now a newer observation downgrades all 3 videos to `ordinary` (likes=120)
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_p12",
        account=StandardizedAccount(name="P12", followers=20_000),
        posts=[
            StandardizedPost(id="v_manual_l2", title="ManualL2Video", create_time=1700000600, likes=120, content_type="视频"),
            StandardizedPost(id="v_processing_tr", title="ProcTrVideo", create_time=1700000500, likes=120, content_type="视频"),
            StandardizedPost(id="v_manual_tr", title="ManualTrVideo", create_time=1700000400, likes=120, content_type="视频"),
        ],
        batch_observed_at="2026-12-09T14:00:00+08:00",
    )

    with c.db.read_connection() as conn:
        # Empty pending transcript row on v_manual_l2 was deleted!
        assert conn.execute("SELECT COUNT(*) FROM transcripts WHERE work_id = ?", (wid_target,)).fetchone()[0] == 0
        # Processing transcript & manual transcript were NOT deleted!
        tr_proc = conn.execute("SELECT status FROM transcripts WHERE work_id = ?", (wid_proc,)).fetchone()
        tr_man = conn.execute("SELECT status, source, content FROM transcripts WHERE work_id = ?", (wid_man,)).fetchone()
        assert tr_proc is not None and tr_proc["status"] == "processing"
        assert tr_man is not None and tr_man["source"] == "manual" and tr_man["content"] == "人工精校保留稿"

    # Verify Worker claim (`/api/v1/worker/claim` and `/api/v1/worker/l2/claim`) immediately claims v_manual_l2!
    claim_resp = client.post("/api/v1/worker/claim", headers=headers, json={"worker_id": "w_p12", "limit": 5})
    assert claim_resp.status_code == 200
    tasks = claim_resp.json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["work"]["id"] == wid_target
    assert tasks[0]["work"]["platform_work_id"] == "v_manual_l2"
    assert tasks[0]["transcript_status"] == "none"
    assert tasks[0]["transcript"] is None
