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
    now_iso = container.clock.now_shanghai_iso()
    batch_obs = normalize_observed_at(payload.observed_at, now_iso)
    processed = 0

    for item in payload.items:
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
            batch_id=payload.batch_id,
        )
        processed += 1

    return {"status": "ok", "creators_synced": processed, "batch_id": payload.batch_id}


def _sync_transcripts_sync(container, payload: SyncTranscriptsPayload) -> dict[str, Any]:
    now_iso = container.clock.now_shanghai_iso()
    today = container.clock.today_shanghai_str()
    updated = 0
    preserved_manual = 0
    missing_work = 0

    with container.db.write_transaction() as conn:
        for item in payload.items:
            is_demo_int = 1 if item.is_demo else 0
            wrow = conn.execute(
                "SELECT id FROM works WHERE is_demo = ? AND platform = ? AND platform_work_id = ?",
                (is_demo_int, item.platform, item.platform_work_id),
            ).fetchone()
            if not wrow:
                missing_work += 1
                continue
            wid = int(wrow["id"])
            cur_tr = conn.execute(
                "SELECT id, source FROM transcripts WHERE work_id = ?",
                (wid,),
            ).fetchone()
            if cur_tr and cur_tr["source"] == "manual":
                preserved_manual += 1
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

    return {
        "status": "ok",
        "transcripts_synced": updated,
        "preserved_manual": preserved_manual,
        "missing_works": missing_work,
    }


@router.post("/sync/import")
async def sync_import_batch(request: Request, payload: WorksImportPayload) -> dict[str, Any]:
    return await asyncio.to_thread(
        execute_batch_works_import_sync,
        request.app.state.container,
        payload,
        trigger_type="sync",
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
    )


@router.post("/sync/transcripts")
async def sync_transcripts(request: Request, payload: SyncTranscriptsPayload) -> dict[str, Any]:
    return await asyncio.to_thread(_sync_transcripts_sync, request.app.state.container, payload)
