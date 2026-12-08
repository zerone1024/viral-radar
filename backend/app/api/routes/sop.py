from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Request, status

from app.schemas.api import SopCreatePayload, SopUpdatePayload

router = APIRouter(tags=["SOP Library"])


@router.get("/sop")
async def list_sops(
    request: Request,
    life: str | None = Query(default=None),
    platform: str | None = Query(default=None),
    category: str | None = Query(default=None),
    q: str | None = Query(default=None),
    include_demo: bool = Query(default=True),
    evergreen_first: bool = Query(default=True),
) -> dict[str, Any]:
    container = request.app.state.container
    items = await asyncio.to_thread(
        container.sop_service.list_sops,
        life=life,
        platform=platform,
        category=category,
        q=q,
        include_demo=include_demo,
        evergreen_first=evergreen_first,
    )
    return {"total": len(items), "items": items}


@router.post("/sop", status_code=status.HTTP_201_CREATED)
async def create_sop(request: Request, payload: SopCreatePayload) -> dict[str, Any]:
    container = request.app.state.container
    try:
        return await asyncio.to_thread(container.sop_service.create_manual_sop, payload)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/sop/{sop_id}")
async def get_sop(request: Request, sop_id: int = Path(..., ge=1)) -> dict[str, Any]:
    container = request.app.state.container
    sop = await asyncio.to_thread(container.sop_service.get_sop, sop_id)
    if sop is None:
        raise HTTPException(status_code=404, detail="sop_not_found")
    return sop


@router.patch("/sop/{sop_id}")
async def update_sop(
    request: Request,
    payload: SopUpdatePayload,
    sop_id: int = Path(..., ge=1),
) -> dict[str, Any]:
    container = request.app.state.container
    sop = await asyncio.to_thread(container.sop_service.update_sop, sop_id, payload)
    if sop is None:
        raise HTTPException(status_code=404, detail="sop_not_found")
    return sop


@router.delete("/sop/{sop_id}")
async def delete_sop(request: Request, sop_id: int = Path(..., ge=1)) -> dict[str, Any]:
    container = request.app.state.container
    deleted = await asyncio.to_thread(container.sop_service.delete_sop, sop_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="sop_not_found")
    return {"deleted": True, "sop_id": sop_id}
