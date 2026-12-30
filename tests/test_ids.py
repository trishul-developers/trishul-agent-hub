"""Tests for UUIDv7 generation, monotonicity, and inspection."""

import concurrent.futures
import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory, parse_uuid7_ms

_UUID7_REGEX = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def test_uuid7_layout() -> None:
    """UUIDv7 conforms to RFC 9562 §5.7 layout, variant, version, and formatting."""
    factory = IdFactory()
    for _ in range(50):
        val = factory.new()
        # Canonical lowercase hyphenated string
        assert val == val.lower()
        assert len(val) == 36
        assert _UUID7_REGEX.match(val) is not None

        # Standard UUID parsing
        u = uuid.UUID(val)
        assert u.version == 7
        assert u.variant == uuid.RFC_4122

        # Bit level checks
        int_val = u.int
        assert (int_val >> 76) & 0xF == 7  # 4-bit version 0111
        assert (int_val >> 62) & 0x3 == 0b10  # 2-bit variant 10


def test_monotonic_tight_loop() -> None:
    """A1.11: 10,000 ids in a tight loop are strictly increasing as strings and ints."""
    factory = IdFactory()
    count = 10_000
    ids = [factory.new() for _ in range(count)]

    # Strictly increasing as strings
    for i in range(count - 1):
        assert ids[i] < ids[i + 1]

    # Strictly increasing as integers
    ints = [uuid.UUID(uid).int for uid in ids]
    for i in range(count - 1):
        assert ints[i] < ints[i + 1]


def test_monotonic_with_frozen_clock() -> None:
    """1,000 ids generated with a frozen clock are strictly increasing with identical ms."""
    start = datetime(2026, 10, 27, 12, 0, 0, 500000, tzinfo=UTC)
    clock = FakeClock(start, step=timedelta(0))
    factory = IdFactory(clock=clock)

    count = 1_000
    ids = [factory.new() for _ in range(count)]

    # Strictly increasing
    for i in range(count - 1):
        assert ids[i] < ids[i + 1]
        assert uuid.UUID(ids[i]).int < uuid.UUID(ids[i + 1]).int

    # All share the exact same embedded millisecond timestamp
    expected_ms = int(start.timestamp() * 1000)
    for uid in ids:
        assert parse_uuid7_ms(uid) == expected_ms


def test_clock_going_backwards() -> None:
    """Ids remain strictly increasing even when the clock jumps backwards."""
    start = datetime(2026, 10, 27, 12, 0, 10, 0, tzinfo=UTC)
    clock = FakeClock(start, step=timedelta(0))
    factory = IdFactory(clock=clock)

    id1 = factory.new()

    # Step clock backwards by 5 seconds
    clock.advance(timedelta(seconds=-5))
    id2 = factory.new()

    assert id1 < id2
    assert uuid.UUID(id1).int < uuid.UUID(id2).int

    # Further backwards jumps
    clock.advance(timedelta(seconds=-10))
    ids = [id1, id2]
    for _ in range(50):
        clock.advance(timedelta(milliseconds=-100))
        ids.append(factory.new())

    for i in range(len(ids) - 1):
        assert ids[i] < ids[i + 1]
        assert uuid.UUID(ids[i]).int < uuid.UUID(ids[i + 1]).int


def test_threads() -> None:
    """4 threads generating 2,500 ids each produce 10,000 globally unique ids."""
    factory = IdFactory()
    threads_count = 4
    ids_per_thread = 2_500

    def generate_batch() -> list[str]:
        return [factory.new() for _ in range(ids_per_thread)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=threads_count) as executor:
        futures = [executor.submit(generate_batch) for _ in range(threads_count)]
        all_ids: list[str] = []
        for future in futures:
            all_ids.extend(future.result())

    assert len(all_ids) == threads_count * ids_per_thread
    assert len(set(all_ids)) == len(all_ids)


def test_parse_uuid7_ms() -> None:
    """parse_uuid7_ms extracts milliseconds and rejects non-v7 UUIDs or invalid strings."""
    start = datetime(2026, 10, 27, 15, 4, 30, 123000, tzinfo=UTC)
    clock = FakeClock(start)
    factory = IdFactory(clock=clock)

    uid = factory.new()
    expected_ms = int(start.timestamp() * 1000)
    assert parse_uuid7_ms(uid) == expected_ms

    # Rejects UUIDv4
    v4_uid = str(uuid.uuid4())
    with pytest.raises(ValueError, match="Not a UUIDv7"):
        parse_uuid7_ms(v4_uid)

    # Rejects invalid UUID strings
    with pytest.raises(ValueError):
        parse_uuid7_ms("not-a-uuid")


def test_counter_overflow_advances_ms() -> None:
    """When the 74-bit random counter overflows, ms advances by 1 and sequence stays monotonic."""
    start = datetime(2026, 10, 27, 12, 0, 0, 0, tzinfo=UTC)
    clock = FakeClock(start, step=timedelta(0))
    factory = IdFactory(clock=clock)

    # Force internal state near 74-bit overflow
    id1 = factory.new()
    int1 = uuid.UUID(id1).int
    ms1 = parse_uuid7_ms(id1)

    # Set counter to max 74-bit value
    with factory._lock:
        factory._last_rand = (1 << 74) - 1

    id2 = factory.new()
    int2 = uuid.UUID(id2).int
    ms2 = parse_uuid7_ms(id2)

    assert ms2 == ms1 + 1
    assert int2 > int1
    assert id2 > id1
