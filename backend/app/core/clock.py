from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def format_shanghai_iso(dt: datetime) -> str:
    """Format datetime as fixed-width microsecond ISO-8601 in Asia/Shanghai (+08:00)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    else:
        dt = dt.astimezone(SHANGHAI_TZ)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f") + "+08:00"


def parse_to_shanghai_dt(raw: str | int | float) -> datetime:
    """Parse ISO-8601 string or Unix epoch seconds into Asia/Shanghai datetime."""
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).astimezone(SHANGHAI_TZ)
    s = str(raw).strip()
    if not s:
        raise ValueError("empty_timestamp")
    # Pure numeric string -> epoch seconds
    if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
        return datetime.fromtimestamp(float(s), tz=timezone.utc).astimezone(SHANGHAI_TZ)
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    else:
        dt = dt.astimezone(SHANGHAI_TZ)
    return dt


def normalize_observed_at(raw: str | int | float | None, fallback_iso: str) -> str:
    """Normalize incoming observed_at to fixed-width +08:00 ISO string for lexical comparison."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return fallback_iso
    dt = parse_to_shanghai_dt(raw)
    return format_shanghai_iso(dt)


def shanghai_date_from_iso(iso_ts: str) -> str:
    """Extract YYYY-MM-DD in Asia/Shanghai from a normalized ISO timestamp."""
    dt = parse_to_shanghai_dt(iso_ts)
    return dt.strftime("%Y-%m-%d")


class Clock:
    """Injectable clock defaulting to real wall-clock in Asia/Shanghai."""

    def now_shanghai(self) -> datetime:
        return datetime.now(SHANGHAI_TZ)

    def now_shanghai_iso(self) -> str:
        return format_shanghai_iso(self.now_shanghai())

    def today_shanghai_str(self) -> str:
        return self.now_shanghai().strftime("%Y-%m-%d")

    def plus_minutes_iso(self, minutes: int) -> str:
        return format_shanghai_iso(self.now_shanghai() + timedelta(minutes=minutes))

    def epoch_sec(self) -> int:
        return int(self.now_shanghai().timestamp())


class ManualClock(Clock):
    """Deterministic controllable clock for tests."""

    def __init__(self, initial: str | datetime = "2026-12-09T19:00:00.000000+08:00") -> None:
        if isinstance(initial, datetime):
            self._current = initial.astimezone(SHANGHAI_TZ) if initial.tzinfo else initial.replace(tzinfo=SHANGHAI_TZ)
        else:
            self._current = parse_to_shanghai_dt(initial)

    def now_shanghai(self) -> datetime:
        return self._current

    def set_time(self, value: str | datetime) -> None:
        if isinstance(value, datetime):
            self._current = value.astimezone(SHANGHAI_TZ) if value.tzinfo else value.replace(tzinfo=SHANGHAI_TZ)
        else:
            self._current = parse_to_shanghai_dt(value)

    def advance(self, *, days: int = 0, hours: int = 0, minutes: int = 0, seconds: float = 0.0) -> datetime:
        self._current = self._current + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        return self._current
