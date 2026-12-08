from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, localcontext
import json
from typing import Any, Callable
import uuid

from app.analyzers.l1_mock import L1RawCallResponse, MockL1Analyzer, build_l1_messages
from app.analyzers.l1_openai import L1UpstreamError, OpenAICompatibleL1Client
from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import L1ResultSchema, try_parse_6_field_l1_json
from app.services.ingestion_service import enqueue_or_promote_manual_task_in_tx
from app.services.recovery_service import load_or_init_l1_ledger_in_conn, save_l1_ledger_in_conn
from app.services.settings_service import SettingsService, load_system_config_in_conn

PICO_PER_USD = Decimal("1000000000000")  # 10^12 pico-USD = $1.00
CHATML_FRAME_OVERHEAD_TOKENS = 64
L1_MAX_OUTPUT_TOKENS = 512


class PricingUnconfiguredError(RuntimeError):
    """Raised when active L1 target (base_url, model, pricing_mode) lacks confirmed valid positive pricing."""


class RestoreHoldActiveError(RuntimeError):
    """Raised when paid L1 is frozen for the current Shanghai day after restoring from backup ([P0-3])."""


class QuotaExhaustedError(RuntimeError):
    """Raised when today's L1 dollar budget or daily completion count cap has been reached."""


def usd_to_pico_ceiling(val: str | int | float | Decimal) -> int:
    with localcontext() as ctx:
        ctx.prec = 38
        return int((Decimal(str(val)) * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))


def pico_to_exact_usd_str(pico: int) -> str:
    with localcontext() as ctx:
        ctx.prec = 38
        return f"{(Decimal(int(pico)) / PICO_PER_USD):.12f}"


def pico_to_float_usd(pico: int) -> float:
    return round(float(Decimal(int(pico)) / PICO_PER_USD), 8)


def sum_local_calls_pico(ledger: dict[str, Any]) -> int:
    total = 0
    for c in ledger.get("calls", []):
        if c.get("status") == "reserved":
            total += int(c.get("reserved_max_cost_pico_usd") or 0)
        else:
            total += int(c.get("settled_cost_pico_usd") or 0)
    return total


def sum_total_committed_pico(ledger: dict[str, Any]) -> int:
    return sum_local_calls_pico(ledger) + int(ledger.get("reconciled_gap_pico_usd") or 0)


def is_pricing_confirmed_for_active_target(pricing_snap: dict[str, Any]) -> bool:
    confirmed = pricing_snap.get("pricing_confirmed_for") or {}
    return (
        bool(pricing_snap.get("base_url"))
        and bool(pricing_snap.get("model"))
        and confirmed.get("base_url") == pricing_snap.get("base_url")
        and confirmed.get("model") == pricing_snap.get("model")
        and confirmed.get("pricing_mode") == pricing_snap.get("pricing_mode")
    )


def compute_reserved_max_cost_pico(messages: list[dict[str, str]], pricing_snap: dict[str, Any]) -> int:
    """Compute strict worst-case upper bound in pico-USD (1 UTF-8 byte = 1 token + 64 frame overhead + max_output_tokens).
    Mandatory first-line check across BOTH `token` and `fixed` pricing modes ([P0-3]).
    """
    if not is_pricing_confirmed_for_active_target(pricing_snap):
        raise PricingUnconfiguredError("l1_pricing_unconfigured")

    mode = pricing_snap.get("pricing_mode")
    if mode == "fixed":
        fixed = pricing_snap.get("fixed_call_cost_usd")
        if fixed is None or str(fixed).strip() == "" or Decimal(str(fixed)) <= 0:
            raise PricingUnconfiguredError("l1_pricing_unconfigured")
        return usd_to_pico_ceiling(fixed)

    if mode == "token":
        p_in_raw = pricing_snap.get("price_in_per_1m")
        p_out_raw = pricing_snap.get("price_out_per_1m")
        if (
            p_in_raw is None
            or p_out_raw is None
            or str(p_in_raw).strip() == ""
            or str(p_out_raw).strip() == ""
            or Decimal(str(p_in_raw)) <= 0
            or Decimal(str(p_out_raw)) <= 0
        ):
            raise PricingUnconfiguredError("l1_pricing_unconfigured")
        p_in = Decimal(str(p_in_raw))
        p_out = Decimal(str(p_out_raw))
        max_in_tokens = (
            sum(len((m.get("content") or "").encode("utf-8")) for m in messages) + CHATML_FRAME_OVERHEAD_TOKENS
        )
        max_out_tokens = int(pricing_snap.get("max_output_tokens") or L1_MAX_OUTPUT_TOKENS)
        with localcontext() as ctx:
            ctx.prec = 38
            usd = (Decimal(max_in_tokens) * p_in + Decimal(max_out_tokens) * p_out) / Decimal(1_000_000)
            return int((usd * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))

    raise PricingUnconfiguredError("l1_pricing_unconfigured")


def compute_settled_cost_pico_for_call(
    call_rec: dict[str, Any],
    resp: L1RawCallResponse | None,
) -> tuple[int, bool]:
    """Compute exact settled pico-USD using the call's frozen pricing_snapshot.
    Returns (settled_pico, contract_violated).
    """
    reserved_pico = int(call_rec["reserved_max_cost_pico_usd"])
    snap = call_rec.get("pricing_snapshot") or {}
    mode = snap.get("pricing_mode")

    if mode == "fixed":
        return reserved_pico, False

    if resp is None or not resp.has_valid_usage or resp.prompt_tokens is None or resp.completion_tokens is None:
        # Missing usage or HTTP timeout/5xx -> settle full reserved ceiling
        return reserved_pico, False

    p_in = Decimal(str(snap["price_in_per_1m"]))
    p_out = Decimal(str(snap["price_out_per_1m"]))
    out_tokens = int(resp.completion_tokens) + int(resp.reasoning_tokens or 0)
    with localcontext() as ctx:
        ctx.prec = 38
        actual_usd = (Decimal(int(resp.prompt_tokens)) * p_in + Decimal(out_tokens) * p_out) / Decimal(1_000_000)
        actual_pico = int((actual_usd * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))

    if actual_pico > reserved_pico:
        # Gateway violated max_tokens contract -> record true higher cost and trip circuit breaker
        return actual_pico, True
    return actual_pico, False


@dataclass
class StageAResult:
    allowed: bool
    is_paid: bool
    queue_id: int
    work_id: int
    reservation_id: str | None = None
    reservation_date: str | None = None
    reserved_pico: int = 0
    messages: list[dict[str, str]] | None = None
    work_context: dict[str, Any] | None = None
    pricing_snapshot: dict[str, Any] | None = None
    block_reason: str | None = None


class L1Service:
    """L1 fast review pipeline with write-ahead SQLite reservation, [P0-3] restore-day hold,
    [P1-1] cross-midnight idempotent settlement, and strict 6-field JSON validation + 2 retries.
    """

    def __init__(
        self,
        db: SQLiteCoordinator,
        config: AppConfig,
        clock: Clock,
        settings_service: SettingsService,
        redactor: SecretRedactor,
        live_client_factory: Callable[[dict[str, Any]], OpenAICompatibleL1Client] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._clock = clock
        self._settings = settings_service
        self._redactor = redactor
        self._mock_analyzer = MockL1Analyzer()
        self._live_client_factory = live_client_factory or self._default_live_client_factory

    def _default_live_client_factory(self, pricing_snap: dict[str, Any]) -> OpenAICompatibleL1Client:
        return OpenAICompatibleL1Client(
            api_key=self._config.effective_l1_api_key,
            base_url=str(pricing_snap["base_url"]),
        )

    def get_today_ledger_summary(self) -> dict[str, Any]:
        today = self._clock.today_shanghai_str()
        with self._db.read_connection() as conn:
            sys_cfg = load_system_config_in_conn(conn)
            ledger = load_or_init_l1_ledger_in_conn(conn, today)
            in_flight = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue WHERE task_type = 'L1' AND status = 'processing'"
            ).fetchone()
            in_flight_cnt = int(in_flight["cnt"]) if in_flight else 0
            total_pico = sum_total_committed_pico(ledger)
            return {
                "date": today,
                "daily_budget_usd": str(sys_cfg["l1"]["daily_budget_usd"]),
                "total_committed_usd": pico_to_exact_usd_str(total_pico),
                "local_calls_usd": pico_to_exact_usd_str(sum_local_calls_pico(ledger)),
                "reconciled_gap_usd": pico_to_exact_usd_str(int(ledger.get("reconciled_gap_pico_usd") or 0)),
                "completed_count": int(ledger.get("completed_count") or 0),
                "in_flight_count": in_flight_cnt,
                "daily_max_count": int(sys_cfg["l1"]["daily_max_count"]),
                "reconciliation_hold": bool(ledger.get("reconciliation_hold")),
                "usage_contract_violated": bool(ledger.get("usage_contract_violated")),
                "calls_count": len(ledger.get("calls", [])),
            }

    def unblock_new_day_tasks(self) -> int:
        """Clear yesterday's quota/restore-hold blocks when Shanghai clock enters a new day."""
        today = self._clock.today_shanghai_str()
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL, updated_at = ? "
                "WHERE task_type = 'L1' AND status = 'pending' "
                "  AND blocked_reason IN ('l1_quota_exhausted', 'l1_restore_hold', 'l1_usage_contract_violated') "
                "  AND blocked_date IS NOT NULL AND blocked_date < ?",
                (now_iso, today),
            )
            return cur.rowcount if cur.rowcount > 0 else 0

    def trigger_manual_l1(self, work_id: int) -> dict[str, Any]:
        """Manual L1 trigger/rerun from Work Detail:
        Checks immediate readiness/quota (committing blocked_reason on block) and raises 503 / 429 when blocked.
        """
        today = self._clock.today_shanghai_str()
        with self._db.write_transaction() as conn:
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                raise KeyError(f"work_not_found:{work_id}")
            qinfo = enqueue_or_promote_manual_task_in_tx(
                conn,
                self._clock,
                work_id=work_id,
                task_type="L1",
                priority_grade=str(wrow["grade"]),
                work_create_time=int(wrow["create_time"]),
            )
            queue_id = int(qinfo["queue_id"])

            # Pre-validate active gates so manual trigger gives immediate 503 / 429 feedback and commits block state
            sys_cfg = load_system_config_in_conn(conn)
            ledger = load_or_init_l1_ledger_in_conn(conn, today)
            driver = self._config.effective_l1_driver()
            is_paid = driver == "openai"
            now_iso = self._clock.now_shanghai_iso()

            in_flight_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue "
                "WHERE task_type = 'L1' AND status = 'processing' AND active_reservation_id IS NOT NULL"
            ).fetchone()
            in_flight_cnt = int(in_flight_row["cnt"]) if in_flight_row else 0
            daily_max_count = int(sys_cfg["l1"]["daily_max_count"])

            if is_paid:
                if bool(ledger.get("reconciliation_hold")):
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_restore_hold', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_restore_hold", "http_status": 503}

                if bool(ledger.get("usage_contract_violated")):
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_usage_contract_violated', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_usage_contract_violated", "http_status": 503}

                pricing_snap = self._settings.resolve_effective_l1_pricing_snapshot(sys_cfg)
                tr_row = conn.execute(
                    "SELECT content FROM transcripts WHERE work_id = ? AND status = 'completed'",
                    (work_id,),
                ).fetchone()
                work_ctx = dict(wrow)
                work_ctx["transcript_excerpt"] = str(tr_row["content"] or "") if tr_row else ""
                messages = build_l1_messages(work_ctx)
                try:
                    reserved_pico = compute_reserved_max_cost_pico(messages, pricing_snap)
                except PricingUnconfiguredError:
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_pricing_unconfigured', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_pricing_unconfigured", "http_status": 503}

                budget_pico = usd_to_pico_ceiling(sys_cfg["l1"]["daily_budget_usd"])
                committed_pico = sum_total_committed_pico(ledger)
                if (int(ledger.get("completed_count") or 0) + in_flight_cnt >= daily_max_count) or (
                    committed_pico + reserved_pico > budget_pico
                ):
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_quota_exhausted', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_quota_exhausted", "http_status": 429}
            else:
                if int(ledger.get("completed_count") or 0) + in_flight_cnt >= daily_max_count:
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_quota_exhausted', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_quota_exhausted", "http_status": 429}

            return {"queue_id": queue_id, "status": qinfo["status"], "enqueue_source": "manual", "http_status": 200}

    def reserve_stage_a(
        self,
        target_queue_id: int | None = None,
        custom_messages_override: list[dict[str, str]] | None = None,
    ) -> StageAResult | None:
        """Stage A: Atomically select highest-priority runnable L1 queue task and persist write-ahead reservation
        BEFORE any external HTTP connection is opened.
        """
        self.unblock_new_day_tasks()
        today = self._clock.today_shanghai_str()
        now_iso = self._clock.now_shanghai_iso()

        with self._db.write_transaction() as conn:
            if target_queue_id is not None:
                qrow = conn.execute(
                    "SELECT * FROM analysis_queue WHERE id = ? AND task_type = 'L1' AND status = 'pending'",
                    (target_queue_id,),
                ).fetchone()
            else:
                qrow = conn.execute(
                    "SELECT * FROM analysis_queue "
                    "WHERE task_type = 'L1' AND status = 'pending' "
                    "  AND (blocked_reason IS NULL OR (blocked_date IS NOT NULL AND blocked_date < ?)) "
                    "ORDER BY priority_rank DESC, work_create_time DESC, id ASC LIMIT 1",
                    (today,),
                ).fetchone()

            if not qrow:
                return None

            queue_id = int(qrow["id"])
            work_id = int(qrow["work_id"])
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                conn.execute(
                    "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now_iso, queue_id),
                )
                return None

            tr_row = conn.execute(
                "SELECT content FROM transcripts WHERE work_id = ? AND status = 'completed'",
                (work_id,),
            ).fetchone()
            work_ctx = dict(wrow)
            work_ctx["transcript_excerpt"] = str(tr_row["content"] or "") if tr_row else ""
            messages = custom_messages_override if custom_messages_override is not None else build_l1_messages(work_ctx)

            sys_cfg = load_system_config_in_conn(conn)
            ledger = load_or_init_l1_ledger_in_conn(conn, today)
            daily_max_count = int(sys_cfg["l1"]["daily_max_count"])

            in_flight_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue "
                "WHERE task_type = 'L1' AND status = 'processing' AND active_reservation_id IS NOT NULL"
            ).fetchone()
            in_flight_cnt = int(in_flight_row["cnt"]) if in_flight_row else 0

            driver = self._config.effective_l1_driver()
            is_paid = driver == "openai"

            if not is_paid:
                # Mock mode ($0.00 cost, subject to daily_max_count)
                if int(ledger.get("completed_count") or 0) + in_flight_cnt >= daily_max_count:
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_quota_exhausted', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return StageAResult(allowed=False, is_paid=False, queue_id=queue_id, work_id=work_id, block_reason="l1_quota_exhausted")

                res_id = str(uuid.uuid4())
                conn.execute(
                    "UPDATE analysis_queue SET status = 'processing', active_reservation_id = ?, "
                    "reservation_date = ?, reserved_max_cost_pico_usd = 0, blocked_reason = NULL, blocked_date = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (res_id, today, now_iso, queue_id),
                )
                return StageAResult(
                    allowed=True,
                    is_paid=False,
                    queue_id=queue_id,
                    work_id=work_id,
                    reservation_id=res_id,
                    reservation_date=today,
                    reserved_pico=0,
                    messages=messages,
                    work_context=work_ctx,
                )

            # Paid live mode checks:
            # 1) [P0-3] Restore hold check (persisted until next Shanghai 00:00, no manual unlock!)
            if bool(ledger.get("reconciliation_hold")):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_restore_hold', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_restore_hold")

            # 2) Usage contract circuit breaker
            if bool(ledger.get("usage_contract_violated")):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_usage_contract_violated', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_usage_contract_violated")

            # 3) Pricing confirmation & worst-case cost ceiling check
            pricing_snap = self._settings.resolve_effective_l1_pricing_snapshot(sys_cfg)
            try:
                reserved_pico = compute_reserved_max_cost_pico(messages, pricing_snap)
            except PricingUnconfiguredError:
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_pricing_unconfigured', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_pricing_unconfigured")

            # 4) Daily count & pico-USD budget ceiling admission
            budget_pico = usd_to_pico_ceiling(sys_cfg["l1"]["daily_budget_usd"])
            committed_pico = sum_total_committed_pico(ledger)
            if (int(ledger.get("completed_count") or 0) + in_flight_cnt >= daily_max_count) or (
                committed_pico + reserved_pico > budget_pico
            ):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_quota_exhausted', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_quota_exhausted")

            # Admitted -> Commit reservation into SQLite BEFORE leaving `with` block!
            res_id = str(uuid.uuid4())
            attempt_no = int(qrow["attempts"]) + 1
            call_entry = {
                "reservation_id": res_id,
                "queue_id": queue_id,
                "work_id": work_id,
                "attempt_no": attempt_no,
                "status": "reserved",
                "pricing_snapshot": pricing_snap,
                "reserved_max_cost_pico_usd": reserved_pico,
                "reserved_max_cost_usd_exact": pico_to_exact_usd_str(reserved_pico),
                "settled_cost_pico_usd": 0,
                "settled_cost_usd_exact": "0.000000000000",
                "prompt_tokens": None,
                "completion_tokens": None,
                "reserved_at": now_iso,
                "settled_at": None,
            }
            ledger["calls"].append(call_entry)
            save_l1_ledger_in_conn(conn, today, ledger, now_iso)

            conn.execute(
                "UPDATE analysis_queue SET status = 'processing', active_reservation_id = ?, "
                "reservation_date = ?, reserved_max_cost_pico_usd = ?, blocked_reason = NULL, blocked_date = NULL, "
                "updated_at = ? WHERE id = ?",
                (res_id, today, reserved_pico, now_iso, queue_id),
            )
            return StageAResult(
                allowed=True,
                is_paid=True,
                queue_id=queue_id,
                work_id=work_id,
                reservation_id=res_id,
                reservation_date=today,
                reserved_pico=reserved_pico,
                messages=messages,
                work_context=work_ctx,
                pricing_snapshot=pricing_snap,
            )

    def settle_stage_c(
        self,
        *,
        queue_id: int,
        reservation_date: str,
        reservation_id: str,
        is_paid: bool,
        raw_response: L1RawCallResponse | None,
        call_error: str | None = None,
    ) -> dict[str, Any]:
        """Stage C ([P1-1]): Idempotent settlement keyed strictly by `(reservation_date, reservation_id)`:
        - Monetary cost settles strictly onto `reservation_date` ledger at most once;
        - Successful `completed_count` settles strictly onto actual `completion_date` (Shanghai date) at most once;
        - Duplicate settlement / callback with the same `(reservation_date, reservation_id)` is a safe zero-mutation no-op.
        """
        now_iso = self._clock.now_shanghai_iso()
        completion_date = self._clock.today_shanghai_str()

        parsed_l1: L1ResultSchema | None = None
        validation_err: str | None = call_error
        if raw_response is not None and validation_err is None:
            try:
                parsed_l1 = try_parse_6_field_l1_json(raw_response.raw_content)
            except Exception as exc:
                validation_err = f"l1_schema_invalid:{exc}"

        redacted_err = self._redactor.redact_text(validation_err) if validation_err else None

        with self._db.write_transaction() as conn:
            res_ledger = load_or_init_l1_ledger_in_conn(conn, reservation_date)
            settled_pico = 0
            contract_violated = False

            if is_paid:
                target_call: dict[str, Any] | None = None
                for c in res_ledger["calls"]:
                    if c.get("reservation_id") == reservation_id:
                        target_call = c
                        break
                if target_call is None:
                    return {"status": "reservation_not_found", "duplicate": True}

                # [P1-1] Idempotency gate: if already settled or unconfirmed_settled, return immediately with ZERO mutation!
                if target_call.get("status") != "reserved":
                    return {
                        "status": target_call.get("status"),
                        "duplicate": True,
                        "settled_cost_pico_usd": int(target_call.get("settled_cost_pico_usd") or 0),
                    }

                settled_pico, contract_violated = compute_settled_cost_pico_for_call(target_call, raw_response)
                target_call["status"] = "settled"
                target_call["settled_cost_pico_usd"] = settled_pico
                target_call["settled_cost_usd_exact"] = pico_to_exact_usd_str(settled_pico)
                target_call["prompt_tokens"] = raw_response.prompt_tokens if raw_response else None
                target_call["completion_tokens"] = raw_response.completion_tokens if raw_response else None
                target_call["settled_at"] = now_iso
                target_call["completion_date"] = completion_date
                if contract_violated:
                    res_ledger["usage_contract_violated"] = True

                save_l1_ledger_in_conn(conn, reservation_date, res_ledger, now_iso)

            # Conditional queue row update bound to (id, active_reservation_id, reservation_date)
            qrow = conn.execute(
                "SELECT * FROM analysis_queue WHERE id = ? AND active_reservation_id = ? AND reservation_date = ?",
                (queue_id, reservation_id, reservation_date),
            ).fetchone()
            if not qrow:
                # Duplicate call in mock mode or already transitioned
                return {"status": "already_transitioned", "duplicate": True, "settled_cost_pico_usd": settled_pico}

            work_id = int(qrow["work_id"])
            new_attempts = int(qrow["attempts"]) + 1
            max_att = int(qrow["max_attempts"] or 3)
            total_task_settled_pico = int(qrow["settled_cost_pico_usd"] or 0) + settled_pico

            if parsed_l1 is not None and raw_response is not None:
                result_json = json.dumps(parsed_l1.model_dump(), ensure_ascii=False)
                conn.execute(
                    "INSERT INTO analyses("
                    "work_id, level, result_json, life, confidence, model_name, source, "
                    "prompt_tokens, completion_tokens, cost_usd, created_at, updated_at"
                    ") VALUES (?, 'L1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(work_id, level) DO UPDATE SET "
                    "    result_json = excluded.result_json, "
                    "    life = excluded.life, "
                    "    confidence = excluded.confidence, "
                    "    model_name = excluded.model_name, "
                    "    source = excluded.source, "
                    "    prompt_tokens = excluded.prompt_tokens, "
                    "    completion_tokens = excluded.completion_tokens, "
                    "    cost_usd = excluded.cost_usd, "
                    "    updated_at = excluded.updated_at",
                    (
                        work_id,
                        result_json,
                        parsed_l1.life,
                        float(parsed_l1.confidence),
                        raw_response.model_name,
                        raw_response.source,
                        int(raw_response.prompt_tokens or 0),
                        int(raw_response.completion_tokens or 0),
                        pico_to_float_usd(settled_pico),
                        now_iso,
                        now_iso,
                    ),
                )
                arow = conn.execute(
                    "SELECT id FROM analyses WHERE work_id = ? AND level = 'L1'",
                    (work_id,),
                ).fetchone()
                analysis_id = int(arow["id"])

                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', attempts = ?, "
                    "active_reservation_id = NULL, settled_cost_pico_usd = ?, "
                    "completed_analysis_id = ?, completed_date = ?, last_error = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (new_attempts, total_task_settled_pico, analysis_id, completion_date, now_iso, queue_id),
                )

                # [P1-1] Increment completed_count strictly on `completion_date` (idempotent per reservation_id)
                comp_ledger = (
                    res_ledger
                    if completion_date == reservation_date
                    else load_or_init_l1_ledger_in_conn(conn, completion_date)
                )
                done_res_list: list[str] = comp_ledger.setdefault("completed_reservations", [])
                if reservation_id not in done_res_list:
                    done_res_list.append(reservation_id)
                    comp_ledger["completed_count"] = int(comp_ledger.get("completed_count") or 0) + 1
                    save_l1_ledger_in_conn(conn, completion_date, comp_ledger, now_iso)

                return {
                    "status": "completed",
                    "duplicate": False,
                    "queue_id": queue_id,
                    "analysis_id": analysis_id,
                    "settled_cost_pico_usd": settled_pico,
                    "attempts": new_attempts,
                }

            # Validation failed or upstream call errored -> do NOT write `analyses`
            next_status = "pending" if new_attempts < max_att else "failed"
            conn.execute(
                "UPDATE analysis_queue SET status = ?, attempts = ?, active_reservation_id = NULL, "
                "settled_cost_pico_usd = ?, last_error = ?, updated_at = ? WHERE id = ?",
                (next_status, new_attempts, total_task_settled_pico, redacted_err, now_iso, queue_id),
            )
            return {
                "status": next_status,
                "duplicate": False,
                "queue_id": queue_id,
                "settled_cost_pico_usd": settled_pico,
                "attempts": new_attempts,
                "error": redacted_err,
            }

    def process_one_task(
        self,
        target_queue_id: int | None = None,
        custom_messages_override: list[dict[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        """Process a single L1 task (up to max_attempts retries, each retry executing its own Stage A write-ahead reservation)."""
        stage_a = self.reserve_stage_a(
            target_queue_id=target_queue_id,
            custom_messages_override=custom_messages_override,
        )
        if stage_a is None:
            return None
        if not stage_a.allowed:
            return {"status": "blocked", "queue_id": stage_a.queue_id, "block_reason": stage_a.block_reason}

        current_queue_id = stage_a.queue_id
        last_result: dict[str, Any] | None = None

        while True:
            assert stage_a is not None and stage_a.allowed
            assert stage_a.reservation_id is not None and stage_a.reservation_date is not None
            raw_resp: L1RawCallResponse | None = None
            call_err: str | None = None

            try:
                if not stage_a.is_paid:
                    raw_resp = self._mock_analyzer.analyze(stage_a.messages or [], stage_a.work_context or {})
                else:
                    snap = stage_a.pricing_snapshot or {}
                    client = self._live_client_factory(snap)
                    raw_resp = client.complete(
                        stage_a.messages or [],
                        model=str(snap["model"]),
                        max_output_tokens=int(snap.get("max_output_tokens") or L1_MAX_OUTPUT_TOKENS),
                    )
            except (L1UpstreamError, Exception) as exc:
                call_err = self._redactor.redact_text(f"{type(exc).__name__}:{exc}")

            last_result = self.settle_stage_c(
                queue_id=stage_a.queue_id,
                reservation_date=stage_a.reservation_date,
                reservation_id=stage_a.reservation_id,
                is_paid=stage_a.is_paid,
                raw_response=raw_resp,
                call_error=call_err,
            )

            # If completed or permanently failed (3 attempts), stop retrying this task
            if last_result.get("status") != "pending":
                return last_result

            # Task returned to `pending` with attempts < 3 -> immediately attempt retry with fresh Stage A reservation!
            stage_a = self.reserve_stage_a(
                target_queue_id=current_queue_id,
                custom_messages_override=custom_messages_override,
            )
            if stage_a is None or not stage_a.allowed:
                return last_result

    def drain_runnable_queue(self, max_tasks: int = 50) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for _ in range(max_tasks):
            res = self.process_one_task()
            if res is None:
                break
            results.append(res)
            if res.get("status") == "blocked":
                # If blocked due to global quota/pricing/hold, stop spinning until next tick
                break
        return results
