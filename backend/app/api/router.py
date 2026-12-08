from __future__ import annotations

from fastapi import APIRouter

from app.api.routes import creators, dashboard, health, media, scans, settings, sop, sync, worker, works

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health.router)
api_router.include_router(dashboard.router)
api_router.include_router(creators.router)
api_router.include_router(works.router)
api_router.include_router(scans.router)
api_router.include_router(sop.router)
api_router.include_router(media.router)
api_router.include_router(settings.router)
api_router.include_router(worker.router)
api_router.include_router(sync.router)
