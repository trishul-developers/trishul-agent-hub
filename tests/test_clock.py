"""Tests for injected clock and ISO-8601 UTC timestamp formatting/parsing."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from trishul_agent_hub.clock import FakeClock, SystemClock, format_ts, parse_ts


def test_format_parse_round_trip() -> None:
    """Format and parse round trip preserves millisecond precision in UTC."""
    # Exact milliseconds
    dt1 = datetime(2026, 10, 27, 15, 4, 30, 123000, tzinfo=UTC)
    s1 = format_ts(dt1)
    assert s1 == "2026-10-27T15:04:30.123Z"
    parsed1 = parse_ts(s1)
    assert parsed1 == dt1
    assert parsed1.tzinfo == UTC

    # .000Z boundary
    dt_zero = datetime(2026, 1, 1, 0, 0, 0, 0, tzinfo=UTC)
    s_zero = format_ts(dt_zero)
    assert s_zero == "2026-01-01T00:00:00.000Z"
    assert parse_ts(s_zero) == dt_zero

    # .999Z boundary
    dt_999 = datetime(2026, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)
    s_999 = format_ts(dt_999)
    assert s_999 == "2026-12-31T23:59:59.999Z"
    assert parse_ts(s_999) == dt_999

    # Truncation of microseconds (not rounded up)
    dt_trunc = datetime(2026, 10, 27, 15, 4, 30, 123999, tzinfo=UTC)
    s_trunc = format_ts(dt_trunc)
    assert s_trunc == "2026-10-27T15:04:30.123Z"
    parsed_trunc = parse_ts(s_trunc)
    assert parsed_trunc == datetime(2026, 10, 27, 15, 4, 30, 123000, tzinfo=UTC)

    # Non-UTC timezone is converted to UTC
    tz_plus_5 = timezone(timedelta(hours=5, minutes=30))
    dt_offset = datetime(2026, 10, 27, 20, 34, 30, 123000, tzinfo=tz_plus_5)
    s_offset = format_ts(dt_offset)
    assert s_offset == "2026-10-27T15:04:30.123Z"
    assert parse_ts(s_offset) == datetime(2026, 10, 27, 15, 4, 30, 123000, tzinfo=UTC)


def test_rejects_naive_and_bad_formats() -> None:
    """format_ts rejects naive datetimes; parse_ts rejects non-conforming formats."""
    # format_ts rejects naive datetime
    naive_dt = datetime(2026, 10, 27, 15, 4, 30, 123000)
    with pytest.raises(ValueError, match="timezone-aware"):
        format_ts(naive_dt)

    # parse_ts rejects +00:00 suffix
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30.123+00:00")

    # parse_ts rejects offset suffixes
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30.123-05:00")

    # parse_ts rejects 6 fractional digits
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30.123456Z")

    # parse_ts rejects missing fractional digits
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30Z")

    # parse_ts rejects 2 fractional digits
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30.12Z")

    # parse_ts rejects missing Z
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T15:04:30.123")

    # parse_ts rejects invalid calendar dates
    with pytest.raises(ValueError):
        parse_ts("2026-02-30T15:04:30.123Z")

    with pytest.raises(ValueError):
        parse_ts("2026-13-01T15:04:30.123Z")

    # parse_ts rejects invalid time values
    with pytest.raises(ValueError):
        parse_ts("2026-10-27T25:04:30.123Z")

    # parse_ts rejects garbage strings
    with pytest.raises(ValueError):
        parse_ts("not-a-timestamp")


def test_fake_clock_step_and_advance() -> None:
    """FakeClock supports stepping on now(), advance(), and set()."""
    start = datetime(2026, 10, 27, 12, 0, 0, 0, tzinfo=UTC)
    step = timedelta(seconds=1)
    clock = FakeClock(start, step=step)

    # now() returns current then advances by step
    t0 = clock.now()
    assert t0 == start
    t1 = clock.now()
    assert t1 == start + timedelta(seconds=1)
    t2 = clock.now()
    assert t2 == start + timedelta(seconds=2)

    # advance() shifts current time
    clock.advance(timedelta(seconds=10))
    t3 = clock.now()
    assert t3 == start + timedelta(seconds=13)

    # set() updates current time
    new_time = datetime(2026, 12, 1, 0, 0, 0, 0, tzinfo=UTC)
    clock.set(new_time)
    t4 = clock.now()
    assert t4 == new_time
    assert clock.now() == new_time + timedelta(seconds=1)

    # Rejection of naive datetimes in __init__ and set()
    naive_dt = datetime(2026, 10, 27, 12, 0, 0)
    with pytest.raises(ValueError, match="timezone-aware"):
        FakeClock(naive_dt)

    with pytest.raises(ValueError, match="timezone-aware"):
        clock.set(naive_dt)


def test_system_clock() -> None:
    """SystemClock returns timezone-aware UTC datetime close to system time."""
    clock = SystemClock()
    t = clock.now()
    assert t.tzinfo == UTC
    now_utc = datetime.now(UTC)
    assert abs((t - now_utc).total_seconds()) < 1.0
