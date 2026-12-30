"""Waiting for mail (messenger.md section 8): ``inbox_wait`` without holding any transaction.

``InboxSignal.notify`` is the store's commit listener: it runs after every committed write, outside
the write lock, and wakes each waiter on its own event loop. A waiter re-reads the visible
delivery count itself, so a wake-up is only a hint and the bounded re-check covers a missed one.
Nothing here writes to the database, and nothing holds a transaction while it waits (hard rule 2).

The set of nodes that are waiting right now, and when each chat last made a call, are in memory only.
``participant_list`` shows them as diagnostics (``waiting``, ``last_seen_at``) and nothing else
depends on them. Nothing about them is stored, so a read through a chat writes nothing.
"""

import asyncio
import contextlib
import threading
from collections.abc import Callable

from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.store.db import Rx, Store, Tx

RECHECK_SECONDS = 2.0
_VISIBLE_SQL = (
    "SELECT COUNT(*) AS n FROM deliveries WHERE recipient_node = ? "
    "AND state IN ('PENDING', 'CLAIMED') AND visible_after <= ?"
)


def visible_count(db: Rx | Tx, now: str, node_id: str) -> int:
    """How many deliveries the node could claim at ``now`` (what ``inbox_receive`` would see)."""
    row = db.fetchone(_VISIBLE_SQL, (node_id, now))
    assert row is not None
    return int(row["n"])


def count_visible(store: Store, clock: Clock, node_id: str) -> int:
    """``visible_count`` read in its own snapshot, at the clock's time."""
    with store.read() as rx:
        return visible_count(rx, format_ts(clock.now()), node_id)


class InboxSignal:
    """The in-process wake-up for waiters and the set of nodes that are waiting."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._waiting: dict[str, int] = {}
        self._last_seen: dict[str, str] = {}

    def touch(self, node_id: str, when: str) -> None:
        """Record that a chat of this participant made a call at ``when`` (a formatted timestamp)."""
        with self._lock:
            self._last_seen[node_id] = when

    def last_seen_at(self, node_id: str) -> str | None:
        """When a chat of this participant last made a call since this process started, or None."""
        with self._lock:
            return self._last_seen.get(node_id)

    def notify(self) -> None:
        """Wake every waiter. Called by the store after each committed write, from any thread."""
        with self._lock:
            waiters = tuple(self._waiters)
        for loop, event in waiters:
            with contextlib.suppress(RuntimeError):  # the waiter's loop has already closed
                loop.call_soon_threadsafe(event.set)

    def is_waiting(self, node_id: str) -> bool:
        """Whether a waiter for this node is blocked right now."""
        with self._lock:
            return self._waiting.get(node_id, 0) > 0

    async def wait_for_mail(
        self,
        node_id: str,
        pending: Callable[[], int],
        timeout_seconds: float,
        recheck_seconds: float = RECHECK_SECONDS,
    ) -> tuple[int, float]:
        """Wait until ``pending()`` is positive or the timeout passes; returns (count, waited seconds).

        ``pending`` is called in a worker thread, with no transaction held by this module. The event
        is cleared before each count, so a commit that lands during the count is never missed.
        """
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        entry = (loop, event)
        started = loop.time()
        with self._lock:
            self._waiters.add(entry)
            self._waiting[node_id] = self._waiting.get(node_id, 0) + 1
        try:
            while True:
                event.clear()
                count = await asyncio.to_thread(pending)
                if count > 0:
                    return count, round(loop.time() - started, 3)
                remaining = timeout_seconds - (loop.time() - started)
                if remaining <= 0:
                    return 0, round(loop.time() - started, 3)
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, recheck_seconds))
        finally:
            with self._lock:
                self._waiters.discard(entry)
                left = self._waiting.get(node_id, 0) - 1
                if left > 0:
                    self._waiting[node_id] = left
                else:
                    self._waiting.pop(node_id, None)
