"""Shared fixtures for auth tests: a migrated store with node, token and task services."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService, generate_token, hash_token
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.events import read_events
from trishul_agent_hub.domain.tasks import Task, TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)
TRISHUL_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "trishul"
SUBTASK_ROLES = {"core-engineer": ("implement", "subtask")}


@dataclass
class AuthEnv:
    store: Store
    clock: FakeClock
    ids: IdFactory
    config: ProjectConfig
    nodes: NodeService
    tokens: TokenService
    tasks: TaskService
    owner: str
    policy: str
    project: str

    def node(
        self,
        identity: str,
        kind: str = "specialist",
        provider: str | None = "codex",
        role: str | None = "core-engineer",
    ) -> str:
        return self.nodes.create_node(self.owner, identity, kind, provider, role, uuid4().hex).id

    def issue(self, node: str, key: str | None = None) -> str:
        """Issue a fresh client-generated token to ``node`` as the owner; returns the plaintext."""
        token = generate_token()
        self.tokens.issue_token(self.owner, node, hash_token(token), key or uuid4().hex)
        return token

    def task(self, actor: str | None = None, **kw: object) -> Task:
        fields = TaskFields(
            kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2", **kw
        )  # type: ignore[arg-type]
        return self.tasks.create_task(actor or self.owner, self.project, fields, idempotency_key=uuid4().hex)

    def ready(self, task: Task) -> Task:
        return self.tasks.transition(self.owner, task.id, "READY", task.version, idempotency_key=uuid4().hex)

    def assigned(self, owner_node: str, provider: str = "codex") -> Task:
        t = self.ready(self.task())
        return self.tasks.assign(
            self.owner, t.id, owner_node, provider, t.version, idempotency_key=uuid4().hex
        )

    def running(self, owner_node: str) -> Task:
        t = self.assigned(owner_node)
        return self.tasks.start_attempt(owner_node, t.id, None, t.version, idempotency_key=uuid4().hex).task

    def events(self) -> list[tuple[str, str, str, dict[str, object]]]:
        with self.store.read() as rx:
            page = read_events(rx, 0, limit=10_000)
        return [(e.type, e.entity, e.actor_node, e.details) for e in page.events]

    def count(self, table: str) -> int:
        with self.store.read() as rx:
            row = rx.fetchone(f"SELECT COUNT(*) AS c FROM {table}")
        assert row is not None
        return int(row["c"])


@pytest.fixture
def auth_env(tmp_path: Path) -> Iterator[AuthEnv]:
    clock = FakeClock(START, timedelta(seconds=1))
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
    yield AuthEnv(
        store=store,
        clock=clock,
        ids=ids,
        config=config,
        nodes=NodeService(store, clock, ids, config),
        tokens=TokenService(store, clock, ids),
        tasks=TaskService(store, clock, ids, roles=SUBTASK_ROLES),
        owner=owner["id"],
        policy=policy["id"],
        project=project,
    )
    store.close()
