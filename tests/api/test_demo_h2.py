"""A2.13: the H2 section 1 demonstration runs as an API test."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient

from tests.api.conftest import ApiEnv
from tests.delivery_helpers import ack_http, receive_http
from trishul_agent_hub.auth.tokens import generate_token, hash_token

ENGINEER = "agent.core-engineer.1"
REVIEWER = "agent.cross-reviewer.1"


def _new_specialist(env: ApiEnv, identity: str, provider: str, role: str) -> tuple[str, TestClient]:
    """Step 2: the owner creates a specialist node and its token over REST."""
    created = env.client.post(
        "/v1/nodes",
        json={"identity": identity, "kind": "specialist", "provider": provider, "role": role},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert created.status_code == 201, created.text
    node_id = created.json()["id"]
    token = generate_token()
    issued = env.client.post(
        f"/v1/nodes/{node_id}/token",
        json={"verifier": hash_token(token)},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert issued.status_code == 200
    return node_id, env.client_with(token)


def _post(client: TestClient, url: str, body: dict[str, Any], key: str | None = None) -> Any:
    return client.post(url, json=body, headers={"Idempotency-Key": key or uuid4().hex})


def test_demo_h2_steps_1_to_8(api_env: ApiEnv) -> None:
    env = api_env
    # 1. init creates the built-in nodes and tokens (the CLI wraps this same call).
    delivered: dict[str, str] = {}
    result = env.nodes.bootstrap(delivered.update)
    assert set(result.created) == {"controller", "runtime"}  # no gateway node (PLAN_V2 section 5.8)
    assert set(delivered) == {"controller", "runtime"}  # the owner already has one
    controller = env.client_with(delivered["controller"])
    # 2. Owner creates the specialists.
    engineer_id, engineer = _new_specialist(env, ENGINEER, "codex", "core-engineer")
    reviewer_id, reviewer = _new_specialist(env, REVIEWER, "claude", "cross-reviewer")
    # 3. Controller creates a task, assigns it, adds the reviewer as participant.
    task = _post(
        controller,
        "/v1/tasks",
        {"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": "tier2"},
        "demo-task",
    ).json()
    for url, body in (
        (f"/v1/tasks/{task['id']}/transition", {"to": "READY"}),
        (f"/v1/tasks/{task['id']}/assign", {"owner_node": engineer_id, "owner_provider": "codex"}),
        (f"/v1/tasks/{task['id']}/participants", {"node_ids": [reviewer_id]}),
    ):
        res = controller.post(
            url,
            json={**body, "expected_version": task["version"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert res.status_code == 200, res.text
        task = res.json()
    # 4. clarification_request -> reviewer claims, answers, acknowledges.
    request = {
        "recipient_identity": REVIEWER,
        "type": "clarification_request",
        "task_id": task["id"],
        "correlation_id": "thread-1",
        "body": {"question": "Use A or B?"},
        "expected_response": "answer",
    }
    assert _post(engineer, "/v1/messages", request, "demo-m1").status_code == 201
    (claimed,) = receive_http(reviewer).json()["deliveries"]
    assert claimed["message"]["type"] == "clarification_request"
    answer = {
        **request,
        "recipient_identity": ENGINEER,
        "type": "clarification_response",
        "body": {"answer": "B"},
        "expected_response": "none",
    }
    assert _post(reviewer, "/v1/messages", answer, "demo-r1").status_code == 201
    ack = ack_http(reviewer, claimed)
    assert ack.status_code == 200 and ack.json()["state"] == "ACKNOWLEDGED"
    (reply,) = receive_http(engineer).json()["deliveries"]
    assert reply["message"]["body"] == {"answer": "B"}
    ack_http(engineer, reply)
    # 5. The engineer may not accept the task.
    forbidden = _post(
        engineer,
        f"/v1/tasks/{task['id']}/transition",
        {"to": "ACCEPTED", "expected_version": task["version"]},
    )
    assert forbidden.status_code == 403 and forbidden.json()["error"] == "forbidden"
    # 6. A forged "from" is stored with the engineer as sender.
    forged = _post(
        engineer,
        "/v1/messages",
        {
            **request,
            "type": "status_notice",
            "correlation_id": "thread-2",
            "from": "controller",
            "body": {"from": "controller", "note": "fyi"},
            "expected_response": "none",
        },
        "demo-m2",
    )
    assert forged.status_code == 201
    with env.store.read() as rx:
        row = rx.fetchone("SELECT sender_node FROM messages WHERE id = ?", (forged.json()["message_id"],))
    assert row is not None and row["sender_node"] == engineer_id
    # 7. The 4th clarification request on one thread is stored as an escalation to the controller.
    for n in (2, 3):
        res = _post(engineer, "/v1/messages", request, f"demo-m{n + 10}")
        assert res.json()["converted_to_escalation"] is False
    fourth = _post(engineer, "/v1/messages", request, "demo-m14")
    assert fourth.status_code == 201 and fourth.json()["converted_to_escalation"] is True
    assert fourth.json()["escalation_id"]
    open_now = controller.get("/v1/escalations", params={"state": "open"}).json()
    assert [(e["cause"], e["audience"]) for e in open_now] == [("exchange_limit", "controller")]
    # 8. A claimed but unacknowledged delivery reappears after its timeout; after 5 failed
    #    claims it is DEAD_LETTER and the controller has an escalation.
    note = {**request, "type": "status_notice", "correlation_id": "thread-3", "expected_response": "none"}
    sent = _post(engineer, "/v1/messages", note, "demo-m15").json()
    seen_tokens: list[str] = []
    for attempt in range(1, 6):
        env.clock.advance(timedelta(seconds=301))
        got = receive_http(reviewer, max=100).json()["deliveries"]
        mine = [d for d in got if d["delivery_id"] == sent["delivery_id"]]
        assert len(mine) == 1 and mine[0]["attempts"] == attempt
        seen_tokens.append(mine[0]["claim_token"])
    assert len(set(seen_tokens)) == 5
    env.clock.advance(timedelta(seconds=301))
    last = receive_http(reviewer, max=100).json()["deliveries"]
    assert all(d["delivery_id"] != sent["delivery_id"] for d in last)
    with env.store.read() as rx:
        dead = rx.fetchone("SELECT state FROM deliveries WHERE id = ?", (sent["delivery_id"],))
    assert dead is not None and dead["state"] == "DEAD_LETTER"
    causes = [e["cause"] for e in controller.get("/v1/escalations", params={"state": "open"}).json()]
    assert causes.count("dead_letter") >= 1 and "exchange_limit" in causes
