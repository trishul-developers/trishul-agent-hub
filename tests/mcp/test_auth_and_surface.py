"""A3.1, A3.2 and A3.7 (health): authentication in front of MCP and the exact tool list."""

import httpx

from tests.mcp.conftest import ApiEnv, LiveServer, client_for
from trishul_agent_hub.mcp.tools import TOOL_NAMES

EXPECTED_TOOLS = {
    "whoami",
    "session_join",
    "session_leave",
    "inbox_wait",
    "task_list",
    "task_get",
    "task_create",
    "task_assign",
    "task_set_participants",
    "task_transition",
    "attempt_start",
    "attempt_submit_candidate",
    "attempt_fail",
    "message_send",
    "message_status",
    "inbox_receive",
    "message_ack",
    "message_extend",
    "escalate",
    "escalation_list",
    "escalation_resolve",
    "events_read",
    "artifact_publish",
    "artifact_get",
    "review_submit",
    "review_list",
    "task_accept",
    "catalog_get",
    "catalog_validate",
    "catalog_apply",
    "agent_create",
    "agent_update",
    "agent_pause",
    "agent_resume",
    "agent_retire",
    "agent_list",
    "agent_get",
    "session_list",
    "session_archive",
    "provider_status",
    "provider_set",
    "task_route",
    "project_register",
    "project_list",
    "project_update",
    "project_remove",
    "role_define",
    "role_list",
    "participant_list",
    "participant_add",
    "participant_remove",
}
_CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "task_create", "arguments": {}},
}
_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _event_count(env: ApiEnv) -> int:
    with env.store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS n FROM events")
    assert row is not None
    return int(row["n"])


def test_a3_1_missing_unknown_or_revoked_token_is_401_and_runs_nothing(
    api_env: ApiEnv, live: LiveServer
) -> None:
    env = api_env
    worker = env.add_node("agent.core-engineer.1")
    env.tokens.revoke(env.owner_id, worker.node_id, "revoke-worker")
    before = _event_count(env)
    for headers in (
        {},
        {"Authorization": "Bearer hub_not-a-real-token"},
        {"Authorization": f"Bearer {worker.token}"},  # revoked
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
    ):
        res = httpx.post(f"{live.url}/mcp", json=_CALL, headers={**_HEADERS, **headers})
        assert res.status_code == 401, headers
        assert res.json()["error"] == "unauthenticated"
        assert res.headers["www-authenticate"] == "Bearer"
    assert _event_count(env) == before


def test_a3_2_tools_list_is_exactly_the_table(api_env: ApiEnv, live: LiveServer) -> None:
    names = client_for(live, api_env.owner_token).tool_names()
    assert set(names) == EXPECTED_TOOLS and len(names) == len(EXPECTED_TOOLS)
    assert set(TOOL_NAMES) == EXPECTED_TOOLS


def test_a3_7_health_is_unchanged(api_env: ApiEnv, live: LiveServer) -> None:
    res = httpx.get(f"{live.url}/health")
    assert res.status_code == 200
    assert set(res.json()) == {"status", "version", "project", "config_hash", "database"}


def test_task_tools_require_nonblank_keys(api_env: ApiEnv, live: LiveServer) -> None:
    import asyncio

    import httpx2
    from mcp.client import Client
    from mcp.client.streamable_http import streamable_http_client

    client = client_for(live, api_env.owner_token)
    calls = (
        (
            "task_create",
            {"title": "T", "objective": "O", "acceptance": [], "kind": "impl", "risk_tier": "low"},
        ),
        ("task_assign", {"task_id": "missing", "owner_identity": "missing", "expected_version": 1}),
        ("task_set_participants", {"task_id": "missing", "identities": [], "expected_version": 1}),
        ("task_transition", {"task_id": "missing", "to": "READY", "expected_version": 1}),
        ("attempt_start", {"task_id": "missing", "expected_version": 1}),
        (
            "attempt_submit_candidate",
            {"task_id": "missing", "attempt_id": "x", "revision": "r", "expected_version": 1},
        ),
        ("attempt_fail", {"task_id": "missing", "attempt_id": "x", "reason": "r", "expected_version": 1}),
    )

    async def missing_key(name: str, args: dict[str, object]) -> bool:
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {api_env.owner_token}"})
        async with http, Client(streamable_http_client(f"{live.url}/mcp", http_client=http)) as mcp:
            return bool((await mcp.call_tool(name, args)).is_error)

    for name, args in calls:
        assert asyncio.run(missing_key(name, args))
        reply = client.call(name, **args, idempotency_key="  ")
        assert reply.is_error and reply.data["error"] == "validation_error"
