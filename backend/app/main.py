from __future__ import annotations

from contextlib import asynccontextmanager
import logging
import threading
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.router import api_router
from app.core.auth import FourChannelAuthMiddleware
from app.analyzers.l2_openai import run_l2_openai_analysis
from app.core.clock import Clock
from app.core.config import AppConfig
from app.core.redaction import SecretRedactor, install_logging_redaction
from app.core.safe_media import SafeMediaFetcher
from app.db.sqlite import SQLiteCoordinator
from app.schemas.api import L2FailPayload
from app.services.demo_seed_service import DemoSeedService
from app.services.ingestion_service import IngestionService
from app.services.l1_service import L1Service
from app.services.l2_service import L2Service
from app.services.recovery_service import run_startup_recovery
from app.services.scan_service import ScanService
from app.services.scheduler_service import SchedulerService
from app.services.settings_service import SettingsService
from app.services.sop_service import SopService
from app.services.transcript_service import TranscriptService

logger = logging.getLogger(__name__)


class ServiceContainer:
    """Central dependency & single-consumer worker lifecycle container."""

    def __init__(
        self,
        config: AppConfig | None = None,
        clock: Clock | None = None,
        media_fetcher: SafeMediaFetcher | None = None,
    ) -> None:
        self.config = config or AppConfig.from_env()
        self.clock = clock or Clock()
        self.redactor = SecretRedactor(self.config)
        install_logging_redaction(self.redactor, self.config.log_level)

        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        self.config.covers_dir.mkdir(parents=True, exist_ok=True)

        self.db = SQLiteCoordinator(self.config.db_path, clock=self.clock)
        self.media_fetcher = media_fetcher or SafeMediaFetcher(
            allow_fake_ip_proxy=self.config.allow_fake_ip_proxy,
        )

        self.settings_service = SettingsService(
            self.db,
            self.config,
            self.clock,
            redactor=self.redactor,
        )
        self.ingestion_service = IngestionService(self.db, self.clock)
        self.scan_service = ScanService(
            self.db,
            self.config,
            self.clock,
            self.ingestion_service,
            self.redactor,
        )
        self.l1_service = L1Service(
            self.db,
            self.config,
            self.clock,
            self.settings_service,
            self.redactor,
        )
        self.transcript_service = TranscriptService(
            self.db,
            self.config,
            self.clock,
            self.redactor,
            media_fetcher=self.media_fetcher,
        )
        self.sop_service = SopService(self.db, self.clock)
        self.l2_service = L2Service(self.db, self.clock, self.redactor)
        self.demo_seed_service = DemoSeedService(
            self.db,
            self.config,
            self.clock,
            self.ingestion_service,
        )
        self.scheduler_service = SchedulerService(
            self.settings_service,
            self.clock,
            on_scheduled_scan=self._handle_scheduled_scan,
            on_periodic_maintenance=self._handle_periodic_maintenance,
        )

        self.recovery_summary: dict[str, Any] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

    def _handle_scheduled_scan(self, scope: str) -> None:
        self.scan_service.enqueue_scan(scope=scope, trigger_type="scheduled")
        self.wake_workers()

    def _handle_periodic_maintenance(self) -> None:
        if self.config.enable_lease_reaper:
            self.l2_service.reap_expired_leases()
        self.l1_service.unblock_new_day_tasks()
        self.wake_workers()

    def wake_workers(self) -> None:
        self._wake_event.set()

    def _process_one_inline_l2(self) -> bool:
        """Optional inline L2 deep-analysis consumer (enabled only when L2_INLINE_AUTO_RUN=true)."""
        api_key = self.config.effective_l2_api_key
        if not self.config.l2_inline_auto_run or not api_key:
            return False
        claimed = self.l2_service.claim_tasks(worker_id="inline-l2-deepseek", limit=1)
        tasks = claimed.get("tasks") or []
        if not tasks:
            return False
        task = tasks[0]
        queue_id = int(task["queue_id"])
        lease_token = str(task["lease_token"])
        try:
            payload = run_l2_openai_analysis(
                task,
                base_url=self.config.l2_llm_base_url,
                api_key=api_key,
                model=self.config.l2_llm_model,
            )
            self.l2_service.submit_result(queue_id, payload)
        except Exception as exc:
            err_msg = self.redactor.redact_text(f"{type(exc).__name__}: {exc}")
            logger.error("Inline L2 analysis failed for queue #%s: %s", queue_id, err_msg)
            try:
                self.l2_service.report_failure(
                    queue_id,
                    L2FailPayload(lease_token=lease_token, error_message=err_msg),
                )
            except Exception:
                pass
        return True

    def _background_worker_loop(self) -> None:
        while not self._stop_event.is_set():
            did_work = False
            try:
                if self.scan_service.process_one_pending_scan() is not None:
                    did_work = True
                if self.l1_service.drain_runnable_queue(max_tasks=10):
                    did_work = True
                if self.transcript_service.drain_runnable_queue(max_tasks=10):
                    did_work = True
                if self.config.enable_lease_reaper:
                    self.l2_service.reap_expired_leases()
                if self._process_one_inline_l2():
                    did_work = True
            except Exception as exc:
                logger.error("Background worker error: %s", self.redactor.redact_text(str(exc)))

            if not did_work:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()

    def startup(self) -> None:
        install_logging_redaction(self.redactor, self.config.log_level)
        # Run atomic startup recovery BEFORE Scheduler or background Workers begin!
        self.recovery_summary = run_startup_recovery(self.db, self.clock)
        if self.config.enable_scheduler:
            self.scheduler_service.start()
        if self.config.enable_background_workers:
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._background_worker_loop,
                name="viral-radar-worker",
                daemon=True,
            )
            self._worker_thread.start()
            self.wake_workers()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)
        self.scheduler_service.shutdown()


def create_app(
    config: AppConfig | None = None,
    clock: Clock | None = None,
    media_fetcher: SafeMediaFetcher | None = None,
) -> FastAPI:
    container = ServiceContainer(config=config, clock=clock, media_fetcher=media_fetcher)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        container.startup()
        yield
        container.shutdown()

    app_instance = FastAPI(
        title="Viral Radar API",
        version="1.0.0",
        description="Cross-platform viral content radar (FastAPI + SQLite WAL)",
        openapi_url="/api/v1/openapi.json",
        docs_url="/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    app_instance.state.container = container
    app_instance.add_middleware(FourChannelAuthMiddleware, config=container.config)

    @app_instance.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        redacted_errors = container.redactor.redact_obj(exc.errors())
        # Ensure non-serializable ctx exceptions are converted safely
        safe_errors = []
        for err in redacted_errors:
            if isinstance(err, dict):
                e_copy = dict(err)
                if "ctx" in e_copy and isinstance(e_copy["ctx"], dict):
                    e_copy["ctx"] = {k: container.redactor.redact_text(str(v)) for k, v in e_copy["ctx"].items()}
                safe_errors.append(e_copy)
            else:
                safe_errors.append(container.redactor.redact_text(str(err)))
        return JSONResponse(status_code=422, content={"detail": safe_errors})

    @app_instance.exception_handler(StarletteHTTPException)
    @app_instance.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        safe_detail = container.redactor.redact_obj(exc.detail)
        headers = dict(exc.headers) if getattr(exc, "headers", None) else None
        return JSONResponse(status_code=exc.status_code, content={"detail": safe_detail}, headers=headers)

    @app_instance.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception: %s", container.redactor.redact_text(str(exc)))
        return JSONResponse(
            status_code=500,
            content={"detail": container.redactor.redact_text("internal_server_error")},
        )

    app_instance.include_router(api_router)
    return app_instance


_default_app: FastAPI | None = None


def __getattr__(name: str) -> Any:
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
