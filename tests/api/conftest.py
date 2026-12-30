"""Shared fixtures for API / REST tests."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trishul_agent_hub.app import create_app
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService, generate_token, hash_token
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.domain.tasks import TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.settings import HubSettings
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)
TRISHUL_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "trishul"


@dataclass
class Who:
    """A node with a token and a client that sends it."""

    client: TestClient
    node_id: str
    token: str


@dataclass
class ApiEnv:
    app: FastAPI
    client: TestClient
    store: Store
    clock: FakeClock
    ids: IdFactory
    settings: HubSettings
    config: ProjectConfig
    owner_id: str
    policy_id: str
    project_id: str
    task_service: TaskService
    artifact_service: ArtifactService
    owner_token: str
    nodes: NodeService
    tokens: TokenService

    def bare_client(self) -> TestClient:
        """A client that sends no credential."""
        return TestClient(self.app)

    def client_with(self, token: str) -> TestClient:
        return TestClient(self.app, headers={"Authorization": f"Bearer {token}"})

    def add_node(
        self,
        identity: str,
        kind: str = "specialist",
        provider: str | None = "codex",
        role: str | None = "core-engineer",
    ) -> Who:
        node = self.nodes.create_node(self.owner_id, identity, kind, provider, role, uuid4().hex)
        token = generate_token()
        self.tokens.issue_token(self.owner_id, node.id, hash_token(token), uuid4().hex)
        return Who(self.client_with(token), node.id, token)


@pytest.fixture
def api_env(tmp_path: Path) -> Iterator[ApiEnv]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "hub.db"

    clock = FakeClock(START, timedelta(seconds=1))
    ids = IdFactory(clock)
    store = Store(db_path)
    migrate(store, ids, clock)

    config = load_project(TRISHUL_DIR)
    settings = HubSettings(
        data_dir=data_dir,
        project_dir=TRISHUL_DIR,
        max_artifact_bytes=1024 * 1024,
    )

    with store.read() as rx:
        owner_row = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
        policy_row = rx.fetchone("SELECT id FROM nodes WHERE identity = 'policy'")
    assert owner_row is not None and policy_row is not None
    owner_id = owner_row["id"]
    policy_id = policy_row["id"]

    project_id = ids.new()
    with store.write() as tx:
        tx.execute(
            "INSERT INTO projects (id, name, created_at) VALUES (?, ?, '2026-10-26T10:00:00.000Z')",
            (project_id, config.project.name),
        )

    task_service = TaskService(store, clock, ids)
    artifact_service = ArtifactService(
        store, data_dir, clock, ids, max_artifact_bytes=settings.max_artifact_bytes
    )

    nodes = NodeService(store, clock, ids, config)
    tokens = TokenService(store, clock, ids)
    owner_token = generate_token()
    tokens.issue_token(owner_id, owner_id, hash_token(owner_token), uuid4().hex)

    app = create_app(settings, config, store=store, clock=clock, ids=ids)
    client = TestClient(app, headers={"Authorization": f"Bearer {owner_token}"})

    yield ApiEnv(
        app=app,
        client=client,
        store=store,
        clock=clock,
        ids=ids,
        settings=settings,
        config=config,
        owner_id=owner_id,
        policy_id=policy_id,
        project_id=project_id,
        task_service=task_service,
        artifact_service=artifact_service,
        owner_token=owner_token,
        nodes=nodes,
        tokens=tokens,
    )
    store.close()
