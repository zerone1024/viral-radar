from __future__ import annotations

import json
import pytest

from app.analyzers.l1_mock import L1RawCallResponse
from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import ManualClock
from app.schemas.api import L1SettingsConfig, SettingsUpdatePayload, try_parse_6_field_l1_json
from app.services.recovery_service import run_startup_recovery


def _valid_6_field_json(life: str = "长青") -> str:
    return json.dumps(
        {
            "summary": "高反差选题切中痛点",
            "factors": ["反常识钩子", "量化清单"],
            "confidence": 0.9,
            "caveats": ["需结合完播率验证"],
            "life": life,
            "life_reason": "底层方法论长期有效",
        },
        ensure_ascii=False,
    )


def _seed_baseline_creator(container, cid_str: str = "u_l1_base") -> None:
    hist = [
        StandardizedPost(id=f"hb_{i}", title="Hist", create_time=1700000000 + i, likes=100)
        for i in range(10)
    ]
    container.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id=cid_str,
        account=StandardizedAccount(name="L1Creator", followers=10_000),  # B tier, M_base=0.15
        posts=hist,
        batch_observed_at="2026-12-09T10:00:00+08:00",
    )


def test_ac6_enqueue_filter_priority_and_strict_types(make_container) -> None:
    # Strict schema rejects string confidence "0.85" and boolean True
    bad_str_conf = json.dumps(
        {
            "summary": "S",
            "factors": ["F1"],
            "confidence": "0.85",
            "caveats": [],
            "life": "长青",
            "life_reason": "R",
        }
    )
    with pytest.raises(ValueError):
        try_parse_6_field_l1_json(bad_str_conf)

    c = make_container(sub_dir="ac6", l1_mode="mock")
    _seed_baseline_creator(c)

    # 8 works: ordinary (likes=120 -> R=1.2), low_quality (likes=300 -> R=3.0, M=0.03 < 0.15),
    # T1 old/new (likes=1600 -> R=16, M=0.16), T2 old/new (likes=2500 -> R=25, M=0.25), T3 old/new (likes=5000 -> R=50, M=0.50)
    posts = [
        StandardizedPost(id="w_ord", title="Ord", create_time=1700100100, likes=120),
        StandardizedPost(id="w_lq", title="LQ", create_time=1700100200, likes=300),
        StandardizedPost(id="w_t1_old", title="T1Old", create_time=1700101000, likes=1600),
        StandardizedPost(id="w_t1_new", title="T1New", create_time=1700102000, likes=1600),
        StandardizedPost(id="w_t2_old", title="T2Old", create_time=1700103000, likes=2500),
        StandardizedPost(id="w_t2_new", title="T2New", create_time=1700104000, likes=2500),
        StandardizedPost(id="w_t3_old", title="T3Old", create_time=1700105000, likes=5000),
        StandardizedPost(id="w_t3_new", title="T3New", create_time=1700106000, likes=5000),
    ]
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_l1_base",
        account=StandardizedAccount(name="L1Creator", followers=10_000),
        posts=posts,
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    consumed_order: list[str] = []
    orig_analyze = c.l1_service._mock_analyzer.analyze

    def spy_analyze(messages, work_ctx):
        consumed_order.append(work_ctx["platform_work_id"])
        return orig_analyze(messages, work_ctx)

    c.l1_service._mock_analyzer.analyze = spy_analyze
    c.l1_service.drain_runnable_queue(max_tasks=20)

    assert consumed_order == [
        "w_t3_new",
        "w_t3_old",
        "w_t2_new",
        "w_t2_old",
        "w_t1_new",
        "w_t1_old",
    ]
    with c.db.read_connection() as conn:
        l1_q_all = conn.execute("SELECT COUNT(*) FROM analysis_queue WHERE task_type = 'L1'").fetchone()[0]
        assert l1_q_all == 6
        analyses = conn.execute("SELECT result_json FROM analyses WHERE level = 'L1'").fetchall()
        assert len(analyses) == 6
        for a in analyses:
            parsed = json.loads(a["result_json"])
            assert set(parsed.keys()) == {"summary", "factors", "confidence", "caveats", "life", "life_reason"}


def test_ac7_strict_6_fields_retry_and_fixed_price_with_usage(make_container) -> None:
    c = make_container(sub_dir="ac7", l1_mode="live", deepseek_api_key="sk_test_ac7")
    c.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                base_url="https://api.deepseek.com/v1",
                model="deepseek-flash",
                pricing_mode="fixed",
                fixed_call_cost_usd="0.05",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(c, "u_ac7")
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_ac7",
        account=StandardizedAccount(name="AC7", followers=10_000),
        posts=[
            StandardizedPost(id="t_non_json", title="Bad1", create_time=1700200300, likes=5000),
            StandardizedPost(id="t_7_fields", title="Bad2", create_time=1700200200, likes=5000),
            StandardizedPost(id="t_valid", title="Good3", create_time=1700200100, likes=5000),
        ],
        batch_observed_at="2026-12-09T11:00:00+08:00",
    )

    call_count = 0

    class StubClient:
        def complete(self, messages, *, model, max_output_tokens=512):
            nonlocal call_count
            call_count += 1
            blob = messages[-1]["content"]
            if "Bad1" in blob:
                raw = "NOT VALID JSON AT ALL"
            elif "Bad2" in blob:
                d = json.loads(_valid_6_field_json())
                d["extra_field"] = "forbidden_7th_field"
                raw = json.dumps(d, ensure_ascii=False)
            else:
                raw = _valid_6_field_json()
            return L1RawCallResponse(
                raw_content=raw,
                model_name=model,
                source="live",
                prompt_tokens=200,
                completion_tokens=80,
                has_valid_usage=True,
            )

    c.l1_service._live_client_factory = lambda snap: StubClient()
    c.l1_service.drain_runnable_queue(max_tasks=10)

    assert call_count == 7  # 3 + 3 + 1
    ledger = c.l1_service.get_today_ledger_summary()
    assert float(ledger["total_committed_usd"]) == pytest.approx(0.35)
    assert ledger["completed_count"] == 1

    with c.db.read_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM analyses WHERE level = 'L1'").fetchone()[0] == 1
        statuses = {
            r["platform_work_id"]: r["status"]
            for r in conn.execute(
                "SELECT w.platform_work_id, aq.status FROM analysis_queue aq JOIN works w ON w.id = aq.work_id WHERE aq.task_type = 'L1'"
            ).fetchall()
        }
        assert statuses == {"t_non_json": "failed", "t_7_fields": "failed", "t_valid": "completed"}


def test_ac8_pico_budget_crash_and_pricing_target_lock(make_client) -> None:
    # --- Scenario A: $0.20 fixed cost, $0.50 cap, 4 pending tasks -> 2 sent ($0.40), 429 on manual, resumes next day ---
    clock_a = ManualClock("2026-12-09T20:00:00.000000+08:00")
    client_a, ca = make_client(sub_dir="ac8_a", clock=clock_a, l1_mode="live", deepseek_api_key="sk_a")
    ca.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.20",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(ca, "u_a")
    ca.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_a",
        account=StandardizedAccount(name="UA", followers=10_000),
        posts=[
            StandardizedPost(id=f"wa_{i}", title=f"WA{i}", create_time=1700300000 + i, likes=5000)
            for i in range(4)
        ],
        batch_observed_at="2026-12-09T20:00:00+08:00",
    )
    sent_a = 0

    class OkClient:
        def complete(self, messages, *, model, max_output_tokens=512):
            nonlocal sent_a
            sent_a += 1
            return L1RawCallResponse(raw_content=_valid_6_field_json(), model_name=model, source="live", has_valid_usage=False)

    ca.l1_service._live_client_factory = lambda snap: OkClient()
    ca.l1_service.drain_runnable_queue(max_tasks=10)
    assert sent_a == 2
    assert float(ca.l1_service.get_today_ledger_summary()["total_committed_usd"]) == pytest.approx(0.40)

    with ca.db.read_connection() as conn:
        pending_wid = conn.execute(
            "SELECT work_id FROM analysis_queue WHERE task_type = 'L1' AND status = 'pending' LIMIT 1"
        ).fetchone()["work_id"]
    r_429 = client_a.post(f"/api/v1/works/{pending_wid}/analyze/l1")
    assert r_429.status_code == 429

    # Advance across Shanghai midnight -> 2026-12-10 00:00:05
    clock_a.set_time("2026-12-10T00:00:05.000000+08:00")
    ca.l1_service.drain_runnable_queue(max_tasks=10)
    assert sent_a == 4

    # --- Scenario B: daily_max_count = 2 cap with $10.00 budget ---
    _, cb = make_client(sub_dir="ac8_b", l1_mode="live", deepseek_api_key="sk_b")
    cb.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="10.00",
                daily_max_count=2,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.20",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(cb, "u_b")
    cb.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_b",
        account=StandardizedAccount(name="UB", followers=10_000),
        posts=[
            StandardizedPost(id=f"wb_{i}", title=f"WB{i}", create_time=1700300000 + i, likes=5000)
            for i in range(4)
        ],
        batch_observed_at="2026-12-09T20:00:00+08:00",
    )
    sent_b = 0

    class OkClientB:
        def complete(self, messages, *, model, max_output_tokens=512):
            nonlocal sent_b
            sent_b += 1
            return L1RawCallResponse(raw_content=_valid_6_field_json(), model_name=model, source="live")

    cb.l1_service._live_client_factory = lambda snap: OkClientB()
    cb.l1_service.drain_runnable_queue(max_tasks=10)
    assert sent_b == 2

    # --- Scenario C: Crash after Stage A reservation & vendor charge before Stage C -> restart retains $0.40 ---
    _, cc = make_client(sub_dir="ac8_c", l1_mode="live", deepseek_api_key="sk_c")
    cc.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.20",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(cc, "u_c")
    cc.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_c",
        account=StandardizedAccount(name="UC", followers=10_000),
        posts=[
            StandardizedPost(id=f"wc_{i}", title=f"WC{i}", create_time=1700300000 + i, likes=5000)
            for i in range(3)
        ],
        batch_observed_at="2026-12-09T20:00:00+08:00",
    )
    vendor_charged_usd = 0.0

    class VendorClientC:
        def complete(self, messages, *, model, max_output_tokens=512):
            nonlocal vendor_charged_usd
            vendor_charged_usd += 0.20
            return L1RawCallResponse(raw_content=_valid_6_field_json(), model_name=model, source="live")

    cc.l1_service._live_client_factory = lambda snap: VendorClientC()
    # Task 1 completes normally ($0.20)
    cc.l1_service.process_one_task()
    assert vendor_charged_usd == pytest.approx(0.20)

    # Task 2 reserves Stage A ($0.20) and vendor charges $0.20, then process crashes BEFORE Stage C!
    st_a2 = cc.l1_service.reserve_stage_a()
    assert st_a2 is not None and st_a2.allowed is True
    vendor_charged_usd += 0.20  # Vendor charged $0.40 cumulative

    # Simulate process restart recovery
    rec = run_startup_recovery(cc.db, cc.clock)
    assert rec["l1_unconfirmed_settled"] == 1
    assert float(cc.l1_service.get_today_ledger_summary()["total_committed_usd"]) == pytest.approx(0.40)

    # Resume worker: remaining tasks require $0.20, $0.40 + $0.20 > $0.50 -> hard blocked! Vendor charge stays $0.40 <= $0.50!
    cc.l1_service.drain_runnable_queue(max_tasks=10)
    assert vendor_charged_usd == pytest.approx(0.40)

    # --- Scenario D: Dynamic byte-level BPE ceiling ($300/1M, max_output_tokens=100, 1000 UTF-8 bytes) + target confirmation gate ---
    client_d, cd = make_client(sub_dir="ac8_d", l1_mode="live", deepseek_api_key="sk_d")
    cd.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                pricing_mode="token",
                price_in_per_1m="300.0",
                price_out_per_1m="300.0",
                max_output_tokens=100,
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(cd, "u_d")
    cd.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_d",
        account=StandardizedAccount(name="UD", followers=10_000),
        posts=[
            StandardizedPost(id="wd_1", title="WD1", create_time=1700300200, likes=5000),
            StandardizedPost(id="wd_2", title="WD2", create_time=1700300100, likes=5000),
        ],
        batch_observed_at="2026-12-09T20:00:00+08:00",
    )
    msg_1000 = [{"role": "user", "content": "A" * 1000}]
    sent_d = 0

    class TokenClientD:
        def complete(self, messages, *, model, max_output_tokens=100):
            nonlocal sent_d
            sent_d += 1
            return L1RawCallResponse(
                raw_content=_valid_6_field_json(),
                model_name=model,
                source="live",
                prompt_tokens=1000,
                completion_tokens=100,
                has_valid_usage=True,
            )

    cd.l1_service._live_client_factory = lambda snap: TokenClientD()
    # Reserve & settle task 1: reserved = (1000 + 64 + 100) * $0.0003 = $0.3492, settled = 1100 * $0.0003 = $0.33
    r1 = cd.l1_service.process_one_task(custom_messages_override=msg_1000)
    assert r1 is not None and r1["status"] == "completed"
    assert float(cd.l1_service.get_today_ledger_summary()["total_committed_usd"]) == pytest.approx(0.33)

    # Task 2: $0.33 + $0.3492 = $0.6792 > $0.50 -> blocked BEFORE sending!
    r2 = cd.l1_service.process_one_task(custom_messages_override=msg_1000)
    assert r2 is not None and r2["status"] == "blocked" and r2["block_reason"] == "l1_quota_exhausted"
    assert sent_d == 1

    # Also verify switching base_url while keeping old `fixed` price WITHOUT confirming new target blocks with l1_pricing_unconfigured (0 calls!)
    cd.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="5.00",
                daily_max_count=100,
                base_url="https://api.deepseek.com/v1",
                model="deepseek-flash",
                pricing_mode="fixed",
                fixed_call_cost_usd="0.05",
                confirm_active_pricing=True,
            )
        )
    )
    # Now switch base_url to custom gateway WITHOUT confirm_active_pricing!
    cd.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="5.00",
                daily_max_count=100,
                base_url="https://expensive-gateway.example/v1",
                model="deepseek-flash",
                pricing_mode="fixed",
                fixed_call_cost_usd="0.05",
                confirm_active_pricing=False,
            )
        )
    )
    r3 = cd.l1_service.process_one_task()
    assert r3 is not None and r3["status"] == "blocked" and r3["block_reason"] == "l1_pricing_unconfigured"
    assert sent_d == 1


def test_gate2_p0_3_backup_restore_freezes_paid_l1_until_next_shanghai_day(make_client) -> None:
    """[P0-3] Gate 2 Patch Verification:
    Restoring a DB containing `backup_restore_guard` freezes paid L1 for the entire current Shanghai day
    (including across same-day restarts and rejecting manual reconcile unlock), and automatically resumes
    after next Shanghai 00:00:05.
    """
    clock = ManualClock("2026-12-09T14:00:00.000000+08:00")
    client, c = make_client(sub_dir="p0_3_restore", clock=clock, l1_mode="live", deepseek_api_key="sk_p03")
    c.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.10",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(c, "u_p03")
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_p03",
        account=StandardizedAccount(name="P03", followers=10_000),
        posts=[StandardizedPost(id="w_p03_1", title="P03", create_time=1700400100, likes=5000)],
        batch_observed_at="2026-12-09T14:00:00+08:00",
    )

    # Simulate restoring from a backup that contains `backup_restore_guard`
    with c.db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            (
                "backup_restore_guard",
                json.dumps({"snapshot_shanghai_date": "2026-12-09", "restored_unreconciled": True}),
                clock.now_shanghai_iso(),
            ),
        )

    rec1 = run_startup_recovery(c.db, clock)
    assert rec1["restore_hold_activated"] is True

    external_calls = 0

    class PaidClient:
        def complete(self, messages, *, model, max_output_tokens=512):
            nonlocal external_calls
            external_calls += 1
            return L1RawCallResponse(raw_content=_valid_6_field_json(), model_name=model, source="live")

    c.l1_service._live_client_factory = lambda snap: PaidClient()

    # 1) Same day: paid L1 makes 0 external calls and task remains `pending`
    res_day1 = c.l1_service.process_one_task()
    assert res_day1 is not None and res_day1["status"] == "blocked" and res_day1["block_reason"] == "l1_restore_hold"
    assert external_calls == 0

    # 2) Manual reconcile unlock endpoint is strictly disabled (HTTP 409) and does NOT unfreeze
    r_unlock = client.post("/api/v1/settings/l1/reconcile", json={"external_spent_usd": "0.10"})
    assert r_unlock.status_code == 409
    assert c.l1_service.get_today_ledger_summary()["reconciliation_hold"] is True

    # 3) Restarting again later on the same Shanghai day (2026-12-09 22:00) STILL keeps paid L1 frozen!
    clock.set_time("2026-12-09T22:00:00.000000+08:00")
    run_startup_recovery(c.db, clock)
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_p03",
        account=StandardizedAccount(name="P03", followers=10_000),
        posts=[StandardizedPost(id="w_p03_2", title="P03_2", create_time=1700400200, likes=5000)],
        batch_observed_at="2026-12-09T22:00:00+08:00",
    )
    res_same_day_restart = c.l1_service.process_one_task()
    assert res_same_day_restart is not None and res_same_day_restart["block_reason"] == "l1_restore_hold"
    assert external_calls == 0

    # 4) Advance to next Shanghai day 00:00:05 -> automatically unblocks and consumes normally (even across restarts)!
    clock.set_time("2026-12-10T00:00:05.000000+08:00")
    run_startup_recovery(c.db, clock)
    assert c.l1_service.get_today_ledger_summary()["reconciliation_hold"] is False
    c.l1_service.drain_runnable_queue(max_tasks=10)
    assert external_calls == 2


def test_gate2_p1_1_cross_midnight_and_duplicate_stage_c_settlement(make_container) -> None:
    """[P1-1] Gate 2 Patch Verification:
    Reservation at Shanghai 23:59 (`2026-12-09`), response settled at 00:01 (`2026-12-10`),
    and Stage C called twice with the same `(reservation_date, reservation_id)`:
    - Cost is charged strictly ONCE on `2026-12-09` ($0.00 on `2026-12-10`);
    - `completed_count` is credited strictly ONCE on `2026-12-10` (0 on `2026-12-09`).
    """
    clock = ManualClock("2026-12-09T23:59:00.000000+08:00")
    c = make_container(sub_dir="p1_1_midnight", clock=clock, l1_mode="live", deepseek_api_key="sk_p11")
    c.settings_service.update_settings(
        SettingsUpdatePayload(
            l1=L1SettingsConfig(
                daily_budget_usd="0.50",
                daily_max_count=100,
                pricing_mode="fixed",
                fixed_call_cost_usd="0.12",
                confirm_active_pricing=True,
            )
        )
    )
    _seed_baseline_creator(c, "u_p11")
    c.ingestion_service.ingest_creator_batch(
        is_demo=0,
        platform="douyin",
        platform_id="u_p11",
        account=StandardizedAccount(name="P11", followers=10_000),
        posts=[StandardizedPost(id="w_p11_1", title="MidnightWork", create_time=1700500100, likes=5000)],
        batch_observed_at="2026-12-09T23:59:00+08:00",
    )

    # Reserve at 2026-12-09 23:59:00
    stage_a = c.l1_service.reserve_stage_a()
    assert stage_a is not None and stage_a.allowed is True
    assert stage_a.reservation_date == "2026-12-09"

    # Cross Shanghai midnight to 2026-12-10 00:01:00
    clock.set_time("2026-12-10T00:01:00.000000+08:00")
    resp = L1RawCallResponse(raw_content=_valid_6_field_json(), model_name="deepseek-flash", source="live")

    # Call Stage C settlement TWICE with the same (reservation_date, reservation_id)
    settle_1 = c.l1_service.settle_stage_c(
        queue_id=stage_a.queue_id,
        reservation_date=stage_a.reservation_date,
        reservation_id=stage_a.reservation_id,
        is_paid=True,
        raw_response=resp,
    )
    settle_2 = c.l1_service.settle_stage_c(
        queue_id=stage_a.queue_id,
        reservation_date=stage_a.reservation_date,
        reservation_id=stage_a.reservation_id,
        is_paid=True,
        raw_response=resp,
    )
    assert settle_1["status"] == "completed" and settle_1["duplicate"] is False
    assert settle_2["duplicate"] is True

    # Verify Day 2 (2026-12-10): cost = $0.00, completed_count = 1
    day2_summary = c.l1_service.get_today_ledger_summary()
    assert day2_summary["date"] == "2026-12-10"
    assert float(day2_summary["total_committed_usd"]) == pytest.approx(0.00)
    assert day2_summary["completed_count"] == 1

    # Verify Day 1 (2026-12-09): cost = $0.12 (only once!), completed_count = 0
    clock.set_time("2026-12-09T23:59:30.000000+08:00")
    day1_summary = c.l1_service.get_today_ledger_summary()
    assert day1_summary["date"] == "2026-12-09"
    assert float(day1_summary["total_committed_usd"]) == pytest.approx(0.12)
    assert day1_summary["completed_count"] == 0
