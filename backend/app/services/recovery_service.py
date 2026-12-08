from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.core.clock import Clock, format_shanghai_iso
from app.db.sqlite import SQLiteCoordinator


class LedgerCorruptedError(RuntimeError):
    """[P0-12] Raised when an existing `l1_daily_ledger:<YYYY-MM-DD>` record is unparseable or violates
    mandatory financial schema invariants. Callers must halt paid L1 and preserve the raw DB record untouched.
    """


def _is_non_neg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def validate_existing_l1_ledger_strict(raw_json: str, expected_date: str) -> dict[str, Any]:
    """Strictly validate an existing persisted L1 daily ledger JSON string ([P0-12])."""
    try:
        data = json.loads(raw_json)
    except Exception as exc:
        raise LedgerCorruptedError(f"ledger_invalid_json:{expected_date}") from exc

    if not isinstance(data, dict):
        raise LedgerCorruptedError(f"ledger_not_json_object:{expected_date}")

    required_keys = {
        "date",
        "usage_contract_violated",
        "reconciliation_hold",
        "reconciled_gap_pico_usd",
        "completed_count",
        "calls",
    }
    missing = required_keys - set(data.keys())
    if missing:
        raise LedgerCorruptedError(f"ledger_missing_required_fields:{sorted(missing)}")

    if data.get("date") != expected_date:
        raise LedgerCorruptedError(f"ledger_date_mismatch:{data.get('date')}!={expected_date}")
    if not isinstance(data.get("usage_contract_violated"), bool):
        raise LedgerCorruptedError("ledger_invalid_usage_contract_violated")
    if not isinstance(data.get("reconciliation_hold"), bool):
        raise LedgerCorruptedError("ledger_invalid_reconciliation_hold")
    if not _is_non_neg_int(data.get("reconciled_gap_pico_usd")):
        raise LedgerCorruptedError("ledger_invalid_reconciled_gap_pico_usd")
    if not _is_non_neg_int(data.get("completed_count")):
        raise LedgerCorruptedError("ledger_invalid_completed_count")

    calls = data.get("calls")
    if not isinstance(calls, list):
        raise LedgerCorruptedError("ledger_calls_not_list")

    for idx, call in enumerate(calls):
        if not isinstance(call, dict):
            raise LedgerCorruptedError(f"ledger_call_not_object:{idx}")
        res_id = call.get("reservation_id")
        if not isinstance(res_id, str) or not res_id.strip():
            raise LedgerCorruptedError(f"ledger_call_missing_reservation_id:{idx}")
        st = call.get("status")
        if st not in ("reserved", "settled", "unconfirmed_settled"):
            raise LedgerCorruptedError(f"ledger_call_invalid_status:{idx}:{st}")
        if not _is_non_neg_int(call.get("reserved_max_cost_pico_usd")):
            raise LedgerCorruptedError(f"ledger_call_invalid_reserved_pico:{idx}")
        if not _is_non_neg_int(call.get("settled_cost_pico_usd")):
            raise LedgerCorruptedError(f"ledger_call_invalid_settled_pico:{idx}")
        if st == "unconfirmed_settled" and int(call["settled_cost_pico_usd"]) < int(call["reserved_max_cost_pico_usd"]):
            raise LedgerCorruptedError(f"ledger_unconfirmed_settled_undercharged:{idx}")

    comp_res = data.get("completed_reservations")
    if comp_res is None:
        data["completed_reservations"] = []
    elif not isinstance(comp_res, list) or not all(isinstance(x, str) for x in comp_res):
        raise LedgerCorruptedError("ledger_invalid_completed_reservations")

    return data


def load_or_init_l1_ledger_in_conn(conn: sqlite3.Connection, shanghai_date: str) -> dict[str, Any]:
    """Load and strictly validate an existing daily ledger, or initialize a clean ledger ONLY when no row exists yet."""
    key = f"l1_daily_ledger:{shanghai_date}"
    row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return validate_existing_l1_ledger_strict(str(row["value_json"]), shanghai_date)

    return {
        "date": shanghai_date,
        "usage_contract_violated": False,
        "reconciliation_hold": False,
        "reconciled_gap_pico_usd": 0,
        "completed_count": 0,
        "completed_reservations": [],
        "calls": [],
    }


def save_l1_ledger_in_conn(conn: sqlite3.Connection, shanghai_date: str, ledger: dict[str, Any], now_iso: str) -> None:
    key = f"l1_daily_ledger:{shanghai_date}"
    conn.execute(
        "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (key, json.dumps(ledger, ensure_ascii=False), now_iso),
    )


def load_l1_completion_vouchers_in_conn(conn: sqlite3.Connection, completion_date: str) -> list[str]:
    """Load durably persisted L1 completion reservation IDs for `completion_date`, unioned with
    reconstructible `completed_lease_token` reservation IDs from `analysis_queue` ([R2-P0-05]).
    """
    out: list[str] = []
    seen: set[str] = set()

    key = f"l1_completion_vouchers:{completion_date}"
    row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        try:
            obj = json.loads(row["value_json"])
        except Exception:
            obj = None
        if isinstance(obj, dict) and isinstance(obj.get("reservation_ids"), list):
            for item in obj["reservation_ids"]:
                rid = str(item or "").strip()
                if rid and rid not in seen:
                    seen.add(rid)
                    out.append(rid)

    q_rows = conn.execute(
        "SELECT completed_lease_token FROM analysis_queue "
        "WHERE task_type = 'L1' AND status = 'completed' AND completed_date = ? "
        "  AND completed_lease_token IS NOT NULL "
        "ORDER BY id ASC",
        (completion_date,),
    ).fetchall()
    for qr in q_rows:
        rid = str(qr["completed_lease_token"] or "").strip()
        if rid and rid not in seen:
            seen.add(rid)
            out.append(rid)

    return out


def record_l1_completion_voucher_in_conn(
    conn: sqlite3.Connection,
    completion_date: str,
    reservation_id: str,
    now_iso: str,
) -> None:
    """Persist an independent completion voucher in `app_settings` so completion-day ledger corruption
    never loses completed task count across ledger recovery and replay ([R2-P0-05]).
    """
    rid = str(reservation_id or "").strip()
    if not rid:
        return
    existing = load_l1_completion_vouchers_in_conn(conn, completion_date)
    if rid not in existing:
        existing.append(rid)
    key = f"l1_completion_vouchers:{completion_date}"
    conn.execute(
        "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (
            key,
            json.dumps({"date": completion_date, "reservation_ids": existing}, ensure_ascii=False),
            now_iso,
        ),
    )


def count_completed_l1_queue_rows_in_conn(conn: sqlite3.Connection, completion_date: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM analysis_queue "
        "WHERE task_type = 'L1' AND status = 'completed' AND completed_date = ?",
        (completion_date,),
    ).fetchone()
    return int(row["cnt"]) if row else 0


def compute_effective_completed_count_readonly(
    conn: sqlite3.Connection,
    completion_date: str,
    ledger: dict[str, Any],
) -> int:
    """Compute true completed count for `completion_date` without mutating DB (accounts for pending vouchers & queue truth)."""
    done_set = {str(x) for x in (ledger.get("completed_reservations") or []) if str(x)}
    voucher_rids = load_l1_completion_vouchers_in_conn(conn, completion_date)
    unreconciled = sum(1 for rid in voucher_rids if rid not in done_set)
    sql_done = count_completed_l1_queue_rows_in_conn(conn, completion_date)
    return max(int(ledger.get("completed_count") or 0) + unreconciled, sql_done)


def reconcile_l1_completion_ledger_in_conn(
    conn: sqlite3.Connection,
    completion_date: str,
    ledger: dict[str, Any],
    now_iso: str,
    *,
    extra_reservation_ids: list[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Idempotently backfill any uncounted completion vouchers (and queue completed_date floor)
    onto a validated `completion_date` ledger ([R2-P0-05]).
    """
    done_list: list[str] = ledger.setdefault("completed_reservations", [])
    done_set = set(done_list)
    changed = False

    candidates = load_l1_completion_vouchers_in_conn(conn, completion_date)
    for extra in extra_reservation_ids or []:
        erid = str(extra or "").strip()
        if erid and erid not in candidates:
            candidates.append(erid)

    for rid in candidates:
        if rid not in done_set:
            done_list.append(rid)
            done_set.add(rid)
            ledger["completed_count"] = int(ledger.get("completed_count") or 0) + 1
            changed = True

    sql_done = count_completed_l1_queue_rows_in_conn(conn, completion_date)
    if int(ledger.get("completed_count") or 0) < sql_done:
        ledger["completed_count"] = sql_done
        changed = True

    if changed:
        save_l1_ledger_in_conn(conn, completion_date, ledger, now_iso)
    return ledger, changed


def run_startup_recovery(db: SQLiteCoordinator, clock: Clock) -> dict[str, int | bool]:
    """Atomic single-transaction startup recovery coordinator executed BEFORE Scheduler and Workers start."""
    summary: dict[str, int | bool] = {
        "restore_hold_activated": False,
        "corrupted_ledgers_detected": 0,
        "l1_unconfirmed_settled": 0,
        "l1_queue_recovered": 0,
        "scans_recovered": 0,
        "transcripts_recovered": 0,
    }

    with db.write_transaction() as conn:
        now_dt = clock.now_shanghai()
        now_iso = format_shanghai_iso(now_dt)
        today = now_dt.strftime("%Y-%m-%d")

        # 1. [P0-3] Backup restore sentinel check -> freeze paid L1 for the entire current Shanghai day
        guard_row = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'backup_restore_guard'"
        ).fetchone()
        if guard_row:
            try:
                guard = json.loads(guard_row["value_json"])
            except Exception:
                guard = {"corrupted_guard": True, "restored_unreconciled": True}
            if not isinstance(guard, dict):
                guard = {"corrupted_guard": True, "restored_unreconciled": True}
            if bool(guard.get("restored_unreconciled")):
                try:
                    ledger = load_or_init_l1_ledger_in_conn(conn, today)
                    ledger["reconciliation_hold"] = True
                    ledger["restore_frozen_date"] = today
                    save_l1_ledger_in_conn(conn, today, ledger, now_iso)
                except LedgerCorruptedError:
                    # [P0-12] Preserve corrupted ledger raw bytes untouched; Stage A will fail-closed on corruption!
                    summary["corrupted_ledgers_detected"] = int(summary["corrupted_ledgers_detected"]) + 1

                guard["restored_unreconciled"] = False
                guard["frozen_shanghai_date"] = today
                conn.execute(
                    "UPDATE app_settings SET value_json = ?, updated_at = ? WHERE key = 'backup_restore_guard'",
                    (json.dumps(guard, ensure_ascii=False), now_iso),
                )
                summary["restore_hold_activated"] = True

        # 2a. Convert all orphaned `reserved` L1 ledger records across any date into `unconfirmed_settled`
        #     and reconcile any pending completion vouchers onto valid ledgers ([R2-P0-05])
        ledger_rows = conn.execute(
            "SELECT key, value_json FROM app_settings WHERE key LIKE 'l1_daily_ledger:%'"
        ).fetchall()
        seen_ledger_dates: set[str] = set()
        for lrow in ledger_rows:
            date_part = str(lrow["key"]).split(":", 1)[1]
            seen_ledger_dates.add(date_part)
            try:
                ledger_data = validate_existing_l1_ledger_strict(str(lrow["value_json"]), date_part)
            except LedgerCorruptedError:
                # [P0-12] NEVER overwrite or reset a corrupted ledger row!
                summary["corrupted_ledgers_detected"] = int(summary["corrupted_ledgers_detected"]) + 1
                continue

            changed = False
            for call in ledger_data.get("calls", []):
                if call.get("status") == "reserved":
                    res_pico = int(call.get("reserved_max_cost_pico_usd") or 0)
                    call["status"] = "unconfirmed_settled"
                    call["settled_cost_pico_usd"] = res_pico
                    call["settled_cost_usd_exact"] = call.get("reserved_max_cost_usd_exact")
                    call["settled_at"] = now_iso
                    changed = True
                    summary["l1_unconfirmed_settled"] = int(summary["l1_unconfirmed_settled"]) + 1
            _, rec_changed = reconcile_l1_completion_ledger_in_conn(conn, date_part, ledger_data, now_iso)
            if changed and not rec_changed:
                save_l1_ledger_in_conn(conn, date_part, ledger_data, now_iso)

        voucher_rows = conn.execute(
            "SELECT key FROM app_settings WHERE key LIKE 'l1_completion_vouchers:%'"
        ).fetchall()
        for vrow in voucher_rows:
            v_date = str(vrow["key"]).split(":", 1)[1]
            if v_date in seen_ledger_dates:
                continue
            fresh_ledger = load_or_init_l1_ledger_in_conn(conn, v_date)
            reconcile_l1_completion_ledger_in_conn(conn, v_date, fresh_ledger, now_iso)

        # 2b. Recover interrupted L1 `processing` queue tasks
        l1_proc = conn.execute(
            "SELECT id, attempts, max_attempts, reserved_max_cost_pico_usd, settled_cost_pico_usd "
            "FROM analysis_queue WHERE task_type = 'L1' AND status = 'processing'"
        ).fetchall()
        for q in l1_proc:
            new_attempts = int(q["attempts"]) + 1
            max_att = int(q["max_attempts"] or 3)
            new_status = "pending" if new_attempts < max_att else "failed"
            new_settled = int(q["settled_cost_pico_usd"] or 0) + int(q["reserved_max_cost_pico_usd"] or 0)
            conn.execute(
                "UPDATE analysis_queue SET status = ?, attempts = ?, active_reservation_id = NULL, "
                "settled_cost_pico_usd = ?, last_error = 'interrupted_on_restart', updated_at = ? WHERE id = ?",
                (new_status, new_attempts, new_settled, now_iso, q["id"]),
            )
            summary["l1_queue_recovered"] = int(summary["l1_queue_recovered"]) + 1

        # 3. Release orphaned running scans
        cur_scans = conn.execute(
            "UPDATE scan_log SET status = 'failed', finished_at = ?, "
            "error_details_json = '[{\"error\":\"interrupted_on_restart\"}]' "
            "WHERE status = 'running'",
            (now_iso,),
        )
        summary["scans_recovered"] = cur_scans.rowcount if cur_scans.rowcount > 0 else 0

        # 4. Dual-table transcript recovery (preserving manual transcripts)
        tr_proc_queues = conn.execute(
            "SELECT id, work_id, attempts, max_attempts FROM analysis_queue "
            "WHERE task_type = 'transcript' AND status = 'processing'"
        ).fetchall()
        handled_work_ids: set[int] = set()
        for tq in tr_proc_queues:
            wid = int(tq["work_id"])
            handled_work_ids.add(wid)
            tr_row = conn.execute(
                "SELECT id, status, source FROM transcripts WHERE work_id = ?",
                (wid,),
            ).fetchone()
            if tr_row and tr_row["source"] == "manual":
                conn.execute(
                    "UPDATE transcripts SET status = 'completed', updated_at = ? WHERE id = ?",
                    (now_iso, tr_row["id"]),
                )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? WHERE id = ?",
                    (now_iso, tq["id"]),
                )
            else:
                new_attempts = int(tq["attempts"]) + 1
                max_att = int(tq["max_attempts"] or 3)
                if new_attempts < max_att:
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'pending', attempts = ?, "
                        "last_error = 'interrupted_on_restart', updated_at = ? WHERE id = ?",
                        (new_attempts, now_iso, tq["id"]),
                    )
                    if tr_row:
                        conn.execute(
                            "UPDATE transcripts SET status = 'pending', updated_at = ? WHERE id = ?",
                            (now_iso, tr_row["id"]),
                        )
                else:
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'failed', attempts = ?, "
                        "last_error = 'interrupted_on_restart', updated_at = ? WHERE id = ?",
                        (new_attempts, now_iso, tq["id"]),
                    )
                    if tr_row:
                        conn.execute(
                            "UPDATE transcripts SET status = 'failed', error_message = 'interrupted_on_restart', "
                            "updated_at = ? WHERE id = ?",
                            (now_iso, tr_row["id"]),
                        )
            summary["transcripts_recovered"] = int(summary["transcripts_recovered"]) + 1

        orphan_trs = conn.execute(
            "SELECT id, work_id, source FROM transcripts WHERE status = 'processing'"
        ).fetchall()
        for otr in orphan_trs:
            wid = int(otr["work_id"])
            if wid in handled_work_ids:
                continue
            if otr["source"] == "manual":
                conn.execute(
                    "UPDATE transcripts SET status = 'completed', updated_at = ? WHERE id = ?",
                    (now_iso, otr["id"]),
                )
            else:
                pending_q = conn.execute(
                    "SELECT id FROM analysis_queue WHERE work_id = ? AND task_type = 'transcript' AND status = 'pending'",
                    (wid,),
                ).fetchone()
                next_tr_status = "pending" if pending_q else "failed"
                conn.execute(
                    "UPDATE transcripts SET status = ?, error_message = CASE WHEN ? = 'failed' THEN 'interrupted_on_restart' ELSE error_message END, "
                    "updated_at = ? WHERE id = ?",
                    (next_tr_status, next_tr_status, now_iso, otr["id"]),
                )
            summary["transcripts_recovered"] = int(summary["transcripts_recovered"]) + 1

    return summary
