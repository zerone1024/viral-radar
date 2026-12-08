from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Request

from app.schemas.api import L2ClaimPayload, L2FailPayload, L2SubmitPayload
from app.services.l2_service import LeaseConflictError

router = APIRouter(tags=["Machine Worker API"])


@router.post("/worker/l2/claim")
@router.post("/worker/claim", include_in_schema=False)
async def claim_l2_tasks(request: Request, payload: L2ClaimPayload | None = None) -> dict[str, Any]:
    container = request.app.state.container
    worker_id = payload.worker_id if payload else "default-worker"
    limit = payload.limit if payload else 1
    return await asyncio.to_thread(container.l2_service.claim_tasks, worker_id, limit)


@router.post("/worker/l2/{queue_id}/submit")
async def submit_l2_task(
    request: Request,
    payload: L2SubmitPayload,
    queue_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    container = request.app.state.container
    try:
        return await asyncio.to_thread(container.l2_service.submit_result, queue_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="l2_queue_task_not_found") from exc
    except LeaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/worker/l2/{queue_id}/fail")
async def fail_l2_task(
    request: Request,
    payload: L2FailPayload,
    queue_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    container = request.app.state.container
    try:
        return await asyncio.to_thread(container.l2_service.report_failure, queue_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="l2_queue_task_not_found") from exc
    except LeaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
