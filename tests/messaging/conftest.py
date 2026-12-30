"""Shared fixtures for messaging tests: a migrated store, the P2b services and a task with a team."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.events import read_events
from trishul_agent_hub.domain.tasks import Task, TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.escalations import EscalationService
from trishul_agent_hub.messaging.messages import MessageService, SendResult
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)
TEST_CLAIM_KEY = bytes(range(32))
TRISHUL_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "trishul"


@dataclass
class MsgEnv:
    store: Store
    clock: FakeClock
    ids: IdFactory
    config: ProjectConfig
    nodes: NodeService
    tokens: TokenService
    tasks: TaskService
    messages: MessageService
    deliveries: DeliveryService
    escalations: EscalationService
    owner: str
    policy: str
    controller: str
    engineer: str
    reviewer: str
    outsider: str
    task: Task

    def send(
        self,
        actor: str,
        recipient: str,
        type: str = "clarification_request",
        correlation_id: str = "thread-1",
        body: dict[str, Any] | None = None,
        key: str | None = None,
        **kw: Any,
    ) -> SendResult:
        return self.messages.send(
            actor,
            recipient,
            type,
            kw.pop("task_id", self.task.id),
            correlation_id,
            kw.pop("revision", None),
            body if body is not None else {"question": "which way?"},
            kw.pop("expected_response", "answer"),
            idempotency_key=key if key is not None else self.ids.new(),
            **kw,
        )

    def events(self, prefix: str = "") -> list[tuple[str, str, dict[str, Any]]]:
        with self.store.read() as rx:
            page = read_events(rx, 0, limit=100_000)
        return [(e.type, e.actor_node, e.details) for e in page.events if e.type.startswith(prefix)]

    def count(self, table: str, where: str = "1=1") -> int:
        with self.store.read() as rx:
            row = rx.fetchone(f"SELECT COUNT(*) AS c FROM {table} WHERE {where}")
        assert row is not None
        return int(row["c"])

    def row(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        with self.store.read() as rx:
            return rx.fetchone(sql, params)

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self.store.read() as rx:
            return rx.fetchall(sql, params)


def build_env(tmp_path: Path, exchange_limit: int = 3, max_delivery_attempts: int = 5) -> Iterator[MsgEnv]:
    clock = FakeClock(START, timedelta(milliseconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    config = load_project(TRISHUL_DIR)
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
    nodes = NodeService(store, clock, ids, config)
    tasks = TaskService(store, clock, ids)
    owner_id = owner["id"]
    controller = nodes.create_node(
        owner_id, "controller", "controller", "claude", "controller", uuid4().hex
    ).id
    engineer = nodes.create_node(
        owner_id, "agent.core-engineer.1", "specialist", "codex", "core-engineer", uuid4().hex
    ).id
    reviewer = nodes.create_node(
        owner_id, "agent.cross-reviewer.1", "specialist", "claude", "cross-reviewer", uuid4().hex
    ).id
    outsider = nodes.create_node(
        owner_id, "agent.outsider.1", "specialist", "codex", "core-engineer", uuid4().hex
    ).id
    task = tasks.create_task(
        controller,
        project,
        TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=uuid4().hex,
    )
    task = tasks.transition(controller, task.id, "READY", task.version, idempotency_key=uuid4().hex)
    task = tasks.assign(controller, task.id, engineer, "codex", task.version, idempotency_key=uuid4().hex)
    task = tasks.set_participants(controller, task.id, [reviewer], task.version, idempotency_key=uuid4().hex)
    escalations = EscalationService(store, clock, ids)
    yield MsgEnv(
        store=store,
        clock=clock,
        ids=ids,
        config=config,
        nodes=nodes,
        tokens=TokenService(store, clock, ids),
        tasks=tasks,
        messages=MessageService(store, clock, ids, exchange_limit=exchange_limit),
        deliveries=DeliveryService(
            store, clock, ids, max_delivery_attempts=max_delivery_attempts, claim_key=TEST_CLAIM_KEY
        ),
        escalations=escalations,
        owner=owner_id,
        policy=policy["id"],
        controller=controller,
        engineer=engineer,
        reviewer=reviewer,
        outsider=outsider,
        task=task,
    )
    store.close()


@pytest.fixture
def msg_env(tmp_path: Path) -> Iterator[MsgEnv]:
    yield from build_env(tmp_path)
