from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request

from app.api.routes.works import execute_batch_works_import_sync
from app.collectors.base import StandardizedAccount
from app.core.clock import normalize_observed_at
from app.schemas.api import CreatorsImportPayload, SyncTranscriptsPayload, WorksImportPayload

router = APIRouter(tags=["Machine Sync API"])


def _sync_creators_sync(container, payload: CreatorsImportPayload) -> dict[str, Any]:
    is_demo_int = 1 if payload.is_demo else 0

    claim = container.ingestion_service.claim_batch_in_tx(
        is_demo=is_demo_int,
        scope="sync:creators",
        trigger_type="sync",
        collector_mode=container.config.collector_mode,
        batch_id=payload.batch_id,
        total_creators=len(payload.items),
        requested_observed_at=payload.observed_at,
    )
    if not claim["claimed"]:
        cl_status = str(claim["status"])
        return {
            "status": "ok" if cl_status == "completed" else cl_status,
            "in_progress": bool(claim.get("in_progress")),
            "scan_id": claim["scan_id"],
            "creators_synced": 0,
            "error_count": 0,
            "deduplicated_batch": True,
            "batch_id": payload.batch_id,
        }

    scan_id = int(claim["scan_id"])
    batch_obs = str(claim["effective_observed_at"])
    already_succeeded_keys: set[str] = set(claim.get("succeeded_keys") or set())
    meta_key: str | None = claim.get("meta_key")
    clean_batch_id = payload.batch_id.strip() if (payload.batch_id and payload.batch_id.strip()) else None

    success_count = 0
    skipped_already_succeeded = 0
    error_count = 0
    errors: list[dict[str, Any]] = []
    newly_succeeded_keys: list[str] = []
    final_status = "failed"

    try:
        for item in payload.items:
            item_key = f"{item.platform}:{item.platform_id}"
            if item_key in already_succeeded_keys:
                skipped_already_succeeded += 1
                continue
            try:
                item_obs = normalize_observed_at(item.observed_at, batch_obs)
                container.ingestion_service.ingest_creator_batch(
                    is_demo=is_demo_int,
                    platform=item.platform,
                    platform_id=item.platform_id,
                    account=StandardizedAccount(
                        name=item.name,
                        followers=item.followers,
                        avatar_url=item.avatar_url,
                        profile_url=item.profile_url,
                    ),
                    posts=[],
                    batch_observed_at=item_obs,
                    batch_id=clean_batch_id,
                )
                success_count += 1
                newly_succeeded_keys.append(item_key)
            except Exception as exc:
                error_count += 1
                errors.append(
                    {
                        "platform": item.platform,
                        "platform_id": item.platform_id,
                        "error": f"{type(exc).__name__}:{exc}",
                    }
                )
    finally:
        final_status = container.ingestion_service.finalize_batch_scan_log(
            scan_id=scan_id,
            total_items=len(payload.items),
            success_count=success_count + skipped_already_succeeded,
            error_count=error_count,
            works_upserted=0,
            booms_found=0,
            errors=errors,
            redactor=container.redactor,
            meta_key=meta_key,
            newly_succeeded_keys=newly_succeeded_keys,
        )

    safe_errors = container.redactor.redact_obj(errors)
    return {
        "status": "ok" if error_count == 0 else final_status,
        "in_progress": False,
        "scan_id": scan_id,
        "creators_synced": success_count,
        "creators_skipped_already_succeeded": skipped_already_succeeded,
        "error_count": error_count,
        "errors": safe_errors,
        "deduplicated_batch": False,
        "batch_id": payload.batch_id,
    }


def _sync_transcripts_sync(container, payload: SyncTranscriptsPayload) -> dict[str, Any]:
    is_demo_int = 1 if (payload.items and all(it.is_demo for it in payload.items)) else 0
    claim = container.ingestion_service.claim_batch_in_tx(
        is_demo=is_demo_int,
        scope="sync:transcripts",
        trigger_type="sync",
        collector_mode=container.config.collector_mode,
        batch_id=payload.batch_id,
        total_creators=len(payload.items),
    )
    if not claim["claimed"]:
        cl_status = str(claim["status"])
        return {
            "status": "ok" if cl_status == "completed" else cl_status,
            "in_progress": bool(claim.get("in_progress")),
            "scan_id": claim["scan_id"],
            "transcripts_synced": 0,
            "preserved_manual": 0,
            "missing_works": 0,
            "error_count": 0,
            "deduplicated_batch": True,
            "batch_id": payload.batch_id,
        }

    scan_id = int(claim["scan_id"])
    already_succeeded_keys: set[str] = set(claim.get("succeeded_keys") or set())
    legacy_partial_recovery = bool(claim.get("legacy_partial_recovery"))
    meta_key: str | None = claim.get("meta_key")

    updated = 0
    preserved_manual = 0
    skipped_already_succeeded = 0
    missing_work = 0
    errors: list[dict[str, Any]] = []
    runtime_error_count = 0
    newly_succeeded_keys: list[str] = []
    final_status = "failed"

    try:
        with container.db.write_transaction() as conn:
            now_iso = container.clock.now_shanghai_iso()
            today = container.clock.today_shanghai_str()
            for item in payload.items:
                item_demo = 1 if item.is_demo else 0
                item_key = f"{item_demo}:{item.platform}:{item.platform_work_id}"
                if item_key in already_succeeded_keys:
                    skipped_already_succeeded += 1
                    continue
                wrow = conn.execute(
                    "SELECT id FROM works WHERE is_demo = ? AND platform = ? AND platform_work_id = ?",
                    (item_demo, item.platform, item.platform_work_id),
                ).fetchone()
                if not wrow:
                    # [R2-P1-02]: Unsatisfied work dependency MUST NOT mark transcript batch completed
                    missing_work += 1
                    errors.append(
                        {
                            "platform": item.platform,
                            "platform_work_id": item.platform_work_id,
                            "error": "missing_work",
                        }
                    )
                    continue
                wid = int(wrow["id"])
                cur_tr = conn.execute(
                    "SELECT id, status, source, content FROM transcripts WHERE work_id = ?",
                    (wid,),
                ).fetchone()
                if cur_tr and cur_tr["source"] == "manual":
                    preserved_manual += 1
                    newly_succeeded_keys.append(item_key)
                    continue
                if (
                    legacy_partial_recovery
                    and cur_tr
                    and cur_tr["status"] == "completed"
                    and bool(str(cur_tr["content"] or "").strip())
                ):
                    # [R3-P1-01]: Upgraded partial transcript batch lacking pre-upgrade `batch_meta` preserves
                    # already-completed transcripts (including newer updates) and backfills only missing items.
                    skipped_already_succeeded += 1
                    newly_succeeded_keys.append(item_key)
                    continue
                conn.execute(
                    "INSERT INTO transcripts(work_id, status, source, content, language, error_message, created_at, updated_at) "
                    "VALUES (?, 'completed', ?, ?, ?, NULL, ?, ?) "
                    "ON CONFLICT(work_id) DO UPDATE SET "
                    "    status = 'completed', source = excluded.source, content = excluded.content, "
                    "    language = excluded.language, error_message = NULL, updated_at = excluded.updated_at",
                    (wid, item.source, item.content.strip(), item.language, now_iso, now_iso),
                )
                conn.execute(
                    "UPDATE analysis_queue SET status = 'completed', completed_date = ?, updated_at = ? "
                    "WHERE work_id = ? AND task_type = 'transcript' AND status = 'pending'",
                    (today, now_iso, wid),
                )
                updated += 1
                newly_succeeded_keys.append(item_key)
    except Exception as exc:
        runtime_error_count = 1
        errors.append({"error": f"{type(exc).__name__}:{exc}"})
        raise
    finally:
        total_error_count = runtime_error_count + missing_work
        final_status = container.ingestion_service.finalize_batch_scan_log(
            scan_id=scan_id,
            total_items=len(payload.items),
            success_count=updated + preserved_manual + skipped_already_succeeded,
            error_count=total_error_count,
            works_upserted=updated,
            booms_found=0,
            errors=errors,
            redactor=container.redactor,
            meta_key=meta_key,
            newly_succeeded_keys=newly_succeeded_keys,
        )

    total_error_count = runtime_error_count + missing_work
    safe_errors = container.redactor.redact_obj(errors)
    return {
        "status": "ok" if total_error_count == 0 else final_status,
        "in_progress": False,
        "scan_id": scan_id,
        "transcripts_synced": updated,
        "preserved_manual": preserved_manual,
        "skipped_already_succeeded": skipped_already_succeeded,
        "missing_works": missing_work,
        "error_count": total_error_count,
        "errors": safe_errors,
        "deduplicated_batch": False,
        "batch_id": payload.batch_id,
    }


@router.post("/sync/import")
async def sync_import_batch(request: Request, payload: WorksImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(
        execute_batch_works_import_sync,
        request.app.state.container,
        payload,
        trigger_type="sync",
        scope="import",
    )


@router.post("/sync/creators")
async def sync_creators(request: Request, payload: CreatorsImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(_sync_creators_sync, request.app.state.container, payload)


@router.post("/sync/works")
async def sync_works(request: Request, payload: WorksImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(
        execute_batch_works_import_sync,
        request.app.state.container,
        payload,
        trigger_type="sync",
        scope="import",
    )


@router.post("/sync/transcripts")
async def sync_transcripts(request: Request, payload: SyncTranscriptsPayload) -> dict[str, Any]:
    return await asyncio.to_thread(_sync_transcripts_sync, request.app.state.container, payload)
