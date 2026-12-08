from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse

from app.schemas.api import ScanTriggerPayload

router = APIRouter(tags=["Scans"])


@router.post("/scans/trigger")
async def trigger_scan(request: Request, payload: ScanTriggerPayload | None = None):
    container = request.app.state.container
    scope = payload.scope if payload else "all"
    res = await asyncio.to_thread(container.scan_service.enqueue_scan, scope, "manual")
    container.wake_workers()
    code = 200 if res.get("deduplicated") else 202
    return JSONResponse(status_code=code, content=res)


@router.get("/scans")
async def list_scans(
    request: Request,
    limit: int = Query(default=30, ge=1, le=200),
) -> dict[str, Any]:
    container = request.app.state.container
    items = await asyncio.to_thread(container.scan_service.list_scans, limit)
    return {"items": items}


@router.get("/scans/{scan_id}")
async def get_scan(request: Request, scan_id: int = Path(..., ge=1)) -> dict[str, Any]:
    container = request.app.state.container
    item = await asyncio.to_thread(container.scan_service.get_scan, scan_id)
    if item is None:
        raise HTTPException(status_code=404, detail="scan_not_found")
    return item
