"""AV.13 and the P6b MCP tools: whoami protocol and card, controller notice, task-less escalations."""

import secrets
from typing import Any
from uuid import uuid4

import yaml

from tests.agent_helpers import CORE_PROFILE, new_agent, new_runner, post, start_run
from tests.mcp.conftest import ENGINEER, ApiEnv, LiveServer, client_for
from tests.mcp.test_demo_p3 import setup_team


def test_av13_whoami_returns_protocol_card_and_project(api_env: ApiEnv, live: LiveServer) -> None:
    team = setup_team(api_env, live)

    me = team["engineer"].ok("whoami")

    assert me["identity"] == ENGINEER and me["role"] == "core-engineer"
    assert me["project"] == api_env.config.project.name
    assert isinstance(me["protocol"], str) and "inbox" in me["protocol"].lower()
    assert me["role_card"] and me["role_card"] == api_env.config.cards["cards/core-engineer.md"]
    assert len(me["open_tasks"]) == 1
    assert me["run_id"] is None
    controller = team["controller"].ok("whoami")
    assert controller["protocol"] == me["protocol"]


def test_av13_a_run_token_identifies_the_agent_and_its_run(api_env: ApiEnv, live: LiveServer) -> None:
    runner = new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    run = start_run(runner, "agent.core-engineer.1").json()

    me = client_for(live, run["token"]).ok("whoami")

    assert me["identity"] == "agent.core-engineer.1"
    assert me["run_id"] == run["run_id"]
    assert me["role_card"]


def test_av13_review_approval_sends_the_controller_a_ready_to_accept_notice(
    api_env: ApiEnv, live: LiveServer
) -> None:
    team = setup_team(api_env, live)
    task = team["task"]
    started = team["engineer"].ok(
        "attempt_start", task_id=task["id"], expected_version=task["version"], idempotency_key=uuid4().hex
    )
    submitted = team["engineer"].ok(
        "attempt_submit_candidate",
        task_id=task["id"],
        attempt_id=started["attempt"]["id"],
        revision="rev1",
        expected_version=started["task"]["version"],
        idempotency_key=uuid4().hex,
    )
    assert team["controller"].ok("inbox_receive")["deliveries"] == []

    approved = team["reviewer"].ok(
        "review_submit",
        task_id=task["id"],
        revision="rev1",
        verdict="approve",
        summary="fine",
        expected_version=submitted["task"]["version"],
        idempotency_key=uuid4().hex,
    )

    assert approved["review"]["verdict"] == "approve"
    (delivery,) = team["controller"].ok("inbox_receive")["deliveries"]
    message = delivery["message"]
    assert message["type"] == "status_notice" and message["task_id"] == task["id"]
    assert message["body"]["notice"] == "ready_to_accept" and message["body"]["revision"] == "rev1"
    assert message["sender_node"] == team["ids"]["reviewer"]


def test_av13_changes_requested_sends_the_controller_no_notice(api_env: ApiEnv, live: LiveServer) -> None:
    team = setup_team(api_env, live)
    task = team["task"]
    started = team["engineer"].ok(
        "attempt_start", task_id=task["id"], expected_version=task["version"], idempotency_key=uuid4().hex
    )
    submitted = team["engineer"].ok(
        "attempt_submit_candidate",
        task_id=task["id"],
        attempt_id=started["attempt"]["id"],
        revision="rev1",
        expected_version=started["task"]["version"],
        idempotency_key=uuid4().hex,
    )
    team["reviewer"].ok(
        "review_submit",
        task_id=task["id"],
        revision="rev1",
        verdict="changes_requested",
        summary="no",
        findings=[{"severity": "major", "text": "bad"}],
        expected_version=submitted["task"]["version"],
        idempotency_key=uuid4().hex,
    )

    assert team["controller"].ok("inbox_receive")["deliveries"] == []


def _raise_task_less(env: ApiEnv) -> str:
    controller = env.add_node("agent.controller.7", kind="controller", provider="claude", role=None)
    live = env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"]["providers.yaml"])
    data["providers"]["claude"]["daily_runs"] = 41
    denied = post(
        controller.client,
        "/v1/catalog/apply",
        {
            "files": {"providers.yaml": yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "x",
        },
    )
    assert denied.status_code == 403
    return str(denied.json()["details"]["escalation_id"])


def test_av13_task_less_escalation_reaches_the_owner_inbox_and_nobody_else(
    api_env: ApiEnv, live: LiveServer
) -> None:
    team = setup_team(api_env, live)
    escalation_id = _raise_task_less(api_env)

    owner_client = client_for(live, api_env.owner_token)
    owner = owner_client.ok("inbox_receive")["deliveries"]

    assert len(owner) == 1
    message = owner[0]["message"]
    assert message["task_id"] is None and message["type"] == "escalation"
    assert escalation_id in str(message["body"])
    assert team["engineer"].ok("inbox_receive")["deliveries"] == []
    assert team["reviewer"].ok("inbox_receive")["deliveries"] == []
    owner_client.ok("message_ack", delivery_id=owner[0]["delivery_id"], claim_token=owner[0]["claim_token"])


def test_av13_a_specialist_cannot_read_a_task_less_message(api_env: ApiEnv, live: LiveServer) -> None:
    team = setup_team(api_env, live)
    _raise_task_less(api_env)
    with api_env.store.read() as rx:
        row = rx.fetchone("SELECT message_id FROM deliveries LIMIT 1")
    assert row is not None

    reply = team["engineer"].call("escalation_list")

    assert reply.is_error and reply.data["error"] == "forbidden"
    assert team["engineer"].ok("inbox_receive")["deliveries"] == []


# ------------------------------------------------------------------ the new tools over MCP


def test_agent_and_routing_tools_over_mcp(api_env: ApiEnv, live: LiveServer) -> None:
    new_runner(api_env)
    controller = client_for(live, api_env.add_node("agent.controller.1", "controller", "claude", None).token)

    created = controller.ok(
        "agent_create",
        identity="agent.core-engineer.1",
        role="core-engineer",
        profile=CORE_PROFILE,
        mode="headless",
        runner="runner.a",
        workdir="/work/one",
        idempotency_key=secrets.token_hex(8),
    )
    assert created["identity"] == "agent.core-engineer.1"
    assert [a["identity"] for a in controller.ok("agent_list")] == ["agent.core-engineer.1"]
    assert controller.ok("agent_get", identity="agent.core-engineer.1")["status"] == "active"
    paused = controller.ok(
        "agent_pause",
        identity="agent.core-engineer.1",
        expected_version=created["version"],
        idempotency_key=secrets.token_hex(8),
    )
    assert paused["status"] == "paused"
    resumed = controller.ok(
        "agent_resume",
        identity="agent.core-engineer.1",
        expected_version=paused["version"],
        idempotency_key=secrets.token_hex(8),
    )
    assert resumed["status"] == "active"

    provider = controller.ok(
        "provider_set",
        provider="codex",
        state="paused",
        reason="r",
        expected_version=0,
        idempotency_key=secrets.token_hex(8),
    )
    assert provider["state"] == "paused"
    states = {p["provider"]: p["state"] for p in controller.ok("provider_status")}
    assert states["codex"] == "paused"

    task = controller.ok(
        "task_create",
        title="T",
        objective="O",
        acceptance=["A"],
        kind="implement",
        risk_tier="tier2",
        idempotency_key=secrets.token_hex(8),
    )
    task = controller.ok(
        "task_transition",
        task_id=task["id"],
        to="READY",
        expected_version=task["version"],
        idempotency_key=secrets.token_hex(8),
    )
    refused = controller.call(
        "task_route",
        task_id=task["id"],
        role="core-engineer",
        expected_version=task["version"],
        idempotency_key=secrets.token_hex(8),
    )
    assert refused.is_error and refused.data["error"] == "no_eligible_agent"
    controller.ok(
        "provider_set",
        provider="codex",
        state="available",
        reason="",
        expected_version=1,
        idempotency_key=secrets.token_hex(8),
    )
    routed: Any = controller.ok(
        "task_route",
        task_id=task["id"],
        role="core-engineer",
        expected_version=task["version"],
        idempotency_key=secrets.token_hex(8),
    )
    assert routed["agent"] == "agent.core-engineer.1" and routed["task"]["status"] == "ASSIGNED"
