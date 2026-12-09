from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
import json
from typing import Any, Callable
import uuid

from app.analyzers.l1_mock import L1RawCallResponse, MockL1Analyzer, build_l1_messages
from app.analyzers.l1_openai import L1UpstreamError, OpenAICompatibleL1Client
from app.core.clock import Clock, format_shanghai_iso
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import (
    L1_APPROVED_MAX_OUTPUT_TOKENS,
    L1ResultSchema,
    MAX_COMPUTABLE_BUDGET_USD,
    MAX_COMPUTABLE_PRICE_USD,
    try_parse_6_field_l1_json,
)
from app.services.ingestion_service import enqueue_or_promote_manual_task_in_tx
from app.services.recovery_service import (
    LedgerCorruptedError,
    compute_effective_completed_count_readonly,
    load_l1_completion_vouchers_in_conn,
    load_or_init_l1_ledger_in_conn,
    reconcile_l1_completion_ledger_in_conn,
    record_l1_completion_voucher_in_conn,
    save_l1_ledger_in_conn,
)
from app.services.settings_service import SettingsService, load_system_config_in_conn

PICO_PER_USD = Decimal("1000000000000")  # 10^12 pico-USD = $1.00
CHATML_FRAME_OVERHEAD_TOKENS = 64
L1_MAX_OUTPUT_TOKENS = L1_APPROVED_MAX_OUTPUT_TOKENS


class PricingUnconfiguredError(RuntimeError):
    """Raised when active L1 target lacks confirmed valid finite positive pricing or exceeds approved token bounds."""


class RestoreHoldActiveError(RuntimeError):
    """Raised when paid L1 is frozen for the current Shanghai day after restoring from backup ([P0-3])."""


class QuotaExhaustedError(RuntimeError):
    """Raised when today's L1 dollar budget or daily completion count cap has been reached."""


def usd_to_pico_ceiling(val: str | int | float | Decimal, *, max_allowed: Decimal | None = None) -> int:
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError) as exc:
        raise PricingUnconfiguredError("invalid_decimal_usd_config") from exc
    if not d.is_finite() or d < 0:
        raise PricingUnconfiguredError("non_finite_or_negative_usd_config")
    if max_allowed is not None and d > max_allowed:
        raise PricingUnconfiguredError("usd_config_exceeds_computable_ceiling")
    with localcontext() as ctx:
        ctx.prec = 38
        return int((d * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))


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
    fp_ok = True
    if pricing_snap.get("target_fingerprint") and confirmed.get("target_fingerprint"):
        fp_ok = confirmed.get("target_fingerprint") == pricing_snap.get("target_fingerprint")
    return (
        bool(pricing_snap.get("base_url"))
        and bool(pricing_snap.get("model"))
        and confirmed.get("base_url") == pricing_snap.get("base_url")
        and fp_ok
        and confirmed.get("model") == pricing_snap.get("model")
        and confirmed.get("pricing_mode") == pricing_snap.get("pricing_mode")
    )


def compute_reserved_max_cost_pico(messages: list[dict[str, str]], pricing_snap: dict[str, Any]) -> int:
    """Compute strict worst-case upper bound in pico-USD.
    Enforces target pricing confirmation, finite positive prices, and approved production ceiling max_output_tokens <= 512 ([P1-03]).
    """
    if not is_pricing_confirmed_for_active_target(pricing_snap):
        raise PricingUnconfiguredError("l1_pricing_unconfigured")

    raw_max_out = pricing_snap.get("max_output_tokens")
    if raw_max_out is None:
        max_out_tokens = L1_MAX_OUTPUT_TOKENS
    else:
        if isinstance(raw_max_out, bool) or not isinstance(raw_max_out, int):
            raise PricingUnconfiguredError("l1_invalid_max_output_tokens")
        max_out_tokens = int(raw_max_out)
    if max_out_tokens < 1 or max_out_tokens > L1_MAX_OUTPUT_TOKENS:
        raise PricingUnconfiguredError("l1_max_output_tokens_exceeds_approved_512_ceiling")

    mode = pricing_snap.get("pricing_mode")
    if mode == "fixed":
        fixed = pricing_snap.get("fixed_call_cost_usd")
        if fixed is None or str(fixed).strip() == "":
            raise PricingUnconfiguredError("l1_pricing_unconfigured")
        pico = usd_to_pico_ceiling(fixed, max_allowed=MAX_COMPUTABLE_PRICE_USD)
        if pico <= 0:
            raise PricingUnconfiguredError("l1_pricing_unconfigured")
        return pico

    if mode == "token":
        p_in_raw = pricing_snap.get("price_in_per_1m")
        p_out_raw = pricing_snap.get("price_out_per_1m")
        if p_in_raw is None or p_out_raw is None or str(p_in_raw).strip() == "" or str(p_out_raw).strip() == "":
            raise PricingUnconfiguredError("l1_pricing_unconfigured")
        try:
            p_in = Decimal(str(p_in_raw))
            p_out = Decimal(str(p_out_raw))
        except (InvalidOperation, ValueError) as exc:
            raise PricingUnconfiguredError("l1_pricing_unconfigured") from exc
        if (
            not p_in.is_finite()
            or not p_out.is_finite()
            or p_in <= 0
            or p_out <= 0
            or p_in > MAX_COMPUTABLE_PRICE_USD
            or p_out > MAX_COMPUTABLE_PRICE_USD
        ):
            raise PricingUnconfiguredError("l1_pricing_unconfigured")

        max_in_tokens = (
            sum(len((m.get("content") or "").encode("utf-8")) for m in messages) + CHATML_FRAME_OVERHEAD_TOKENS
        )
        with localcontext() as ctx:
            ctx.prec = 38
            usd = (Decimal(max_in_tokens) * p_in + Decimal(max_out_tokens) * p_out) / Decimal(1_000_000)
            return int((usd * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))

    raise PricingUnconfiguredError("l1_pricing_unconfigured")


def compute_settled_cost_pico_for_call(
    call_rec: dict[str, Any],
    resp: L1RawCallResponse | None,
) -> tuple[int, bool]:
    """Compute exact settled pico-USD using the call's frozen pricing_snapshot."""
    reserved_pico = int(call_rec["reserved_max_cost_pico_usd"])
    snap = call_rec.get("pricing_snapshot") or {}
    mode = snap.get("pricing_mode")

    if mode == "fixed":
        return reserved_pico, False

    if resp is None or not resp.has_valid_usage or resp.prompt_tokens is None or resp.completion_tokens is None:
        return reserved_pico, False

    p_in = Decimal(str(snap["price_in_per_1m"]))
    p_out = Decimal(str(snap["price_out_per_1m"]))
    out_tokens = int(resp.completion_tokens) + int(resp.reasoning_tokens or 0)
    with localcontext() as ctx:
        ctx.prec = 38
        actual_usd = (Decimal(int(resp.prompt_tokens)) * p_in + Decimal(out_tokens) * p_out) / Decimal(1_000_000)
        actual_pico = int((actual_usd * PICO_PER_USD).to_integral_value(rounding=ROUND_CEILING))

    if actual_pico > reserved_pico:
        return actual_pico, True
    return actual_pico, False


def _unblock_previous_day_tasks_in_conn(conn, today: str, now_iso: str) -> int:
    cur = conn.execute(
        "UPDATE analysis_queue SET blocked_reason = NULL, blocked_date = NULL, updated_at = ? "
        "WHERE task_type = 'L1' AND status = 'pending' "
        "  AND blocked_reason IN ('l1_quota_exhausted', 'l1_restore_hold', 'l1_usage_contract_violated', 'l1_ledger_corrupted') "
        "  AND blocked_date IS NOT NULL AND blocked_date < ?",
        (now_iso, today),
    )
    return cur.rowcount if cur.rowcount > 0 else 0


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
    connection_base_url: str | None = None
    block_reason: str | None = None


class L1Service:
    """L1 fast review pipeline with write-ahead SQLite reservation, [P0-02] post-lock Shanghai clock snapshot,
    [P0-12] corrupted ledger fail-closed protection, [P0-3] restore-day hold, and [P1-1] cross-midnight idempotent settlement.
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
        conn_url = pricing_snap.get("_connection_base_url") or self._settings.resolve_effective_l1_connection_url()
        return OpenAICompatibleL1Client(
            api_key=self._config.effective_l1_api_key,
            base_url=str(conn_url),
        )

    def get_today_ledger_summary(self, date_override: str | None = None) -> dict[str, Any]:
        with self._db.read_connection() as conn:
            today = date_override or self._clock.today_shanghai_str()
            sys_cfg = load_system_config_in_conn(conn)
            in_flight = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue WHERE task_type = 'L1' AND status = 'processing'"
            ).fetchone()
            in_flight_cnt = int(in_flight["cnt"]) if in_flight else 0

            try:
                ledger = load_or_init_l1_ledger_in_conn(conn, today)
            except LedgerCorruptedError as exc:
                # [P0-12] Expose visible corruption alert without modifying raw DB record
                return {
                    "date": today,
                    "daily_budget_usd": str(sys_cfg["l1"]["daily_budget_usd"]),
                    "total_committed_usd": str(sys_cfg["l1"]["daily_budget_usd"]),
                    "local_calls_usd": "0.000000000000",
                    "reconciled_gap_usd": "0.000000000000",
                    "completed_count": int(sys_cfg["l1"]["daily_max_count"]),
                    "in_flight_count": in_flight_cnt,
                    "daily_max_count": int(sys_cfg["l1"]["daily_max_count"]),
                    "reconciliation_hold": False,
                    "usage_contract_violated": False,
                    "ledger_corrupted": True,
                    "ledger_error": self._redactor.redact_text(str(exc)),
                    "calls_count": 0,
                }

            total_pico = sum_total_committed_pico(ledger)
            eff_completed = compute_effective_completed_count_readonly(conn, today, ledger)
            return {
                "date": today,
                "daily_budget_usd": str(sys_cfg["l1"]["daily_budget_usd"]),
                "total_committed_usd": pico_to_exact_usd_str(total_pico),
                "local_calls_usd": pico_to_exact_usd_str(sum_local_calls_pico(ledger)),
                "reconciled_gap_usd": pico_to_exact_usd_str(int(ledger.get("reconciled_gap_pico_usd") or 0)),
                "completed_count": eff_completed,
                "in_flight_count": in_flight_cnt,
                "daily_max_count": int(sys_cfg["l1"]["daily_max_count"]),
                "reconciliation_hold": bool(ledger.get("reconciliation_hold")),
                "usage_contract_violated": bool(ledger.get("usage_contract_violated")),
                "ledger_corrupted": False,
                "ledger_error": None,
                "calls_count": len(ledger.get("calls", [])),
            }

    def unblock_new_day_tasks(self) -> int:
        with self._db.write_transaction() as conn:
            now_dt = self._clock.now_shanghai()
            return _unblock_previous_day_tasks_in_conn(
                conn,
                now_dt.strftime("%Y-%m-%d"),
                format_shanghai_iso(now_dt),
            )

    def trigger_manual_l1(self, work_id: int) -> dict[str, Any]:
        """Manual L1 trigger/rerun from Work Detail (samples Shanghai clock strictly AFTER acquiring write lock)."""
        with self._db.write_transaction() as conn:
            now_dt = self._clock.now_shanghai()
            now_iso = format_shanghai_iso(now_dt)
            today = now_dt.strftime("%Y-%m-%d")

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
                now_iso_override=now_iso,
            )
            queue_id = int(qinfo["queue_id"])

            sys_cfg = load_system_config_in_conn(conn)
            driver = self._config.effective_l1_driver()
            is_paid = driver == "openai"

            try:
                ledger = load_or_init_l1_ledger_in_conn(conn, today)
                ledger, _ = reconcile_l1_completion_ledger_in_conn(conn, today, ledger, now_iso)
            except LedgerCorruptedError:
                if is_paid:
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_ledger_corrupted', blocked_date = ?, updated_at = ? WHERE id = ?",
                        (today, now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_ledger_corrupted", "http_status": 503}
                return {"queue_id": queue_id, "status": qinfo["status"], "enqueue_source": "manual", "http_status": 200}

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
                    budget_pico = usd_to_pico_ceiling(
                        sys_cfg["l1"]["daily_budget_usd"], max_allowed=MAX_COMPUTABLE_BUDGET_USD
                    )
                except PricingUnconfiguredError as exc:
                    reason = str(exc) or "l1_pricing_unconfigured"
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_pricing_unconfigured', blocked_date = ?, last_error = ?, updated_at = ? WHERE id = ?",
                        (today, self._redactor.redact_text(reason), now_iso, queue_id),
                    )
                    return {"queue_id": queue_id, "blocked": "l1_pricing_unconfigured", "detail_code": reason, "http_status": 503}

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
        """Stage A ([P0-02], [P0-12], [P1-03]):
        Acquires write transaction FIRST, then samples `now_dt` inside the lock so waiting on the lock across
        Shanghai midnight always evaluates and records against the true post-lock Shanghai date.
        """
        with self._db.write_transaction() as conn:
            now_dt = self._clock.now_shanghai()
            now_iso = format_shanghai_iso(now_dt)
            today = now_dt.strftime("%Y-%m-%d")

            _unblock_previous_day_tasks_in_conn(conn, today, now_iso)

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
            daily_max_count = int(sys_cfg["l1"]["daily_max_count"])
            driver = self._config.effective_l1_driver()
            is_paid = driver == "openai"

            in_flight_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue "
                "WHERE task_type = 'L1' AND status = 'processing' AND active_reservation_id IS NOT NULL"
            ).fetchone()
            in_flight_cnt = int(in_flight_row["cnt"]) if in_flight_row else 0

            try:
                ledger = load_or_init_l1_ledger_in_conn(conn, today)
                ledger, _ = reconcile_l1_completion_ledger_in_conn(conn, today, ledger, now_iso)
            except LedgerCorruptedError as exc:
                # [P0-12] Corrupted existing ledger -> fail closed, ZERO external paid requests, preserve raw ledger row!
                if is_paid:
                    conn.execute(
                        "UPDATE analysis_queue SET blocked_reason = 'l1_ledger_corrupted', blocked_date = ?, "
                        "last_error = ?, updated_at = ? WHERE id = ?",
                        (today, self._redactor.redact_text(str(exc)), now_iso, queue_id),
                    )
                    return StageAResult(
                        allowed=False,
                        is_paid=True,
                        queue_id=queue_id,
                        work_id=work_id,
                        block_reason="l1_ledger_corrupted",
                    )
                # In pure zero-cost mock mode, inspect completed count from queue table without overwriting corrupted ledger
                mock_done_today = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM analysis_queue WHERE task_type = 'L1' AND status = 'completed' AND completed_date = ?",
                    (today,),
                ).fetchone()["cnt"]
                if int(mock_done_today) + in_flight_cnt >= daily_max_count:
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

            if not is_paid:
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
            if bool(ledger.get("reconciliation_hold")):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_restore_hold', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_restore_hold")

            if bool(ledger.get("usage_contract_violated")):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_usage_contract_violated', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_usage_contract_violated")

            pricing_snap = self._settings.resolve_effective_l1_pricing_snapshot(sys_cfg)
            conn_base_url = self._settings.resolve_effective_l1_connection_url(sys_cfg)
            try:
                reserved_pico = compute_reserved_max_cost_pico(messages, pricing_snap)
                budget_pico = usd_to_pico_ceiling(
                    sys_cfg["l1"]["daily_budget_usd"], max_allowed=MAX_COMPUTABLE_BUDGET_USD
                )
            except PricingUnconfiguredError as exc:
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_pricing_unconfigured', blocked_date = ?, "
                    "last_error = ?, updated_at = ? WHERE id = ?",
                    (today, self._redactor.redact_text(str(exc)), now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_pricing_unconfigured")

            committed_pico = sum_total_committed_pico(ledger)
            if (int(ledger.get("completed_count") or 0) + in_flight_cnt >= daily_max_count) or (
                committed_pico + reserved_pico > budget_pico
            ):
                conn.execute(
                    "UPDATE analysis_queue SET blocked_reason = 'l1_quota_exhausted', blocked_date = ?, updated_at = ? WHERE id = ?",
                    (today, now_iso, queue_id),
                )
                return StageAResult(allowed=False, is_paid=True, queue_id=queue_id, work_id=work_id, block_reason="l1_quota_exhausted")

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
                connection_base_url=conn_base_url,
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
        """Stage C ([P0-02], [P1-1]):
        Acquires write transaction FIRST, then samples `now_dt` & `completion_date` inside the lock:
        - Monetary cost ALWAYS settles onto `reservation_date` ledger (idempotent per `(reservation_date, reservation_id)`);
        - Successful `completed_count` ALWAYS settles onto post-lock `completion_date` ledger (idempotent once).
        """
        parsed_l1: L1ResultSchema | None = None
        validation_err: str | None = call_error
        if raw_response is not None and validation_err is None:
            try:
                parsed_l1 = try_parse_6_field_l1_json(raw_response.raw_content)
            except Exception as exc:
                validation_err = f"l1_schema_invalid:{exc}"

        redacted_err = self._redactor.redact_text(validation_err) if validation_err else None

        with self._db.write_transaction() as conn:
            now_dt = self._clock.now_shanghai()
            now_iso = format_shanghai_iso(now_dt)
            completion_date = now_dt.strftime("%Y-%m-%d")

            res_ledger: dict[str, Any] | None = None
            settled_pico = 0
            contract_violated = False

            qrow = conn.execute(
                "SELECT * FROM analysis_queue WHERE id = ? AND active_reservation_id = ? AND reservation_date = ?",
                (queue_id, reservation_id, reservation_date),
            ).fetchone()

            if is_paid:
                res_ledger = load_or_init_l1_ledger_in_conn(conn, reservation_date)
                target_call: dict[str, Any] | None = None
                for c in res_ledger["calls"]:
                    if c.get("reservation_id") == reservation_id:
                        target_call = c
                        break
                if target_call is None:
                    return {"status": "reservation_not_found", "duplicate": True}

                if target_call.get("status") != "reserved":
                    # [R2-P0-05] & [R3-P0-03]: Monetary settlement is idempotently deduplicated, AND completion
                    # count backfill ONLY runs for the exact `reservation_id` that actually succeeded (never for
                    # a failed/orphaned attempt whose queue row later completed under a different retry reservation).
                    prev_comp_date = str(target_call.get("completion_date") or "").strip()
                    raw_flag = target_call.get("completion_succeeded")
                    if raw_flag is False or target_call.get("status") == "unconfirmed_settled":
                        prev_succeeded = False
                    elif raw_flag is True:
                        prev_succeeded = True
                    else:
                        prev_succeeded = False
                        q_existing = conn.execute(
                            "SELECT status, attempts, completed_date, completed_lease_token FROM analysis_queue WHERE id = ?",
                            (queue_id,),
                        ).fetchone()
                        cand_date = prev_comp_date or (
                            str(q_existing["completed_date"])
                            if (q_existing and q_existing["completed_date"])
                            else ""
                        )
                        if cand_date and reservation_id in load_l1_completion_vouchers_in_conn(conn, cand_date):
                            prev_succeeded = True
                            prev_comp_date = cand_date
                        elif q_existing and q_existing["status"] == "completed" and cand_date:
                            q_tok = str(q_existing["completed_lease_token"] or "").strip()
                            if q_tok:
                                if q_tok == reservation_id:
                                    prev_succeeded = True
                                    prev_comp_date = cand_date
                            elif bool(target_call.get("completion_date")) and int(q_existing["attempts"] or 0) == int(
                                target_call.get("attempt_no") or -1
                            ):
                                prev_succeeded = True
                                prev_comp_date = cand_date

                    reconciled_on_replay = False
                    if prev_succeeded and prev_comp_date:
                        record_l1_completion_voucher_in_conn(conn, prev_comp_date, reservation_id, now_iso)
                        try:
                            comp_ledger_replay = (
                                res_ledger
                                if prev_comp_date == reservation_date
                                else load_or_init_l1_ledger_in_conn(conn, prev_comp_date)
                            )
                            _, reconciled_on_replay = reconcile_l1_completion_ledger_in_conn(
                                conn,
                                prev_comp_date,
                                comp_ledger_replay,
                                now_iso,
                                extra_reservation_ids=[reservation_id],
                            )
                        except LedgerCorruptedError:
                            # Still corrupted: preserve raw bytes untouched
                            pass

                    return {
                        "status": target_call.get("status"),
                        "duplicate": True,
                        "settled_cost_pico_usd": int(target_call.get("settled_cost_pico_usd") or 0),
                        "reconciled_completion_count": reconciled_on_replay,
                    }

                will_complete = bool(qrow is not None and parsed_l1 is not None and raw_response is not None)
                settled_pico, contract_violated = compute_settled_cost_pico_for_call(target_call, raw_response)
                target_call["status"] = "settled"
                target_call["settled_cost_pico_usd"] = settled_pico
                target_call["settled_cost_usd_exact"] = pico_to_exact_usd_str(settled_pico)
                target_call["prompt_tokens"] = raw_response.prompt_tokens if raw_response else None
                target_call["completion_tokens"] = raw_response.completion_tokens if raw_response else None
                target_call["settled_at"] = now_iso
                target_call["completion_date"] = completion_date if will_complete else None
                target_call["completion_succeeded"] = will_complete
                if contract_violated:
                    res_ledger["usage_contract_violated"] = True

                save_l1_ledger_in_conn(conn, reservation_date, res_ledger, now_iso)

            if not qrow:
                reconciled_on_replay = False
                q_done = conn.execute(
                    "SELECT status, completed_date, completed_lease_token FROM analysis_queue WHERE id = ?",
                    (queue_id,),
                ).fetchone()
                if (
                    q_done
                    and q_done["status"] == "completed"
                    and q_done["completed_date"]
                    and str(q_done["completed_lease_token"] or "").strip() == str(reservation_id).strip()
                ):
                    c_date = str(q_done["completed_date"])
                    record_l1_completion_voucher_in_conn(conn, c_date, reservation_id, now_iso)
                    try:
                        comp_ledger_replay = (
                            res_ledger
                            if (res_ledger is not None and c_date == reservation_date)
                            else load_or_init_l1_ledger_in_conn(conn, c_date)
                        )
                        _, reconciled_on_replay = reconcile_l1_completion_ledger_in_conn(
                            conn,
                            c_date,
                            comp_ledger_replay,
                            now_iso,
                            extra_reservation_ids=[reservation_id],
                        )
                    except LedgerCorruptedError:
                        pass
                return {
                    "status": "already_transitioned",
                    "duplicate": True,
                    "settled_cost_pico_usd": settled_pico,
                    "reconciled_completion_count": reconciled_on_replay,
                }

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
                    "active_reservation_id = NULL, completed_lease_token = ?, settled_cost_pico_usd = ?, "
                    "completed_analysis_id = ?, completed_date = ?, last_error = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (
                        new_attempts,
                        reservation_id,
                        total_task_settled_pico,
                        analysis_id,
                        completion_date,
                        now_iso,
                        queue_id,
                    ),
                )

                # [R2-P0-05]: Persist durable completion voucher BEFORE touching completion_date ledger
                record_l1_completion_voucher_in_conn(conn, completion_date, reservation_id, now_iso)

                completion_ledger_corrupted = False
                try:
                    comp_ledger = (
                        res_ledger
                        if (res_ledger is not None and completion_date == reservation_date)
                        else load_or_init_l1_ledger_in_conn(conn, completion_date)
                    )
                    reconcile_l1_completion_ledger_in_conn(
                        conn,
                        completion_date,
                        comp_ledger,
                        now_iso,
                        extra_reservation_ids=[reservation_id],
                    )
                except LedgerCorruptedError:
                    # Preserve corrupted completion-day ledger raw bytes without overwriting
                    completion_ledger_corrupted = True

                return {
                    "status": "completed",
                    "duplicate": False,
                    "queue_id": queue_id,
                    "analysis_id": analysis_id,
                    "settled_cost_pico_usd": settled_pico,
                    "completion_date": completion_date,
                    "completion_ledger_corrupted": completion_ledger_corrupted,
                    "attempts": new_attempts,
                }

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
                    snap = dict(stage_a.pricing_snapshot or {})
                    if stage_a.connection_base_url:
                        snap["_connection_base_url"] = stage_a.connection_base_url
                    client = self._live_client_factory(snap)
                    max_out = min(
                        L1_MAX_OUTPUT_TOKENS,
                        max(1, int(snap.get("max_output_tokens") or L1_MAX_OUTPUT_TOKENS)),
                    )
                    raw_resp = client.complete(
                        stage_a.messages or [],
                        model=str(snap["model"]),
                        max_output_tokens=max_out,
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

            if last_result.get("status") != "pending":
                return last_result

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
                break
        return results
