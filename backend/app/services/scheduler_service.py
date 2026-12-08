from __future__ import annotations

from typing import Callable
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.clock import Clock, SHANGHAI_TZ, format_shanghai_iso
from app.services.settings_service import SettingsService


class SchedulerService:
    """APScheduler staggered daily scan coordinator (Asia/Shanghai) with instant hot-reload."""

    PLATFORMS: tuple[str, ...] = ("douyin", "xhs", "youtube")

    def __init__(
        self,
        settings_service: SettingsService,
        clock: Clock,
        on_scheduled_scan: Callable[[str], None],
        on_periodic_maintenance: Callable[[], None] | None = None,
    ) -> None:
        self._settings = settings_service
        self._clock = clock
        self._on_scheduled_scan = on_scheduled_scan
        self._on_periodic_maintenance = on_periodic_maintenance
        self._scheduler = BackgroundScheduler(timezone=SHANGHAI_TZ)
        self._started = False

    def start(self) -> None:
        if not self._started:
            self._scheduler.start(paused=False)
            self._started = True
        self.reload_from_settings()
        if self._on_periodic_maintenance is not None:
            self._scheduler.add_job(
                self._on_periodic_maintenance,
                trigger="interval",
                seconds=30,
                id="periodic_maintenance",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False

    def reload_from_settings(self) -> dict[str, str | None]:
        """Apply or hot-reload scan_schedule from app_settings('system_config')."""
        cfg = self._settings.get_system_config()
        sched_cfg = cfg.get("scan_schedule") or {}
        enabled = bool(sched_cfg.get("enabled", True))

        for plat in self.PLATFORMS:
            job_id = f"scan_{plat}"
            if not enabled:
                if self._scheduler.get_job(job_id):
                    self._scheduler.remove_job(job_id)
                continue

            hhmm = str(sched_cfg.get(plat) or "20:00")
            hour_s, min_s = hhmm.split(":", 1)
            trigger = CronTrigger(hour=int(hour_s), minute=int(min_s), second=0, timezone=SHANGHAI_TZ)
            self._scheduler.add_job(
                self._trigger_platform_scan,
                trigger=trigger,
                args=[plat],
                id=job_id,
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )

        return self.get_next_scheduled_runs()

    def _trigger_platform_scan(self, platform: str) -> None:
        self._on_scheduled_scan(f"platform:{platform}")

    def get_next_scheduled_runs(self) -> dict[str, str | None]:
        """Evaluate each active APScheduler job's CronTrigger relative to `self._clock.now_shanghai()`."""
        now_dt = self._clock.now_shanghai()
        out: dict[str, str | None] = {}
        for plat in self.PLATFORMS:
            job = self._scheduler.get_job(f"scan_{plat}")
            if job is None:
                out[plat] = None
            else:
                nxt = job.trigger.get_next_fire_time(None, now_dt)
                out[plat] = format_shanghai_iso(nxt) if nxt is not None else None
        return out
