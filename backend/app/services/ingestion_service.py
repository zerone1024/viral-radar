from __future__ import annotations

from datetime import datetime
import json
import sqlite3
from typing import Any, Sequence

from app.collectors.base import StandardizedAccount, StandardizedPost
from app.core.clock import Clock, normalize_observed_at, shanghai_date_from_iso
from app.core.scorer import (
    compute_m_value,
    compute_r_value,
    compute_window_baseline,
    extract_metric_value,
    grade_rank,
    grade_work,
    resolve_metric_name,
    tier_of,
)
from app.db.sqlite import SQLiteCoordinator
from app.services.settings_service import load_system_config_in_conn
from app.transcripts.base import is_image_only_content_type


def enqueue_or_promote_manual_task_in_tx(
    conn: sqlite3.Connection,
    clock: Clock,
    work_id: int,
    task_type: str,
    priority_grade: str,
    work_create_time: int,
    force_overwrite: bool = False,
    now_iso_override: str | None = None,
) -> dict[str, Any]:
    """Atomically promote an existing auto `pending` queue row to `enqueue_source='manual'`
    (preventing unique active index conflicts and preventing downgrade cancellation),
    or insert a new `manual` pending row.
    """
    now_iso = now_iso_override or clock.now_shanghai_iso()
    eff_grade = priority_grade if priority_grade in ("T3", "T2", "T1") else "T1"
    p_rank = max(1, grade_rank(eff_grade))

    active = conn.execute(
        "SELECT id, status, enqueue_source FROM analysis_queue "
        "WHERE work_id = ? AND task_type = ? AND status IN ('pending', 'processing')",
        (work_id, task_type),
    ).fetchone()

    if active:
        if active["status"] == "pending":
            conn.execute(
                "UPDATE analysis_queue SET enqueue_source = 'manual', "
                "priority_grade = ?, priority_rank = MAX(priority_rank, ?), "
                "blocked_reason = NULL, blocked_date = NULL, "
                "force_overwrite_manual = CASE WHEN ? THEN 1 ELSE force_overwrite_manual END, "
                "updated_at = ? WHERE id = ?",
                (eff_grade, p_rank, 1 if force_overwrite else 0, now_iso, active["id"]),
            )
            return {
                "queue_id": int(active["id"]),
                "status": "pending",
                "enqueue_source": "manual",
                "promoted": active["enqueue_source"] == "auto",
            }
        return {
            "queue_id": int(active["id"]),
            "status": "processing",
            "enqueue_source": active["enqueue_source"],
            "promoted": False,
        }

    cur = conn.execute(
        "INSERT INTO analysis_queue("
        "work_id, task_type, enqueue_source, status, priority_grade, priority_rank, "
        "work_create_time, force_overwrite_manual, created_at, updated_at"
        ") VALUES (?, ?, 'manual', 'pending', ?, ?, ?, ?, ?, ?)",
        (
            work_id,
            task_type,
            eff_grade,
            p_rank,
            int(work_create_time or 0),
            1 if force_overwrite else 0,
            now_iso,
            now_iso,
        ),
    )
    return {
        "queue_id": int(cur.lastrowid),
        "status": "pending",
        "enqueue_source": "manual",
        "promoted": False,
    }


def _auto_enqueue_task_if_needed(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    work_id: int,
    task_type: str,
    grade: str,
    work_create_time: int,
) -> bool:
    """Idempotently auto-enqueue L1/L2/transcript task or boost pending task priority on grade promotion."""
    p_rank = max(1, grade_rank(grade))
    eff_grade = grade if grade in ("T3", "T2", "T1") else "T1"

    # Never duplicate already completed analysis
    if task_type in ("L1", "L2"):
        done_analysis = conn.execute(
            "SELECT 1 FROM analyses WHERE work_id = ? AND level = ?",
            (work_id, task_type),
        ).fetchone()
        if done_analysis:
            return False

    if task_type == "transcript":
        done_tr = conn.execute(
            "SELECT status, source FROM transcripts WHERE work_id = ?",
            (work_id,),
        ).fetchone()
        if done_tr and (done_tr["status"] in ("completed", "not_applicable") or done_tr["source"] == "manual"):
            return False

    existing_q = conn.execute(
        "SELECT id, status, priority_rank FROM analysis_queue "
        "WHERE work_id = ? AND task_type = ? AND status IN ('pending', 'processing', 'completed') "
        "ORDER BY id DESC LIMIT 1",
        (work_id, task_type),
    ).fetchone()

    if existing_q:
        if existing_q["status"] == "pending" and p_rank > int(existing_q["priority_rank"]):
            conn.execute(
                "UPDATE analysis_queue SET priority_grade = ?, priority_rank = ?, updated_at = ? WHERE id = ?",
                (eff_grade, p_rank, now_iso, existing_q["id"]),
            )
        return False

    conn.execute(
        "INSERT INTO analysis_queue("
        "work_id, task_type, enqueue_source, status, priority_grade, priority_rank, "
        "work_create_time, created_at, updated_at"
        ") VALUES (?, ?, 'auto', 'pending', ?, ?, ?, ?, ?)",
        (work_id, task_type, eff_grade, p_rank, int(work_create_time or 0), now_iso, now_iso),
    )
    return True


def _cancel_auto_tasks_and_cleanup_pending_transcript(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    work_id: int,
    cancel_l1: bool,
    cancel_l2: bool,
    cancel_transcript: bool,
) -> None:
    """Cancel pending auto tasks that fell below automatic thresholds.
    [P1-2]: When auto transcript queue row is cancelled and no active transcript queue row remains,
    synchronously delete any empty `pending` transcripts row (`source != 'manual' AND content IS NULL`)
    so manually promoted L2 tasks immediately satisfy the `'none'` transcript convergence rule.
    """
    types_to_cancel: list[str] = []
    if cancel_l1:
        types_to_cancel.append("L1")
    if cancel_l2:
        types_to_cancel.append("L2")
    if cancel_transcript:
        types_to_cancel.append("transcript")

    for ttype in types_to_cancel:
        conn.execute(
            "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? "
            "WHERE work_id = ? AND task_type = ? AND status = 'pending' AND enqueue_source = 'auto'",
            (now_iso, work_id, ttype),
        )

    if cancel_transcript:
        conn.execute(
            "DELETE FROM transcripts "
            "WHERE work_id = ? "
            "  AND status = 'pending' "
            "  AND source != 'manual' "
            "  AND content IS NULL "
            "  AND NOT EXISTS ("
            "      SELECT 1 FROM analysis_queue "
            "      WHERE work_id = ? AND task_type = 'transcript' AND status IN ('pending', 'processing')"
            "  )",
            (work_id, work_id),
        )


def apply_work_queue_transitions_in_tx(
    conn: sqlite3.Connection,
    now_iso: str,
    *,
    work_id: int,
    content_type: str,
    create_time: int,
    is_frozen: int,
    grade: str,
    l2_min_grade: str,
) -> bool:
    """Apply automatic queue enqueueing or downgrade cancellation for a scored work.
    Returns True if the work is currently a frozen boom (T1/T2/T3).
    """
    is_boom = bool(is_frozen == 1 and grade in ("T3", "T2", "T1"))
    meets_l2 = bool(is_frozen == 1 and grade_rank(grade) >= grade_rank(l2_min_grade))

    if is_boom:
        _auto_enqueue_task_if_needed(
            conn, now_iso, work_id=work_id, task_type="L1", grade=grade, work_create_time=create_time
        )
        if is_image_only_content_type(content_type):
            # Pure image/note work goes straight to terminal `not_applicable` unless manual transcript exists
            tr = conn.execute("SELECT id, source FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
            if not tr:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                    "VALUES (?, 'not_applicable', 'none', NULL, ?, ?)",
                    (work_id, now_iso, now_iso),
                )
            elif tr["source"] != "manual":
                conn.execute(
                    "UPDATE transcripts SET status = 'not_applicable', source = 'none', content = NULL, "
                    "error_message = NULL, updated_at = ? WHERE id = ?",
                    (now_iso, tr["id"]),
                )
            conn.execute(
                "UPDATE analysis_queue SET status = 'cancelled', updated_at = ? "
                "WHERE work_id = ? AND task_type = 'transcript' AND status = 'pending'",
                (now_iso, work_id),
            )
        else:
            tr = conn.execute("SELECT id, status, source FROM transcripts WHERE work_id = ?", (work_id,)).fetchone()
            if not tr:
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, created_at, updated_at) "
                    "VALUES (?, 'pending', 'none', NULL, ?, ?)",
                    (work_id, now_iso, now_iso),
                )
            enqueued_tr = _auto_enqueue_task_if_needed(
                conn, now_iso, work_id=work_id, task_type="transcript", grade=grade, work_create_time=create_time
            )
            if enqueued_tr and tr and tr["source"] != "manual" and tr["status"] not in ("completed", "processing"):
                conn.execute(
                    "UPDATE transcripts SET status = 'pending', updated_at = ? WHERE id = ?",
                    (now_iso, tr["id"]),
                )

        if meets_l2:
            _auto_enqueue_task_if_needed(
                conn, now_iso, work_id=work_id, task_type="L2", grade=grade, work_create_time=create_time
            )
        else:
            _cancel_auto_tasks_and_cleanup_pending_transcript(
                conn, now_iso, work_id=work_id, cancel_l1=False, cancel_l2=True, cancel_transcript=False
            )
    else:
        _cancel_auto_tasks_and_cleanup_pending_transcript(
            conn, now_iso, work_id=work_id, cancel_l1=True, cancel_l2=True, cancel_transcript=True
        )

    return is_boom


CANONICAL_BATCH_SCOPE_MAP: dict[str, str] = {
    "import": "import",
    "mgmt:works_import": "import",
    "sync:works": "import",
    "sync:import": "import",
    "sync:creators": "sync:creators",
    "mgmt:creators_import": "sync:creators",
    "sync:transcripts": "sync:transcripts",
}


def normalize_batch_scope(scope: str) -> str:
    """Map equivalent work/creator batch aliases to their single canonical deduplication scope ([R2-P0-02])."""
    clean = str(scope or "").strip()
    return CANONICAL_BATCH_SCOPE_MAP.get(clean, clean)


class IngestionService:
    """Two-phase creator & work ingestion coordinator with monotonic `observed_at` & `batch_id` watermarks."""

    def __init__(self, db: SQLiteCoordinator, clock: Clock) -> None:
        self._db = db
        self._clock = clock

    def is_batch_already_processed(
        self,
        is_demo: int,
        batch_id: str | None,
        *,
        scope: str | None = None,
    ) -> int | None:
        if not batch_id or not batch_id.strip():
            return None
        with self._db.read_connection() as conn:
            if scope:
                canonical_scope = normalize_batch_scope(scope)
                row = conn.execute(
                    "SELECT id FROM scan_log "
                    "WHERE COALESCE(is_demo_domain, -1) = ? AND scope = ? AND external_batch_id = ? "
                    "  AND status IN ('pending', 'running', 'completed') "
                    "ORDER BY id DESC LIMIT 1",
                    (int(is_demo), canonical_scope, batch_id.strip()),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM scan_log WHERE COALESCE(is_demo_domain, -1) = ? AND external_batch_id = ? "
                    "AND status IN ('pending', 'running', 'completed') ORDER BY id DESC LIMIT 1",
                    (int(is_demo), batch_id.strip()),
                ).fetchone()
            return int(row["id"]) if row else None

    def claim_batch_in_tx(
        self,
        *,
        is_demo: int,
        scope: str,
        trigger_type: str,
        collector_mode: str,
        batch_id: str | None,
        total_creators: int,
        requested_observed_at: str | None = None,
    ) -> dict[str, Any]:
        """Atomically claim an import/sync batch inside one short write transaction ([P1-01], [R2-P0-02], [R2-P0-03]).
        - Equivalent work endpoints normalize to `scope='import'`, creator batches to `'sync:creators'`, transcripts to `'sync:transcripts'`;
        - Active (`pending`|`running`) and `completed` batches are deduplicated per `(is_demo, canonical_scope, batch_id)`,
          exposing true `status` and `in_progress` flag ([R2-P0-04]);
        - First claim persists `default_observed_at` and per-item `succeeded_keys` in `app_settings` so retries without
          explicit `observed_at` reuse the original first-claim timestamp and skip already-succeeded items ([R2-P0-03], [R2-P1-02]).
        """
        canonical_scope = normalize_batch_scope(scope)
        clean_batch_id = batch_id.strip() if (batch_id and batch_id.strip()) else None
        with self._db.write_transaction() as conn:
            now_iso = self._clock.now_shanghai_iso()
            meta_key: str | None = None
            succeeded_keys: set[str] = set()
            legacy_partial_recovery = False

            if clean_batch_id is not None:
                existing = conn.execute(
                    "SELECT id, status, total_creators, success_count FROM scan_log "
                    "WHERE COALESCE(is_demo_domain, -1) = ? AND scope = ? AND external_batch_id = ? "
                    "  AND status IN ('pending', 'running', 'completed') "
                    "ORDER BY id DESC LIMIT 1",
                    (int(is_demo), canonical_scope, clean_batch_id),
                ).fetchone()
                if (
                    existing is not None
                    and canonical_scope == "sync:transcripts"
                    and str(existing["status"]) == "completed"
                    and int(existing["total_creators"] or 0) > 0
                    and int(existing["success_count"] or 0) < int(existing["total_creators"] or 0)
                ):
                    # [R3-P1-01]: Runtime safeguard for legacy `7fbde98` transcript batches with unsatisfied works
                    ex_succ = max(0, int(existing["success_count"] or 0))
                    ex_tot = max(0, int(existing["total_creators"] or 0))
                    re_st = "completed_with_errors" if ex_succ > 0 else "failed"
                    conn.execute(
                        "UPDATE scan_log SET status = ?, error_count = MAX(error_count, ?) WHERE id = ?",
                        (re_st, ex_tot - ex_succ, int(existing["id"])),
                    )
                    existing = None

                if existing is not None:
                    ex_status = str(existing["status"])
                    return {
                        "claimed": False,
                        "scan_id": int(existing["id"]),
                        "status": ex_status,
                        "in_progress": ex_status in ("pending", "running"),
                        "deduplicated_batch": True,
                        "effective_observed_at": normalize_observed_at(requested_observed_at, now_iso),
                        "succeeded_keys": set(),
                        "legacy_partial_recovery": False,
                        "meta_key": None,
                    }

                meta_key = f"batch_meta:{int(is_demo)}:{canonical_scope}:{clean_batch_id}"
                meta_row = conn.execute(
                    "SELECT value_json FROM app_settings WHERE key = ?",
                    (meta_key,),
                ).fetchone()
                if meta_row is not None:
                    try:
                        meta_obj = json.loads(meta_row["value_json"])
                    except Exception:
                        meta_obj = {}
                    if not isinstance(meta_obj, dict):
                        meta_obj = {}
                    default_obs = normalize_observed_at(meta_obj.get("default_observed_at"), now_iso)
                    raw_keys = meta_obj.get("succeeded_keys")
                    if isinstance(raw_keys, list):
                        succeeded_keys = {str(k) for k in raw_keys if str(k)}
                    legacy_partial_recovery = bool(meta_obj.get("legacy_partial_recovery"))
                else:
                    hist_row = conn.execute(
                        "SELECT COALESCE(started_at, created_at) AS first_ts, "
                        "       COALESCE(success_count, 0) AS first_succ "
                        "FROM scan_log "
                        "WHERE COALESCE(is_demo_domain, -1) = ? AND scope = ? AND external_batch_id = ? "
                        "ORDER BY id ASC LIMIT 1",
                        (int(is_demo), canonical_scope, clean_batch_id),
                    ).fetchone()
                    max_succ_row = conn.execute(
                        "SELECT COALESCE(MAX(success_count), 0) AS max_succ FROM scan_log "
                        "WHERE COALESCE(is_demo_domain, -1) = ? AND scope = ? AND external_batch_id = ?",
                        (int(is_demo), canonical_scope, clean_batch_id),
                    ).fetchone()
                    fallback_first_ts = (
                        str(hist_row["first_ts"])
                        if (hist_row is not None and hist_row["first_ts"])
                        else now_iso
                    )
                    legacy_partial_recovery = bool(
                        hist_row is not None
                        and max_succ_row is not None
                        and int(max_succ_row["max_succ"] or 0) > 0
                    )
                    default_obs = normalize_observed_at(requested_observed_at, fallback_first_ts)
                    conn.execute(
                        "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                        (
                            meta_key,
                            json.dumps(
                                {
                                    "default_observed_at": default_obs,
                                    "succeeded_keys": [],
                                    "legacy_partial_recovery": legacy_partial_recovery,
                                },
                                ensure_ascii=False,
                            ),
                            now_iso,
                        ),
                    )

                effective_obs = (
                    normalize_observed_at(requested_observed_at, default_obs)
                    if requested_observed_at is not None
                    else default_obs
                )
            else:
                effective_obs = normalize_observed_at(requested_observed_at, now_iso)

            try:
                cur = conn.execute(
                    "INSERT INTO scan_log("
                    "scope, trigger_type, collector_mode, is_demo_domain, external_batch_id, "
                    "status, total_creators, started_at, created_at"
                    ") VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)",
                    (
                        canonical_scope,
                        trigger_type,
                        collector_mode,
                        int(is_demo),
                        clean_batch_id,
                        int(total_creators),
                        now_iso,
                        now_iso,
                    ),
                )
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT id, status FROM scan_log "
                    "WHERE COALESCE(is_demo_domain, -1) = ? AND scope = ? AND external_batch_id = ? "
                    "  AND status IN ('pending', 'running', 'completed') "
                    "ORDER BY id DESC LIMIT 1",
                    (int(is_demo), canonical_scope, clean_batch_id),
                ).fetchone()
                ex_status = str(existing["status"]) if existing else "running"
                return {
                    "claimed": False,
                    "scan_id": int(existing["id"]) if existing else 0,
                    "status": ex_status,
                    "in_progress": ex_status in ("pending", "running"),
                    "deduplicated_batch": True,
                    "effective_observed_at": effective_obs,
                    "succeeded_keys": set(),
                    "legacy_partial_recovery": False,
                    "meta_key": None,
                }
            return {
                "claimed": True,
                "scan_id": int(cur.lastrowid),
                "status": "running",
                "in_progress": True,
                "deduplicated_batch": False,
                "effective_observed_at": effective_obs,
                "succeeded_keys": succeeded_keys,
                "legacy_partial_recovery": legacy_partial_recovery,
                "meta_key": meta_key,
            }

    def finalize_batch_scan_log(
        self,
        *,
        scan_id: int,
        total_items: int,
        success_count: int,
        error_count: int,
        works_upserted: int,
        booms_found: int,
        errors: list[dict[str, Any]],
        redactor: Any | None = None,
        meta_key: str | None = None,
        newly_succeeded_keys: Sequence[str] | None = None,
    ) -> str:
        if total_items == 0 or error_count == 0:
            final_status = "completed"
        elif success_count > 0:
            final_status = "completed_with_errors"
        else:
            final_status = "failed"
        safe_errors = redactor.redact_obj(errors) if redactor is not None else errors
        with self._db.write_transaction() as conn:
            fin_iso = self._clock.now_shanghai_iso()
            conn.execute(
                "UPDATE scan_log SET status = ?, success_count = ?, error_count = ?, "
                "works_upserted = ?, booms_found = ?, error_details_json = ?, finished_at = ? WHERE id = ?",
                (
                    final_status,
                    int(success_count),
                    int(error_count),
                    int(works_upserted),
                    int(booms_found),
                    json.dumps(safe_errors, ensure_ascii=False),
                    fin_iso,
                    int(scan_id),
                ),
            )
            if meta_key and newly_succeeded_keys:
                meta_row = conn.execute(
                    "SELECT value_json FROM app_settings WHERE key = ?",
                    (meta_key,),
                ).fetchone()
                meta_obj: dict[str, Any] = {}
                if meta_row is not None:
                    try:
                        loaded = json.loads(meta_row["value_json"])
                        if isinstance(loaded, dict):
                            meta_obj = loaded
                    except Exception:
                        meta_obj = {}
                merged_keys = sorted(
                    {str(k) for k in (meta_obj.get("succeeded_keys") or []) if str(k)}
                    | {str(k) for k in newly_succeeded_keys if str(k)}
                )
                meta_obj["succeeded_keys"] = merged_keys
                if "default_observed_at" not in meta_obj:
                    meta_obj["default_observed_at"] = fin_iso
                conn.execute(
                    "INSERT INTO app_settings(key, value_json, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                    (meta_key, json.dumps(meta_obj, ensure_ascii=False), fin_iso),
                )
        return final_status

    def ingest_creator_batch(
        self,
        *,
        is_demo: int,
        platform: str,
        platform_id: str,
        account: StandardizedAccount,
        posts: Sequence[StandardizedPost],
        batch_observed_at: str | None = None,
        batch_id: str | None = None,
        post_observed_overrides: dict[str, str] | None = None,
        post_transcripts: dict[str, str] | None = None,
        expected_creator_id: int | None = None,
        expected_creator_created_at: str | None = None,
        require_creator_active: bool = False,
    ) -> dict[str, Any]:
        """Execute two-phase upsert + scoring + evidence freezing for a single creator inside one short transaction."""
        with self._db.write_transaction() as conn:
            now_iso = self._clock.now_shanghai_iso()
            creator_obs = normalize_observed_at(batch_observed_at, now_iso)
            creator_snap_date = shanghai_date_from_iso(creator_obs)

            sys_cfg = load_system_config_in_conn(conn)
            scoring_cfg = sys_cfg["scoring"]
            tiers_cfg = scoring_cfg["tiers"]
            ladder_cfg = scoring_cfg["grade_ladder"]
            yt_metric = scoring_cfg["youtube_core_metric"]
            window = int(scoring_cfg["baseline_window"])
            l2_min_grade = sys_cfg["l2"]["auto_enqueue_min_grade"]

            # --- Phase 1A: Upsert Creator with NULL-watermark first-scan support & [P0-08] identity/version guard ---
            existing_creator = conn.execute(
                "SELECT * FROM creators WHERE is_demo = ? AND platform = ? AND platform_id = ?",
                (int(is_demo), platform, platform_id),
            ).fetchone()

            if expected_creator_id is not None:
                # [P0-08]: Scheduled/manual background scan writeback MUST verify the claimed creator
                # still exists with the exact claimed ID, creation timestamp, and active state.
                if existing_creator is None:
                    return {
                        "creator_id": None,
                        "works_upserted": 0,
                        "skipped_stale": 0,
                        "booms_found": 0,
                        "skipped_deleted_or_inactive": True,
                    }
                if int(existing_creator["id"]) != int(expected_creator_id):
                    return {
                        "creator_id": None,
                        "works_upserted": 0,
                        "skipped_stale": 0,
                        "booms_found": 0,
                        "skipped_deleted_or_inactive": True,
                    }
                if expected_creator_created_at and str(existing_creator["created_at"]) != str(expected_creator_created_at):
                    return {
                        "creator_id": None,
                        "works_upserted": 0,
                        "skipped_stale": 0,
                        "booms_found": 0,
                        "skipped_deleted_or_inactive": True,
                    }
                if require_creator_active and int(existing_creator["is_active"]) != 1:
                    return {
                        "creator_id": int(existing_creator["id"]),
                        "works_upserted": 0,
                        "skipped_stale": 0,
                        "booms_found": 0,
                        "skipped_deleted_or_inactive": True,
                    }

            incoming_followers = None if account.followers is None else max(0, int(account.followers))

            if existing_creator is None:
                eff_followers = incoming_followers if incoming_followers is not None else 0
                c_tier, _ = tier_of(eff_followers, tiers_cfg)
                initial_obs = creator_obs if incoming_followers is not None else None
                cur = conn.execute(
                    "INSERT INTO creators("
                    "is_demo, platform, platform_id, name, avatar_url, profile_url, "
                    "followers, tier, is_active, notes, last_scanned_at, last_observed_at, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?, ?, ?, ?)",
                    (
                        int(is_demo),
                        platform,
                        platform_id,
                        account.name or platform_id,
                        account.avatar_url or "",
                        account.profile_url or "",
                        eff_followers,
                        c_tier,
                        now_iso,
                        initial_obs,
                        now_iso,
                        now_iso,
                    ),
                )
                creator_id = int(cur.lastrowid)
                creator_updated = incoming_followers is not None
            else:
                creator_id = int(existing_creator["id"])
                if incoming_followers is None:
                    # [P0-05]: Followers unknown (e.g. XHS user or Douyin user-videos without matching profile).
                    # Never overwrite existing valid followers with 0 and never advance follower observation watermark!
                    eff_followers = int(existing_creator["followers"])
                    c_tier = existing_creator["tier"]
                    conn.execute(
                        "UPDATE creators "
                        "SET name = COALESCE(NULLIF(?, ''), name), "
                        "    avatar_url = COALESCE(NULLIF(?, ''), avatar_url), "
                        "    profile_url = COALESCE(NULLIF(?, ''), profile_url), "
                        "    last_scanned_at = ?, "
                        "    updated_at = ? "
                        "WHERE id = ?",
                        (
                            account.name,
                            account.avatar_url,
                            account.profile_url,
                            now_iso,
                            now_iso,
                            creator_id,
                        ),
                    )
                    creator_updated = False
                else:
                    eff_followers = incoming_followers
                    c_tier, _ = tier_of(eff_followers, tiers_cfg)
                    # Strict monotonic update: NULL last_observed_at is treated as valid first observation!
                    upd_cur = conn.execute(
                        "UPDATE creators "
                        "SET name = COALESCE(NULLIF(?, ''), name), "
                        "    avatar_url = COALESCE(NULLIF(?, ''), avatar_url), "
                        "    profile_url = COALESCE(NULLIF(?, ''), profile_url), "
                        "    followers = ?, "
                        "    tier = ?, "
                        "    last_scanned_at = ?, "
                        "    last_observed_at = ?, "
                        "    updated_at = ? "
                        "WHERE id = ? AND (last_observed_at IS NULL OR ? > last_observed_at)",
                        (
                            account.name,
                            account.avatar_url,
                            account.profile_url,
                            eff_followers,
                            c_tier,
                            now_iso,
                            creator_obs,
                            now_iso,
                            creator_id,
                            creator_obs,
                        ),
                    )
                    creator_updated = upd_cur.rowcount > 0
                    if not creator_updated:
                        # Stale observation for creator: retain current followers
                        eff_followers = int(existing_creator["followers"])
                        c_tier = existing_creator["tier"]
                        conn.execute("UPDATE creators SET last_scanned_at = ? WHERE id = ?", (now_iso, creator_id))

            # Monotonic daily creator_snapshots upsert when follower count was actually observed
            if creator_updated:
                conn.execute(
                    "INSERT INTO creator_snapshots(creator_id, snapshot_date, followers, tier, observed_at, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(creator_id, snapshot_date) DO UPDATE SET "
                    "    followers = excluded.followers, "
                    "    tier = excluded.tier, "
                    "    observed_at = excluded.observed_at, "
                    "    updated_at = excluded.updated_at "
                    "WHERE creator_snapshots.observed_at IS NULL OR excluded.observed_at > creator_snapshots.observed_at",
                    (creator_id, creator_snap_date, eff_followers, c_tier, creator_obs, now_iso, now_iso),
                )

            creator_row = conn.execute("SELECT * FROM creators WHERE id = ?", (creator_id,)).fetchone()
            author_name_snap = str(creator_row["name"] or account.name or platform_id)
            current_followers = int(creator_row["followers"] or 0)

            # --- Phase 1B: Upsert all posts passing monotonic observed_at watermark BEFORE scoring ---
            touched_work_records: list[tuple[int, str, bool]] = []  # (work_id, post_obs_iso, incoming_views_was_none)
            skipped_stale = 0

            for post in posts:
                raw_p_obs = (post_observed_overrides or {}).get(post.id)
                post_obs = normalize_observed_at(raw_p_obs, creator_obs)
                existing_work = conn.execute(
                    "SELECT * FROM works WHERE is_demo = ? AND platform = ? AND platform_work_id = ?",
                    (int(is_demo), platform, post.id),
                ).fetchone()

                incoming_likes = None if post.likes is None else max(0, int(post.likes))
                clamped_comments = max(0, int(post.comments or 0))
                clamped_collects = max(0, int(post.collects or 0))
                clamped_shares = max(0, int(post.shares or 0))
                clamped_views = None if post.views is None else max(0, int(post.views))

                if existing_work is not None:
                    prev_obs = existing_work["last_observed_at"]
                    if prev_obs is not None and post_obs <= str(prev_obs):
                        skipped_stale += 1
                        continue
                    if batch_id and existing_work["last_batch_id"] == batch_id:
                        skipped_stale += 1
                        continue

                    work_id = int(existing_work["id"])
                    # Note: if frozen metric is 'views' and incoming views is unexpectedly None on rescan,
                    # preserve previous valid views value & set metric_missing_warning in Phase 2!
                    incoming_views_missing_on_frozen = bool(
                        int(existing_work["is_frozen"]) == 1
                        and existing_work["frozen_metric_name"] == "views"
                        and clamped_views is None
                    )
                    stored_views = existing_work["views"] if clamped_views is None else clamped_views
                    stored_likes = (
                        int(existing_work["likes"]) if incoming_likes is None else incoming_likes
                    )
                    upd_ctime = int(post.create_time) if (post.create_time is not None and int(post.create_time) > 0) else 0

                    conn.execute(
                        "UPDATE works SET "
                        "    creator_id = COALESCE(creator_id, ?), "
                        "    author_name_snapshot = COALESCE(NULLIF(?, ''), author_name_snapshot), "
                        "    author_platform_id_snapshot = ?, "
                        "    title = CASE WHEN ? != '' THEN ? ELSE title END, "
                        "    content_type = COALESCE(NULLIF(?, ''), content_type), "
                        "    create_time = CASE WHEN ? > 0 THEN ? ELSE create_time END, "
                        "    cover_url = CASE WHEN ? != '' THEN ? ELSE cover_url END, "
                        "    work_url = CASE WHEN ? != '' THEN ? ELSE work_url END, "
                        "    likes = ?, comments = ?, collects = ?, shares = ?, views = ?, "
                        "    last_observed_at = ?, last_batch_id = ?, updated_at = ? "
                        "WHERE id = ?",
                        (
                            creator_id,
                            author_name_snap,
                            platform_id,
                            post.title,
                            post.title,
                            post.content_type,
                            upd_ctime,
                            upd_ctime,
                            post.cover_url,
                            post.cover_url,
                            post.work_url,
                            post.work_url,
                            stored_likes,
                            clamped_comments,
                            clamped_collects,
                            clamped_shares,
                            stored_views,
                            post_obs,
                            batch_id,
                            now_iso,
                            work_id,
                        ),
                    )
                    touched_work_records.append((work_id, post_obs, incoming_views_missing_on_frozen))
                else:
                    new_work_id = self._db.allocate_next_work_id(conn)
                    if post.create_time is None:
                        init_ctime = max(0, int(datetime.fromisoformat(post_obs).timestamp()))
                    else:
                        init_ctime = max(0, int(post.create_time))
                    init_likes = 0 if incoming_likes is None else incoming_likes
                    conn.execute(
                        "INSERT INTO works("
                        "id, is_demo, is_protected_asset, creator_id, platform, platform_work_id, "
                        "author_name_snapshot, author_platform_id_snapshot, title, content_type, create_time, "
                        "cover_url, work_url, likes, comments, collects, shares, views, "
                        "last_observed_at, last_batch_id, created_at, updated_at"
                        ") VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            new_work_id,
                            int(is_demo),
                            creator_id,
                            platform,
                            post.id,
                            author_name_snap,
                            platform_id,
                            post.title or "",
                            post.content_type or "视频",
                            init_ctime,
                            post.cover_url or "",
                            post.work_url or "",
                            init_likes,
                            clamped_comments,
                            clamped_collects,
                            clamped_shares,
                            clamped_views,
                            post_obs,
                            batch_id,
                            now_iso,
                            now_iso,
                        ),
                    )
                    touched_work_records.append((new_work_id, post_obs, False))

                # Optional synced transcript from machine sync (never overwrite manual transcript!)
                if post_transcripts and post_transcripts.get(post.id):
                    t_text = post_transcripts[post.id].strip()
                    if t_text:
                        wid_for_tr = touched_work_records[-1][0]
                        cur_tr = conn.execute(
                            "SELECT id, source FROM transcripts WHERE work_id = ?",
                            (wid_for_tr,),
                        ).fetchone()
                        if not cur_tr:
                            conn.execute(
                                "INSERT INTO transcripts(work_id, status, source, content, language, created_at, updated_at) "
                                "VALUES (?, 'completed', 'whisper', ?, 'zh', ?, ?)",
                                (wid_for_tr, t_text, now_iso, now_iso),
                            )
                        elif cur_tr["source"] != "manual":
                            conn.execute(
                                "UPDATE transcripts SET status = 'completed', source = 'whisper', content = ?, "
                                "error_message = NULL, updated_at = ? WHERE id = ?",
                                (t_text, now_iso, cur_tr["id"]),
                            )

            # --- Phase 2: Order-independent window baseline scoring, evidence freezing & daily snapshots ---
            all_creator_works = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, platform_work_id, create_time, likes, collects, views "
                    "FROM works WHERE creator_id = ? AND is_demo = ? "
                    "ORDER BY create_time DESC, platform_work_id DESC",
                    (creator_id, int(is_demo)),
                ).fetchall()
            ]

            booms_found = 0
            for work_id, post_obs, incoming_views_missing_on_frozen in touched_work_records:
                wrow = dict(conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone())
                was_frozen = int(wrow["is_frozen"]) == 1

                if was_frozen:
                    # Frozen work: NEVER alter frozen_* or scored_at!
                    f_metric_name = str(wrow["frozen_metric_name"])
                    f_baseline = float(wrow["frozen_baseline"])
                    f_followers = int(wrow["frozen_followers"])
                    f_tier = wrow["frozen_tier"]
                    f_m_base = float(wrow["frozen_m_base"])

                    if incoming_views_missing_on_frozen:
                        # Keep previous r_value, m_value, grade unchanged and flag metric_missing_warning
                        r_val = float(wrow["r_value"])
                        m_val = float(wrow["m_value"])
                        new_grade = str(wrow["grade"])
                        conn.execute(
                            "UPDATE works SET metric_missing_warning = 1, updated_at = ? WHERE id = ?",
                            (now_iso, work_id),
                        )
                    else:
                        cur_metric_val = extract_metric_value(wrow, f_metric_name)
                        if cur_metric_val is None:
                            r_val = float(wrow["r_value"])
                            m_val = float(wrow["m_value"])
                            new_grade = str(wrow["grade"])
                            conn.execute(
                                "UPDATE works SET metric_missing_warning = 1, updated_at = ? WHERE id = ?",
                                (now_iso, work_id),
                            )
                        else:
                            r_val = compute_r_value(cur_metric_val, f_baseline)
                            m_val = compute_m_value(wrow["likes"], f_followers)
                            new_grade = grade_work(
                                r_val,
                                m_val,
                                f_m_base,
                                followers_valid=(f_followers > 0),
                                metric_missing=False,
                                ladder=ladder_cfg,
                            )
                            conn.execute(
                                "UPDATE works SET metric_name = ?, r_value = ?, m_value = ?, "
                                "grade = ?, metric_missing_warning = 0, updated_at = ? WHERE id = ?",
                                (f_metric_name, r_val, m_val, new_grade, now_iso, work_id),
                            )
                    final_is_frozen = 1
                else:
                    # Unfrozen work: resolve current platform metric unit
                    metric_name = resolve_metric_name(
                        platform,
                        is_frozen=False,
                        frozen_metric_name=None,
                        youtube_core_metric=yt_metric,
                    )
                    cur_metric_val = extract_metric_value(wrow, metric_name)
                    metric_missing = cur_metric_val is None
                    sample_res = compute_window_baseline(all_creator_works, metric_name, window=window)
                    followers_valid = current_followers > 0
                    cur_tier, cur_m_base = tier_of(current_followers, tiers_cfg)

                    if metric_missing:
                        r_val = 0.0
                    else:
                        r_val = compute_r_value(cur_metric_val, sample_res.baseline)
                    m_val = compute_m_value(wrow["likes"], current_followers)
                    new_grade = grade_work(
                        r_val,
                        m_val,
                        cur_m_base,
                        followers_valid=followers_valid,
                        metric_missing=metric_missing,
                        ladder=ladder_cfg,
                    )

                    if followers_valid and not metric_missing:
                        # First valid rating -> permanent evidence freeze!
                        final_is_frozen = 1
                        sample_json = json.dumps(
                            {
                                "metric_name": metric_name,
                                "baseline": sample_res.baseline,
                                "cold_start": sample_res.cold_start,
                                "window": window,
                                "samples": sample_res.samples,
                            },
                            ensure_ascii=False,
                        )
                        conn.execute(
                            "UPDATE works SET "
                            "    metric_name = ?, r_value = ?, m_value = ?, tier = ?, m_base = ?, grade = ?, "
                            "    cold_start = ?, metric_missing_warning = 0, "
                            "    is_frozen = 1, frozen_metric_name = ?, frozen_baseline = ?, frozen_followers = ?, "
                            "    frozen_tier = ?, frozen_m_base = ?, frozen_sample_json = ?, scored_at = ?, "
                            "    updated_at = ? "
                            "WHERE id = ?",
                            (
                                metric_name,
                                r_val,
                                m_val,
                                cur_tier,
                                cur_m_base,
                                new_grade,
                                1 if sample_res.cold_start else 0,
                                metric_name,
                                sample_res.baseline,
                                current_followers,
                                cur_tier,
                                cur_m_base,
                                sample_json,
                                now_iso,
                                now_iso,
                                work_id,
                            ),
                        )
                    else:
                        # Defer freezing (is_frozen = 0, frozen_* stay NULL, do NOT enqueue tasks)
                        final_is_frozen = 0
                        conn.execute(
                            "UPDATE works SET "
                            "    metric_name = ?, r_value = ?, m_value = ?, tier = ?, m_base = ?, grade = ?, "
                            "    cold_start = ?, metric_missing_warning = ?, is_frozen = 0, updated_at = ? "
                            "WHERE id = ?",
                            (
                                metric_name,
                                r_val,
                                m_val,
                                cur_tier,
                                cur_m_base,
                                new_grade,
                                1 if sample_res.cold_start else 0,
                                1 if metric_missing else 0,
                                now_iso,
                                work_id,
                            ),
                        )

                # Monotonic daily work_snapshots upsert
                snap_date = shanghai_date_from_iso(post_obs)
                refreshed_work = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
                conn.execute(
                    "INSERT INTO work_snapshots("
                    "work_id, snapshot_date, likes, comments, collects, shares, views, "
                    "r_value, m_value, grade, observed_at, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(work_id, snapshot_date) DO UPDATE SET "
                    "    likes = excluded.likes, comments = excluded.comments, collects = excluded.collects, "
                    "    shares = excluded.shares, views = excluded.views, "
                    "    r_value = excluded.r_value, m_value = excluded.m_value, grade = excluded.grade, "
                    "    observed_at = excluded.observed_at, updated_at = excluded.updated_at "
                    "WHERE work_snapshots.observed_at IS NULL OR excluded.observed_at > work_snapshots.observed_at",
                    (
                        work_id,
                        snap_date,
                        refreshed_work["likes"],
                        refreshed_work["comments"],
                        refreshed_work["collects"],
                        refreshed_work["shares"],
                        refreshed_work["views"],
                        refreshed_work["r_value"],
                        refreshed_work["m_value"],
                        refreshed_work["grade"],
                        post_obs,
                        now_iso,
                        now_iso,
                    ),
                )

                is_boom = apply_work_queue_transitions_in_tx(
                    conn,
                    now_iso,
                    work_id=work_id,
                    content_type=str(refreshed_work["content_type"]),
                    create_time=int(refreshed_work["create_time"]),
                    is_frozen=final_is_frozen,
                    grade=str(refreshed_work["grade"]),
                    l2_min_grade=l2_min_grade,
                )
                if is_boom:
                    booms_found += 1

            return {
                "creator_id": creator_id,
                "works_upserted": len(touched_work_records),
                "skipped_stale": skipped_stale,
                "booms_found": booms_found,
            }

    def regrade_frozen_work(self, work_id: int) -> dict[str, Any] | None:
        """Manually re-evaluate a work's grade using current grade_ladder multipliers against its frozen denominators."""
        with self._db.write_transaction() as conn:
            wrow = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not wrow:
                return None
            now_iso = self._clock.now_shanghai_iso()
            sys_cfg = load_system_config_in_conn(conn)
            ladder_cfg = sys_cfg["scoring"]["grade_ladder"]
            l2_min_grade = sys_cfg["l2"]["auto_enqueue_min_grade"]

            if int(wrow["is_frozen"]) == 1:
                f_metric = str(wrow["frozen_metric_name"])
                cur_val = extract_metric_value(dict(wrow), f_metric)
                if cur_val is not None:
                    r_val = compute_r_value(cur_val, float(wrow["frozen_baseline"]))
                    m_val = compute_m_value(wrow["likes"], int(wrow["frozen_followers"]))
                    new_grade = grade_work(
                        r_val,
                        m_val,
                        float(wrow["frozen_m_base"]),
                        followers_valid=(int(wrow["frozen_followers"]) > 0),
                        metric_missing=False,
                        ladder=ladder_cfg,
                    )
                    conn.execute(
                        "UPDATE works SET r_value = ?, m_value = ?, grade = ?, updated_at = ? WHERE id = ?",
                        (r_val, m_val, new_grade, now_iso, work_id),
                    )
                    apply_work_queue_transitions_in_tx(
                        conn,
                        now_iso,
                        work_id=work_id,
                        content_type=str(wrow["content_type"]),
                        create_time=int(wrow["create_time"]),
                        is_frozen=1,
                        grade=new_grade,
                        l2_min_grade=l2_min_grade,
                    )
            return dict(conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone())
