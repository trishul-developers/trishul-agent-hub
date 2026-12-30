"""Test helpers for agents, runners and runs.

``insert_runner`` and ``insert_agent`` put rows straight into a store (permission and task tests only
need the rows to exist); the REST helpers below go through the real services.
"""

import json
import secrets
from typing import Any

from fastapi.testclient import TestClient

from tests.api.conftest import ApiEnv, Who
from trishul_agent_hub.store.db import Store

STAMP = "2026-10-26T10:00:00.000Z"
CORE_PROFILE = "codex-sol-6.1-high"
CLAUDE_PROFILE = "claude-sonnet-5.5-high"


def insert_runner(
    store: Store, runner_node: str, flavor: str = "posix", roots: list[str] | None = None
) -> None:
    """Record that ``runner_node`` has said hello."""
    with store.write() as tx:
        tx.execute(
            "INSERT INTO runners (node_id, path_flavor, workdir_roots, last_seen_at, version) "
            "VALUES (?, ?, ?, ?, 1)",
            (runner_node, flavor, json.dumps(roots or ["/work"]), STAMP),
        )


def insert_agent(
    store: Store,
    node_id: str,
    runner_node: str | None,
    *,
    profile: str = "p",
    mode: str = "headless",
    workdir: str | None = None,
    status: str = "active",
) -> None:
    """Give the node an ``agents`` row (headless agents need a runner and a workdir)."""
    path = workdir if workdir is not None else (f"/work/{node_id}" if runner_node is not None else None)
    with store.write() as tx:
        tx.execute(
            "INSERT INTO agents (node_id, profile, mode, runner_node, workdir, workdir_key, status, version, "
            "created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (node_id, profile, mode, runner_node, path, path, status, node_id, STAMP, STAMP),
        )


def post(client: TestClient, url: str, body: dict[str, Any], key: str | None = None) -> Any:
    """POST ``body`` under a fresh (or the given) idempotency key."""
    return client.post(url, json=body, headers={"Idempotency-Key": key or secrets.token_hex(16)})


def new_runner(
    env: ApiEnv, identity: str = "runner.a", flavor: str = "posix", roots: list[str] | None = None
) -> Who:
    """A runtime node that has said hello over REST."""
    who = env.add_node(identity, kind="runtime", provider=None, role=None)
    res = who.client.post(
        "/v1/runner/hello", json={"path_flavor": flavor, "workdir_roots": roots or ["/work"]}
    )
    assert res.status_code == 200, res.text
    return who


def new_agent(
    env: ApiEnv,
    runner: str,
    identity: str,
    *,
    role: str = "core-engineer",
    profile: str = CORE_PROFILE,
    workdir: str | None = None,
    mode: str = "headless",
) -> dict[str, Any]:
    """Create an agent as the owner (headless agents are placed on ``runner``)."""
    body: dict[str, Any] = {"identity": identity, "role": role, "profile": profile, "mode": mode}
    if mode == "headless":
        body.update(runner=runner, workdir=workdir or f"/work/{identity}")
    res = post(env.client, "/v1/agents", body)
    assert res.status_code == 201, res.text
    created: dict[str, Any] = res.json()
    return created


def start_run(runner: Who, agent: str, seed: str | None = None, key: str | None = None) -> Any:
    return post(runner.client, "/v1/runs", {"agent": agent, "token_seed": seed or secrets.token_hex(32)}, key)


def finish_run(runner: Who, run_id: str, state: str = "succeeded", **extra: Any) -> Any:
    return post(runner.client, f"/v1/runs/{run_id}/finish", {"state": state, **extra})


def scalar(env: ApiEnv, sql: str, params: tuple[Any, ...] = ()) -> Any:
    with env.store.read() as rx:
        row = rx.fetchone(sql, params)
    assert row is not None
    return row[0]
