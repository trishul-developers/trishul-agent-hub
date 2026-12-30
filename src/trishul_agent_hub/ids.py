"""UUIDv7 factory and inspector per RFC 9562 §5.7.

Per Hard Rule 8:
- Domain code takes an IdFactory and Clock rather than generating UUIDs or times directly.
- This module is the only place in src/ allowed to import uuid.
"""

import secrets
import threading
import uuid
from datetime import UTC, datetime, timedelta

from trishul_agent_hub.clock import Clock, SystemClock

_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS_DELTA = timedelta(milliseconds=1)
_MASK_74 = (1 << 74) - 1
_MASK_62 = (1 << 62) - 1
_MASK_12 = 0xFFF


class IdFactory:
    """Thread-safe UUIDv7 generator providing monotonic ordering.

    Layout (RFC 9562 §5.7):
      - 48 bits: unix_ts_ms (milliseconds since Unix epoch)
      - 4 bits: ver (0111 = 7)
      - 12 bits: rand_a (most significant 12 bits of 74-bit random counter)
      - 2 bits: var (10)
      - 62 bits: rand_b (least significant 62 bits of 74-bit random counter)
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._lock = threading.Lock()
        self._last_ms: int | None = None
        self._last_rand: int = 0

    def new(self) -> str:
        """Generate a new monotonic UUIDv7 string."""
        with self._lock:
            now_dt = self._clock.now()
            if now_dt.tzinfo is None or now_dt.tzinfo.utcoffset(now_dt) is None:
                raise ValueError("Clock returned a naive datetime")
            diff = now_dt.astimezone(UTC) - _UNIX_EPOCH
            now_ms = diff // _MS_DELTA
            if now_ms < 0:
                raise ValueError(f"Timestamp {now_ms} is negative (pre-1970)")

            if self._last_ms is None or now_ms > self._last_ms:
                self._last_ms = now_ms
                self._last_rand = secrets.randbits(74)
            else:
                # now_ms <= self._last_ms: reuse last_ms and increment counter
                self._last_rand += 1
                if self._last_rand >= (1 << 74):
                    self._last_ms += 1
                    self._last_rand = secrets.randbits(74)

            ms = self._last_ms
            rand_74 = self._last_rand

            rand_a = (rand_74 >> 62) & _MASK_12
            rand_b = rand_74 & _MASK_62
            int_val = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
            return str(uuid.UUID(int=int_val))


def parse_uuid7_ms(value: str) -> int:
    """Extract embedded Unix timestamp in milliseconds from a UUIDv7 string.

    Raises:
        ValueError: If value is not a valid UUIDv7 string or has incorrect version/variant.
    """
    try:
        u = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as e:
        raise ValueError(f"Invalid UUID: {value!r}") from e

    if u.version != 7 or u.variant != uuid.RFC_4122:
        raise ValueError(f"Not a UUIDv7: {value!r}")

    return u.int >> 80
