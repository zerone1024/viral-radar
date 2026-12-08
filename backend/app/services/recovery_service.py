from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.core.clock import Clock
from app.db.sqlite import SQLiteCoordinator


def load_or_init_l1_ledger_in_conn(conn: sqlite3.Connection, shanghai_date: str) -> dict[str, Any]:
    key = f"l1_daily_ledger:{shanghai_date}"
    row = conn.execute("SELECT value_json FROM app_settings WHERE key = ?", (key,)).fetchone()
    if row:
        try:
            data = json.loads(row["value_json"])
            if isinstance(data, dict):
                data.setdefault("date", shanghai_date)
                data.setdefault("usage_contract_violated", False)
                data.setdefault("reconciliation_hold", False)
                data.setdefault("reconciled_gap_pico_usd", 0)
                data.setdefault("completed_count", 0)
                data.setdefault("completed_reservations", [])
                data.setdefault("calls", [])
                return data
        except Exception:
            pass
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


def run_startup_recovery(db: SQLiteCoordinator, clock: Clock) -> dict[str, int | bool]:
    """Atomic single-transaction startup recovery coordinator executed BEFORE Scheduler and Workers start:
    1. [P0-3] Detect backup_restore_guard.restored_unreconciled -> freeze today's paid L1 until next Shanghai 00:00
       (persisted on today's ledger so same-day restarts remain frozen, while next day automatically unfreezes);
    2. Convert all orphaned L1 `reserved` ledger calls across all dates into `unconfirmed_settled` (zero rollback)
       and recover interrupted L1 `processing` queue rows;
    3. Mark orphaned `scan_log.running` rows as `failed` to release scope deduplication locks;
    4. Dual-table recovery for `transcripts.processing` & `analysis_queue(task_type='transcript', status='processing')`,
       strictly preserving `source == 'manual'` transcripts.
    """
    summary: dict[str, int | bool] = {
        "restore_hold_activated": False,
        "l1_unconfirmed_settled": 0,
        "l1_queue_recovered": 0,
        "scans_recovered": 0,
        "transcripts_recovered": 0,
    }

    with db.write_transaction() as conn:
        now_iso = clock.now_shanghai_iso()
        today = clock.today_shanghai_str()

        # 1. [P0-3] Backup restore sentinel check -> freeze paid L1 for the entire current Shanghai day
        guard_row = conn.execute(
            "SELECT value_json FROM app_settings WHERE key = 'backup_restore_guard'"
        ).fetchone()
        if guard_row:
            try:
                guard = json.loads(guard_row["value_json"])
            except Exception:
                guard = {}
            if isinstance(guard, dict) and bool(guard.get("restored_unreconciled")):
                ledger = load_or_init_l1_ledger_in_conn(conn, today)
                ledger["reconciliation_hold"] = True
                ledger["restore_frozen_date"] = today
                save_l1_ledger_in_conn(conn, today, ledger, now_iso)

                # Consume the one-shot restore flag into frozen_shanghai_date so today stays frozen across restarts,
                # while tomorrow (a new Shanghai date) starts unheld automatically without manual intervention.
                guard["restored_unreconciled"] = False
                guard["frozen_shanghai_date"] = today
                conn.execute(
                    "UPDATE app_settings SET value_json = ?, updated_at = ? WHERE key = 'backup_restore_guard'",
                    (json.dumps(guard, ensure_ascii=False), now_iso),
                )
                summary["restore_hold_activated"] = True

        # 2a. Convert all orphaned `reserved` L1 ledger records across any date into `unconfirmed_settled`
        ledger_rows = conn.execute(
            "SELECT key, value_json FROM app_settings WHERE key LIKE 'l1_daily_ledger:%'"
        ).fetchall()
        for lrow in ledger_rows:
            date_part = str(lrow["key"]).split(":", 1)[1]
            try:
                ledger_data = json.loads(lrow["value_json"])
            except Exception:
                continue
            if not isinstance(ledger_data, dict):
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
            if changed:
                save_l1_ledger_in_conn(conn, date_part, ledger_data, now_iso)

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

        # Also recover any standalone `transcripts.status == 'processing'` without a processing queue row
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
