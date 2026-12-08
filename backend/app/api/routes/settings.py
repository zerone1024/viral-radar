from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.schemas.api import L1ConfirmPricingPayload, SettingsUpdatePayload

router = APIRouter(tags=["Settings"])


def _get_settings_sync(container) -> dict[str, Any]:
    ledger = container.l1_service.get_today_ledger_summary()
    next_runs = container.scheduler_service.get_next_scheduled_runs()
    return container.settings_service.get_public_settings_view(ledger, next_runs)


def _update_settings_sync(container, payload: SettingsUpdatePayload) -> dict[str, Any]:
    # [P0-01]: General settings PUT endpoint NEVER confirms or transfers pricing onto an unconfirmed target.
    # Pricing confirmation requires explicit POST /api/v1/settings/l1/confirm-pricing.
    if payload.l1 is not None:
        payload = payload.model_copy(
            update={"l1": payload.l1.model_copy(update={"confirm_active_pricing": False})}
        )
    container.settings_service.update_settings(payload)
    next_runs = container.scheduler_service.reload_from_settings()
    container.wake_workers()
    ledger = container.l1_service.get_today_ledger_summary()
    return container.settings_service.get_public_settings_view(ledger, next_runs)


def _confirm_l1_pricing_sync(container, payload: L1ConfirmPricingPayload) -> dict[str, Any]:
    try:
        container.settings_service.confirm_active_l1_pricing(payload)
    except ValueError as exc:
        msg = str(exc)
        if msg.startswith("active_target_mismatch:"):
            raise HTTPException(status_code=409, detail=msg) from exc
        raise HTTPException(status_code=422, detail=msg) from exc
    container.wake_workers()
    next_runs = container.scheduler_service.get_next_scheduled_runs()
    ledger = container.l1_service.get_today_ledger_summary()
    return container.settings_service.get_public_settings_view(ledger, next_runs)


@router.get("/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    return await asyncio.to_thread(_get_settings_sync, request.app.state.container)


@router.put("/settings")
async def update_settings(request: Request, payload: SettingsUpdatePayload) -> dict[str, Any]:
    return await asyncio.to_thread(_update_settings_sync, request.app.state.container, payload)


@router.post("/settings/l1/confirm-pricing")
async def confirm_l1_pricing(request: Request, payload: L1ConfirmPricingPayload) -> dict[str, Any]:
    return await asyncio.to_thread(_confirm_l1_pricing_sync, request.app.state.container, payload)


@router.post("/settings/l1/reconcile")
async def reconcile_l1_ledger() -> dict[str, Any]:
    """[P0-3] Gate 2 Mandatory Patch:
    Same-day manual amount unlock after restoring from an old backup is strictly disabled.
    Paid L1 remains automatically frozen (`reconciliation_hold = true`) until the next Asia/Shanghai 00:00
    to guarantee 100% hard cap adherence against invisible post-snapshot in-flight charges and completed counts.
    """
    raise HTTPException(
        status_code=409,
        detail="manual_reconcile_unlock_disabled_until_next_shanghai_day",
    )


@router.post("/settings/demo/load")
async def load_demo_dataset(request: Request) -> dict[str, Any]:
    container = request.app.state.container
    return await asyncio.to_thread(container.demo_seed_service.load_demo_data)


@router.get("/settings/demo/clear-preview")
async def get_clear_demo_preview(request: Request) -> dict[str, int]:
    container = request.app.state.container
    return await asyncio.to_thread(container.demo_seed_service.get_clear_demo_preview)


@router.post("/settings/demo/clear")
async def clear_demo_dataset(
    request: Request,
    confirm: bool = Query(default=False),
) -> dict[str, int]:
    if not confirm:
        raise HTTPException(status_code=400, detail="confirm_query_param_required")
    container = request.app.state.container
    return await asyncio.to_thread(container.demo_seed_service.clear_demo_data)
