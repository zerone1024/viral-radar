from __future__ import annotations

from datetime import timedelta
import json
import sqlite3
from typing import Any
import uuid

from app.core.clock import Clock, format_shanghai_iso
from app.core.redaction import SecretRedactor
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import L2FailPayload, L2SubmitPayload
from app.services.ingestion_service import enqueue_or_promote_manual_task_in_tx
from app.services.settings_service import load_system_config_in_conn
from app.services.sop_service import create_sop_in_tx

TERMINAL_TRANSCRIPT_STATUSES = frozenset({"completed", "not_applicable", "skipped_unconfigured", "failed"})


class LeaseConflictError(RuntimeError):
    """Raised (HTTP 409) when lease_token mismatches, task is not processing, or lease has expired in real time."""


class L2Service:
    """Bearer-authenticated L2 Worker API service:
    - Evidence convergence check (waits for active L1/transcript; allows all terminal / quota-blocked states & `'none'`);
    - Atomic daily claim cap (completed today + currently unexpired processing leases);
    - Real-time `now <= lease_expires_at` enforcement on `submit` & `fail` (even when reaper is paused!);
    - Idempotent replay `200 OK` on `completed` task with matching `completed_lease_token` (even past original expiry).
    """

    def __init__(self, db: SQLiteCoordinator, clock: Clock, redactor: SecretRedactor) -> None:
        self._db = db
        self._clock = clock
        self._redactor = redactor

    def enqueue_manual_l2(self, work_id: int) -> dict[str, Any]:
        with self._db.write_transaction() as conn:
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                raise KeyError(f"work_not_found:{work_id}")
            return enqueue_or_promote_manual_task_in_tx(
                conn,
                self._clock,
                work_id=work_id,
                task_type="L2",
                priority_grade=str(wrow["grade"]),
                work_create_time=int(wrow["create_time"]),
            )

    def reap_expired_leases(self) -> int:
        """Background reaper: revert expired `processing` L2 tasks to `pending` (if attempts < max_attempts) or `failed`."""
        now_iso = self._clock.now_shanghai_iso()
        with self._db.write_transaction() as conn:
            expired = conn.execute(
                "SELECT id, attempts, max_attempts FROM analysis_queue "
                "WHERE task_type = 'L2' AND status = 'processing' "
                "  AND lease_expires_at IS NOT NULL AND ? > lease_expires_at",
                (now_iso,),
            ).fetchall()
            for row in expired:
                new_att = int(row["attempts"]) + 1
                max_att = int(row["max_attempts"] or 3)
                next_status = "pending" if new_att < max_att else "failed"
                conn.execute(
                    "UPDATE analysis_queue SET status = ?, attempts = ?, "
                    "claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL, "
                    "last_error = 'lease_expired_reaped', updated_at = ? WHERE id = ?",
                    (next_status, new_att, now_iso, row["id"]),
                )
            return len(expired)

    def _check_work_l2_convergence(
        self,
        conn: sqlite3.Connection,
        work_id: int,
        today: str,
    ) -> tuple[bool, str, dict[str, Any] | None, str, dict[str, Any] | None]:
        """Check whether upstream L1 and Transcript for `work_id` have converged to non-running states.
        Returns (is_ready, l1_status, l1_obj, transcript_status, transcript_obj).
        """
        # 1) Check L1 state
        l1_analysis_row = conn.execute(
            "SELECT * FROM analyses WHERE work_id = ? AND level = 'L1'",
            (work_id,),
        ).fetchone()
        l1_active_q = conn.execute(
            "SELECT status, blocked_reason, blocked_date FROM analysis_queue "
            "WHERE work_id = ? AND task_type = 'L1' AND status IN ('pending', 'processing') "
            "ORDER BY id DESC LIMIT 1",
            (work_id,),
        ).fetchone()

        l1_obj: dict[str, Any] | None = None
        l1_status = "none"

        if l1_active_q is not None:
            q_st = str(l1_active_q["status"])
            b_reason = l1_active_q["blocked_reason"]
            b_date = l1_active_q["blocked_date"]
            if q_st == "processing":
                return False, "processing", None, "none", None
            # Pending L1: only release L2 if L1 is blocked for today (quota exhausted / pricing unconfigured / restore hold)
            if b_reason == "l1_pricing_unconfigured":
                l1_status = "pricing_unconfigured"
            elif b_reason in ("l1_quota_exhausted", "l1_restore_hold", "l1_usage_contract_violated") and b_date == today:
                l1_status = "quota_exhausted" if b_reason == "l1_quota_exhausted" else str(b_reason)
            else:
                return False, "pending", None, "none", None
        elif l1_analysis_row is not None:
            l1_status = "completed"
            try:
                l1_obj = json.loads(l1_analysis_row["result_json"])
            except Exception:
                l1_obj = None
        else:
            last_l1_q = conn.execute(
                "SELECT status FROM analysis_queue WHERE work_id = ? AND task_type = 'L1' ORDER BY id DESC LIMIT 1",
                (work_id,),
            ).fetchone()
            l1_status = "failed" if (last_l1_q and last_l1_q["status"] == "failed") else "none"

        # 2) Check Transcript state
        tr_row = conn.execute("SELECT * FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
        tr_active_q = conn.execute(
            "SELECT status FROM analysis_queue "
            "WHERE work_id = ? AND task_type = 'transcript' AND status IN ('pending', 'processing') LIMIT 1",
            (work_id,),
        ).fetchone()

        if tr_row is None:
            if tr_active_q is not None:
                return False, l1_status, l1_obj, str(tr_active_q["status"]), None
            return True, l1_status, l1_obj, "none", None

        tr_st = str(tr_row["status"])
        if tr_st in ("pending", "processing") or (tr_active_q is not None and tr_row["source"] != "manual"):
            return False, l1_status, l1_obj, tr_st, None

        if tr_st not in TERMINAL_TRANSCRIPT_STATUSES:
            return False, l1_status, l1_obj, tr_st, None

        tr_obj: dict[str, Any] | None = None
        if tr_st == "completed" and tr_row["content"] is not None:
            tr_obj = {
                "content": str(tr_row["content"]),
                "source": str(tr_row["source"]),
                "language": str(tr_row["language"]),
            }

        return True, l1_status, l1_obj, tr_st, tr_obj

    def claim_tasks(self, worker_id: str, limit: int = 1) -> dict[str, Any]:
        now_dt = self._clock.now_shanghai()
        now_iso = format_shanghai_iso(now_dt)
        today = self._clock.today_shanghai_str()

        with self._db.write_transaction() as conn:
            sys_cfg = load_system_config_in_conn(conn)
            daily_max = int(sys_cfg["l2"]["daily_max_count"])
            lease_minutes = int(sys_cfg["l2"]["lease_minutes"])

            # Count today's completed L2 tasks + currently unexpired processing L2 leases
            # Note: expired leases (`now_iso > lease_expires_at`) do NOT occupy today's quota even if reaper hasn't run!
            completed_today_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue "
                "WHERE task_type = 'L2' AND status = 'completed' AND completed_date = ?",
                (today,),
            ).fetchone()
            active_leases_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM analysis_queue "
                "WHERE task_type = 'L2' AND status = 'processing' "
                "  AND lease_expires_at IS NOT NULL AND ? <= lease_expires_at",
                (now_iso,),
            ).fetchone()
            used_quota = int(completed_today_row["cnt"]) + int(active_leases_row["cnt"])
            remaining_quota = max(0, daily_max - used_quota)

            if remaining_quota <= 0:
                return {"tasks": [], "reason": "daily_quota_reached", "remaining_quota": 0}

            # Also allow reclaiming expired `processing` tasks inline if reaper was paused (respecting max_attempts)!
            expired_rows = conn.execute(
                "SELECT id, attempts, max_attempts FROM analysis_queue "
                "WHERE task_type = 'L2' AND status = 'processing' "
                "  AND lease_expires_at IS NOT NULL AND ? > lease_expires_at",
                (now_iso,),
            ).fetchall()
            for er in expired_rows:
                new_att = int(er["attempts"]) + 1
                max_att = int(er["max_attempts"] or 3)
                if new_att >= max_att:
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'failed', attempts = ?, "
                        "claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL, "
                        "last_error = 'lease_expired', updated_at = ? WHERE id = ?",
                        (new_att, now_iso, er["id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE analysis_queue SET status = 'pending', attempts = ?, "
                        "claimed_by = NULL, lease_token = NULL, lease_expires_at = NULL, "
                        "last_error = 'lease_expired', updated_at = ? WHERE id = ?",
                        (new_att, now_iso, er["id"]),
                    )

            max_to_claim = min(int(limit), remaining_quota)
            candidates = conn.execute(
                "SELECT aq.*, COALESCE(CASE WHEN tr.status = 'completed' THEN 1 ELSE 0 END, 0) AS has_transcript "
                "FROM analysis_queue aq "
                "LEFT JOIN transcripts tr ON tr.work_id = aq.work_id "
                "WHERE aq.task_type = 'L2' AND aq.status = 'pending' "
                "ORDER BY aq.priority_rank DESC, has_transcript DESC, aq.work_create_time DESC, aq.id ASC"
            ).fetchall()

            claimed_tasks: list[dict[str, Any]] = []
            expires_iso = format_shanghai_iso(now_dt + timedelta(minutes=lease_minutes))

            for cand in candidates:
                if len(claimed_tasks) >= max_to_claim:
                    break
                qid = int(cand["id"])
                wid = int(cand["work_id"])
                wrow = conn.execute("SELECT * FROM works WHERE id = ?", (wid,)).fetchone()
                if not wrow:
                    continue

                ready, l1_st, l1_obj, tr_st, tr_obj = self._check_work_l2_convergence(conn, wid, today)
                if not ready:
                    continue

                new_token = str(uuid.uuid4())
                conn.execute(
                    "UPDATE analysis_queue SET status = 'processing', claimed_by = ?, "
                    "lease_token = ?, lease_expires_at = ?, updated_at = ? WHERE id = ?",
                    (worker_id, new_token, expires_iso, now_iso, qid),
                )

                frozen_sample = None
                if wrow["frozen_sample_json"]:
                    try:
                        frozen_sample = json.loads(wrow["frozen_sample_json"])
                    except Exception:
                        frozen_sample = None

                claimed_tasks.append(
                    {
                        "queue_id": qid,
                        "lease_token": new_token,
                        "lease_expires_at": expires_iso,
                        "work": {
                            "id": wid,
                            "is_demo": bool(wrow["is_demo"]),
                            "platform": wrow["platform"],
                            "platform_work_id": wrow["platform_work_id"],
                            "author_name": wrow["author_name_snapshot"],
                            "title": wrow["title"],
                            "content_type": wrow["content_type"],
                            "create_time": wrow["create_time"],
                            "work_url": wrow["work_url"],
                            "likes": wrow["likes"],
                            "comments": wrow["comments"],
                            "collects": wrow["collects"],
                            "shares": wrow["shares"],
                            "views": wrow["views"],
                            "metric_name": wrow["metric_name"],
                            "r_value": wrow["r_value"],
                            "m_value": wrow["m_value"],
                            "grade": wrow["grade"],
                        },
                        "frozen_snapshot": {
                            "is_frozen": bool(wrow["is_frozen"]),
                            "frozen_metric_name": wrow["frozen_metric_name"],
                            "frozen_baseline": wrow["frozen_baseline"],
                            "frozen_followers": wrow["frozen_followers"],
                            "frozen_tier": wrow["frozen_tier"],
                            "frozen_m_base": wrow["frozen_m_base"],
                            "scored_at": wrow["scored_at"],
                            "sample": frozen_sample,
                        },
                        "l1_status": l1_st,
                        "l1_analysis": l1_obj,
                        "transcript_status": tr_st,
                        "transcript": tr_obj,
                    }
                )

            return {
                "tasks": claimed_tasks,
                "reason": None if claimed_tasks else "no_converged_tasks_ready",
                "remaining_quota": max(0, remaining_quota - len(claimed_tasks)),
            }

    def submit_result(self, queue_id: int, payload: L2SubmitPayload) -> dict[str, Any]:
        now_iso = self._clock.now_shanghai_iso()
        today = self._clock.today_shanghai_str()

        with self._db.write_transaction() as conn:
            qrow = conn.execute(
                "SELECT * FROM analysis_queue WHERE id = ? AND task_type = 'L2'",
                (queue_id,),
            ).fetchone()
            if not qrow:
                raise KeyError(f"l2_queue_task_not_found:{queue_id}")

            # 1) Priority 1: Idempotent replay check on already-completed task with matching completed_lease_token
            if qrow["status"] == "completed" and qrow["completed_lease_token"] == payload.lease_token:
                return {
                    "queue_id": queue_id,
                    "status": "completed",
                    "analysis_id": qrow["completed_analysis_id"],
                    "sop_id": qrow["completed_sop_id"],
                    "idempotent_replay": True,
                }

            # 2) Real-time lease state, token match, and `now <= lease_expires_at` enforcement (NEVER relies on reaper!)
            if qrow["status"] != "processing":
                raise LeaseConflictError(f"stale_lease_status:{qrow['status']}")
            if qrow["lease_token"] != payload.lease_token:
                raise LeaseConflictError("lease_token_mismatch")
            if not qrow["lease_expires_at"] or now_iso > str(qrow["lease_expires_at"]):
                raise LeaseConflictError("lease_expired")

            # 3) First valid submission -> persist L2 analysis & optional single SOP atomically
            work_id = int(qrow["work_id"])
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                raise KeyError(f"work_not_found:{work_id}")

            l2_doc = {
                "hook": payload.hook,
                "structure": payload.structure,
                "triggers": payload.triggers,
                "replicable_elements": payload.replicable_elements,
                "non_replicable_context": payload.non_replicable_context,
                "verdict_summary": payload.verdict_summary,
            }
            eff_life = payload.life
            if eff_life is None:
                l1_row = conn.execute(
                    "SELECT life FROM analyses WHERE work_id = ? AND level = 'L1'",
                    (work_id,),
                ).fetchone()
                eff_life = str(l1_row["life"]) if (l1_row and l1_row["life"] in ("时效", "长青")) else "长青"

            conn.execute(
                "INSERT INTO analyses("
                "work_id, level, result_json, life, confidence, model_name, source, "
                "prompt_tokens, completion_tokens, cost_usd, created_at, updated_at"
                ") VALUES (?, 'L2', ?, ?, ?, ?, 'worker', 0, 0, 0.0, ?, ?) "
                "ON CONFLICT(work_id, level) DO UPDATE SET "
                "    result_json = excluded.result_json, "
                "    life = excluded.life, "
                "    confidence = excluded.confidence, "
                "    model_name = excluded.model_name, "
                "    source = 'worker', "
                "    updated_at = excluded.updated_at",
                (
                    work_id,
                    json.dumps(l2_doc, ensure_ascii=False),
                    eff_life,
                    payload.confidence,
                    payload.model_name or "external-l2-worker",
                    now_iso,
                    now_iso,
                ),
            )
            arow = conn.execute(
                "SELECT id FROM analyses WHERE work_id = ? AND level = 'L2'",
                (work_id,),
            ).fetchone()
            analysis_id = int(arow["id"])

            sop_id: int | None = None
            if payload.auto_create_sop and payload.suggested_sop is not None:
                sug = payload.suggested_sop
                sop_row = create_sop_in_tx(
                    conn,
                    now_iso,
                    is_demo=int(wrow["is_demo"]),
                    title=sug.title,
                    category=sug.category,
                    platforms=list(sug.platforms) or [str(wrow["platform"])],
                    life=sug.life,
                    hook_formula=sug.hook_formula or payload.hook,
                    structure_template=sug.structure_template or payload.structure,
                    triggers=sug.triggers,
                    checklist=sug.checklist,
                    anti_patterns=sug.anti_patterns or payload.non_replicable_context,
                    notes=sug.notes,
                    primary_work_id=work_id,
                    source_analysis_id=analysis_id,
                    mark_work_protected=(int(wrow["is_demo"]) == 0),
                )
                sop_id = int(sop_row["id"])

            new_attempts = int(qrow["attempts"]) + 1
            conn.execute(
                "UPDATE analysis_queue SET "
                "    status = 'completed', "
                "    attempts = ?, "
                "    completed_lease_token = ?, "
                "    completed_analysis_id = ?, "
                "    completed_sop_id = ?, "
                "    completed_date = ?, "
                "    last_error = NULL, "
                "    updated_at = ? "
                "WHERE id = ?",
                (new_attempts, payload.lease_token, analysis_id, sop_id, today, now_iso, queue_id),
            )

            return {
                "queue_id": queue_id,
                "status": "completed",
                "analysis_id": analysis_id,
                "sop_id": sop_id,
                "idempotent_replay": False,
            }

    def report_failure(self, queue_id: int, payload: L2FailPayload) -> dict[str, Any]:
        now_iso = self._clock.now_shanghai_iso()
        redacted_err = self._redactor.redact_text(payload.error_message)

        with self._db.write_transaction() as conn:
            qrow = conn.execute(
                "SELECT * FROM analysis_queue WHERE id = ? AND task_type = 'L2'",
                (queue_id,),
            ).fetchone()
            if not qrow:
                raise KeyError(f"l2_queue_task_not_found:{queue_id}")

            if qrow["status"] != "processing":
                raise LeaseConflictError(f"stale_lease_status:{qrow['status']}")
            if qrow["lease_token"] != payload.lease_token:
                raise LeaseConflictError("lease_token_mismatch")
            if not qrow["lease_expires_at"] or now_iso > str(qrow["lease_expires_at"]):
                raise LeaseConflictError("lease_expired")

            new_attempts = int(qrow["attempts"]) + 1
            max_att = int(qrow["max_attempts"] or 3)
            next_status = "pending" if new_attempts < max_att else "failed"

            conn.execute(
                "UPDATE analysis_queue SET "
                "    status = ?, "
                "    attempts = ?, "
                "    claimed_by = NULL, "
                "    lease_token = NULL, "
                "    lease_expires_at = NULL, "
                "    last_error = ?, "
                "    updated_at = ? "
                "WHERE id = ?",
                (next_status, new_attempts, redacted_err, now_iso, queue_id),
            )
            return {"queue_id": queue_id, "status": next_status, "attempts": new_attempts}
