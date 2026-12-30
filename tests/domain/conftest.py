"""Shared fixtures for domain tests: a migrated store, injected clock/ids and a task service."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.tasks import Task, TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)


@dataclass
class Env:
    store: Store
    clock: FakeClock
    ids: IdFactory
    svc: TaskService
    owner: str
    policy: str
    project: str

    def new_task(self, title: str = "t", **kw: object) -> Task:
        fields = TaskFields(
            kind="impl", title=title, objective="do it", acceptance=["it works"], risk_tier="low", **kw
        )  # type: ignore[arg-type]
        return self.svc.create_task(self.owner, self.project, fields, idempotency_key=uuid4().hex)

    def node(self, identity: str, kind: str = "specialist", provider: str | None = "p") -> str:
        node_id = self.ids.new()
        with self.store.write() as tx:
            tx.execute(
                "INSERT INTO nodes (id, identity, kind, provider, created_at) VALUES (?, ?, ?, ?, ?)",
                (node_id, identity, kind, provider, "2026-10-26T10:00:00.000Z"),
            )
        return node_id

    def owner_of(self, task_id: str) -> str:
        """The actor for attempt operations: the task owner, or a runtime node for unowned tasks."""
        owner = self.raw_task(task_id)["owner_node"]
        if isinstance(owner, str):
            return owner
        with self.store.read() as rx:
            row = rx.fetchone("SELECT id FROM nodes WHERE identity = 'test-runtime'")
        return str(row["id"]) if row is not None else self.node("test-runtime", kind="runtime")

    def events(
        self, entity: str | None = None, entity_id: str | None = None
    ) -> list[tuple[str, dict[str, object]]]:
        from trishul_agent_hub.domain.events import read_events

        with self.store.read() as rx:
            page = read_events(rx, 0, entity=entity, entity_id=entity_id, limit=10_000)
        return [(e.type, e.details) for e in page.events]

    def count(self, table: str) -> int:
        with self.store.read() as rx:
            row = rx.fetchone(f"SELECT COUNT(*) AS c FROM {table}")
        assert row is not None
        return int(row["c"])

    def raw_task(self, task_id: str) -> dict[str, object]:
        with self.store.read() as rx:
            row = rx.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
        assert row is not None
        return dict(row)

    def to_ready(self, task: Task) -> Task:
        return self.svc.transition(self.owner, task.id, "READY", task.version, idempotency_key=uuid4().hex)

    def to_running(self, task: Task) -> Task:
        ready = self.to_ready(task) if task.status == "DRAFT" else task
        worker = self.node(f"worker-{task.id[-6:]}")
        assigned = self.svc.assign(
            self.owner, ready.id, worker, "p", ready.version, idempotency_key=uuid4().hex
        )
        return self.svc.start_attempt(
            worker, assigned.id, "s1", assigned.version, idempotency_key=uuid4().hex
        ).task

    def to_awaiting_review(self, task: Task, revision: str = "rev1") -> Task:
        running = self.to_running(task)
        attempt = self.svc.get_attempts(running.id)[-1]
        assert running.owner_node is not None
        return self.svc.submit_candidate(
            running.owner_node,
            running.id,
            attempt.id,
            revision,
            running.version,
            idempotency_key=uuid4().hex,
        ).task

    def to_accepted(self, task: Task) -> Task:
        t = self.to_awaiting_review(task)
        reviews = ReviewService(self.store, self.clock, self.ids, self.svc, ())
        return reviews.accept_task(
            self.owner, t.id, "rev1", t.version, override_reason="test", idempotency_key=self.ids.new()
        )


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    clock = FakeClock(START, timedelta(seconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    with store.read() as rx:
        owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
        policy = rx.fetchone("SELECT id FROM nodes WHERE identity = 'policy'")
    assert owner is not None and policy is not None
    project = ids.new()
    with store.write() as tx:
        tx.execute(
            "INSERT INTO projects (id, name, created_at) VALUES (?, 'p', '2026-10-26T10:00:00.000Z')",
            (project,),
        )
    yield Env(store, clock, ids, TaskService(store, clock, ids), owner["id"], policy["id"], project)
    store.close()
