"""M2 `inbox_wait` in isolation: wake-ups, the bounded re-check, the timeout and the waiting flag."""

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.inbox_wait import InboxSignal, count_visible
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate


def test_a_notification_wakes_the_waiter_before_the_recheck() -> None:
    signal = InboxSignal()
    counts = iter([0, 1])

    async def scenario() -> tuple[int, float]:
        async def wake_later() -> None:
            await asyncio.sleep(0.05)
            signal.notify()

        waker = asyncio.create_task(wake_later())
        result = await signal.wait_for_mail("node-a", lambda: next(counts), 10, recheck_seconds=30)
        await waker
        return result

    pending, waited = asyncio.run(scenario())
    assert pending == 1
    assert waited < 5


def test_the_bounded_recheck_catches_mail_that_arrived_without_a_notice() -> None:
    signal = InboxSignal()
    counts = iter([0, 1])

    pending, waited = asyncio.run(
        signal.wait_for_mail("node-a", lambda: next(counts), 10, recheck_seconds=0.05)
    )
    assert pending == 1
    assert waited < 5


def test_the_timeout_returns_zero_when_nothing_arrives() -> None:
    signal = InboxSignal()

    pending, waited = asyncio.run(signal.wait_for_mail("node-a", lambda: 0, 0.3, recheck_seconds=0.05))
    assert pending == 0
    assert waited >= 0.29


def test_the_waiting_flag_is_set_only_while_waiting() -> None:
    signal = InboxSignal()
    seen: list[bool] = []

    def pending() -> int:
        seen.append(signal.is_waiting("node-a"))
        return 0

    asyncio.run(signal.wait_for_mail("node-a", pending, 0.1, recheck_seconds=0.05))
    assert seen and all(seen)
    assert not signal.is_waiting("node-a")


def test_a_waiter_holds_no_write_lock(tmp_path: Path) -> None:
    """A commit made while a waiter is blocked completes at once: waiting never holds a transaction."""
    clock = FakeClock(datetime(2026, 10, 26, 10, 0, tzinfo=UTC), timedelta(seconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    try:
        migrate(store, ids, clock)
        signal = InboxSignal()
        store.add_commit_listener(signal.notify)
        commit_took: list[float] = []

        def commit_during_wait() -> None:
            time.sleep(0.2)
            started = time.monotonic()
            with store.write() as tx:
                tx.execute("UPDATE nodes SET role = role WHERE 0")
            commit_took.append(time.monotonic() - started)

        writer = threading.Thread(target=commit_during_wait)
        writer.start()
        result = asyncio.run(
            signal.wait_for_mail(
                "node-a",
                lambda: count_visible(store, clock, "node-a"),
                2,
                recheck_seconds=0.05,
            )
        )
        writer.join(timeout=10)
        assert result[0] == 0
        assert commit_took and commit_took[0] < 1
    finally:
        store.close()
