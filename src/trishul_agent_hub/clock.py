"""Injected clock protocol and ISO-8601 UTC timestamp formatting/parsing.

Per Hard Rule 8, domain code takes a Clock rather than calling datetime.now() directly.
This module is the only place allowed to call datetime.now() or time.time().
"""

import re
import threading
from datetime import UTC, datetime, timedelta
from typing import Protocol

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _require_aware(dt: datetime, name: str = "datetime") -> datetime:
    """Validate that datetime is timezone-aware and return UTC equivalent."""
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError(f"{name} must be timezone-aware")
    return dt.astimezone(UTC)


class Clock(Protocol):
    """Protocol for injected time providers."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC datetime."""
        ...


class SystemClock:
    """Production clock reading host system time in UTC."""

    def now(self) -> datetime:
        """Return the current system time as timezone-aware UTC."""
        return datetime.now(UTC)


class FakeClock:
    """Deterministic clock for tests with controllable time and stepping."""

    def __init__(self, start: datetime, step: timedelta = timedelta(0)) -> None:
        self._current = _require_aware(start, "start")
        self._step = step
        self._lock = threading.Lock()

    def now(self) -> datetime:
        """Return the current time and advance by step."""
        with self._lock:
            val = self._current
            self._current += self._step
            return val

    def advance(self, delta: timedelta) -> None:
        """Advance the current time by delta."""
        with self._lock:
            self._current += delta

    def set(self, value: datetime) -> None:
        """Set the current time to value."""
        utc_val = _require_aware(value, "value")
        with self._lock:
            self._current = utc_val


def format_ts(dt: datetime) -> str:
    """Format a timezone-aware datetime as ISO-8601 UTC with millisecond precision.

    Format: YYYY-MM-DDTHH:MM:SS.mmmZ (truncated, not rounded).
    """
    utc_dt = _require_aware(dt, "dt")
    ms = utc_dt.microsecond // 1000
    return f"{utc_dt.strftime('%Y-%m-%dT%H:%M:%S')}.{ms:03d}Z"


def parse_ts(s: str) -> datetime:
    """Parse an ISO-8601 UTC string with exact format YYYY-MM-DDTHH:MM:SS.mmmZ.

    Inverse of format_ts. Rejects any other format or timezone representation.
    """
    if not _TS_RE.match(s):
        raise ValueError(f"Invalid timestamp format (expected YYYY-MM-DDTHH:MM:SS.mmmZ): {s!r}")
    try:
        dt = datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError as e:
        raise ValueError(f"Invalid timestamp value: {s!r}") from e
    return dt.replace(tzinfo=UTC)
