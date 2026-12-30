"""H1.07 events: emit and read_events."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.domain.events import EventLog, read_events
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)


@pytest.fixture
def env(tmp_path: Path) -> Iterator[tuple[Store, EventLog, str]]:
    clock = FakeClock(START, timedelta(seconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    with store.read() as rx:
        row = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
    assert row is not None
    yield store, EventLog(clock, ids), row["id"]
    store.close()


def test_emit_inserts_row_with_clock_id_and_details(env: tuple[Store, EventLog, str]) -> None:
    store, log, actor = env
    with store.write() as tx:
        event_id = log.emit(tx, "task", "t1", "task.created", actor, {"a": 1, "b": ["x"]})
    with store.read() as rx:
        page = read_events(rx, 0)
    assert len(page.events) == 1
    e = page.events[0]
    assert e.id == event_id
    assert (e.entity, e.entity_id, e.type, e.actor_node) == ("task", "t1", "task.created", actor)
    assert e.details == {"a": 1, "b": ["x"]}
    assert e.at.endswith("Z") and e.at.startswith("2026-10-26T10:00:")
    assert page.next_cursor == e.seq


def test_emit_rolls_back_with_the_transaction(env: tuple[Store, EventLog, str]) -> None:
    store, log, actor = env
    with pytest.raises(RuntimeError), store.write() as tx:
        log.emit(tx, "task", "t1", "task.created", actor, {})
        raise RuntimeError("boom")
    with store.read() as rx:
        assert read_events(rx, 0).events == ()


def test_read_events_cursor_order_filters_limit(env: tuple[Store, EventLog, str]) -> None:
    store, log, actor = env
    with store.write() as tx:
        for i in range(5):
            log.emit(tx, "task", "t1" if i % 2 == 0 else "t2", "task.updated", actor, {"i": i})
        log.emit(tx, "attempt", "t1", "attempt.started", actor, {})
    with store.read() as rx:
        everything = read_events(rx, 0)
        assert [e.seq for e in everything.events] == sorted(e.seq for e in everything.events)
        assert len(everything.events) == 6
        assert everything.next_cursor == everything.events[-1].seq

        page1 = read_events(rx, 0, limit=2)
        assert [e.details["i"] for e in page1.events] == [0, 1]
        page2 = read_events(rx, page1.next_cursor, limit=2)
        assert [e.details["i"] for e in page2.events] == [2, 3]

        only_t1 = read_events(rx, 0, entity="task", entity_id="t1")
        assert [e.details["i"] for e in only_t1.events] == [0, 2, 4]
        assert [e.type for e in read_events(rx, 0, entity="attempt").events] == ["attempt.started"]
        assert [e.entity_id for e in read_events(rx, 0, entity_id="t2").events] == ["t2", "t2"]


def test_read_events_empty_keeps_cursor(env: tuple[Store, EventLog, str]) -> None:
    store, log, actor = env
    with store.write() as tx:
        log.emit(tx, "task", "t1", "task.created", actor, {})
    with store.read() as rx:
        last = read_events(rx, 0).next_cursor
        page = read_events(rx, last)
    assert page.events == ()
    assert page.next_cursor == last


def test_read_events_rejects_bad_arguments(env: tuple[Store, EventLog, str]) -> None:
    store, _, _ = env
    with store.read() as rx:
        with pytest.raises(ValueError, match="limit"):
            read_events(rx, 0, limit=0)
        with pytest.raises(ValueError, match="cursor"):
            read_events(rx, -1)
