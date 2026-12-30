"""H2.09 routes for messages, inbox, deliveries and escalations, and A2.11."""

import secrets
from datetime import timedelta
from typing import Any
from uuid import uuid4

from tests.api.conftest import ApiEnv, Who

ENGINEER = "agent.core-engineer.1"
REVIEWER = "agent.cross-reviewer.1"
TASK = {"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": "tier2"}


class Team:
    """A controller, an engineer owning a task and a reviewer participating in it."""

    def __init__(self, env: ApiEnv, **task_extra: Any) -> None:
        self.env = env
        self.controller = env.add_node("controller", "controller", "claude", "controller")
        self.engineer = env.add_node(ENGINEER)
        self.reviewer = env.add_node(REVIEWER, provider="claude", role="cross-reviewer")
        self.outsider = env.add_node("agent.outsider.1")
        res = self.controller.client.post(
            "/v1/tasks", json={**TASK, **task_extra}, headers={"Idempotency-Key": env.ids.new()}
        )
        assert res.status_code == 201, res.text
        task = res.json()
        task = self._post(f"/v1/tasks/{task['id']}/transition", task, {"to": "READY"})
        task = self._post(
            f"/v1/tasks/{task['id']}/assign",
            task,
            {"owner_node": self.engineer.node_id, "owner_provider": "codex"},
        )
        task = self._post(f"/v1/tasks/{task['id']}/participants", task, {"node_ids": [self.reviewer.node_id]})
        self.task = task

    def _post(self, url: str, task: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        res = self.controller.client.post(
            url,
            json={**body, "expected_version": task["version"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert res.status_code == 200, res.text
        out: dict[str, Any] = res.json()
        return out

    def send(self, who: Who, recipient: str, key: str | None = None, **over: Any) -> Any:
        payload = {
            "recipient_identity": recipient,
            "type": "clarification_request",
            "task_id": self.task["id"],
            "correlation_id": "thread-1",
            "body": {"question": "which way?"},
            "expected_response": "answer",
            **over,
        }
        return who.client.post(
            "/v1/messages", json=payload, headers={"Idempotency-Key": key or self.env.ids.new()}
        )


def test_send_receive_extend_ack_over_rest(api_env: ApiEnv) -> None:
    team = Team(api_env)
    res = team.send(team.engineer, REVIEWER, key="s1", revision="git:abc")
    assert res.status_code == 201, res.text
    sent = res.json()
    assert set(sent) == {
        "message_id",
        "delivery_id",
        "recipient_node",
        "converted_to_escalation",
        "escalation_id",
        "recipient",
        "correlation_id",
        "state",
    }
    assert sent["recipient_node"] == team.reviewer.node_id and sent["converted_to_escalation"] is False
    assert team.send(team.engineer, REVIEWER, key="s1", revision="git:abc").json() == sent
    got = team.reviewer.client.post(
        "/v1/inbox/receive",
        json={"max": 5, "visibility_seconds": 120, "claim_seed": secrets.token_hex(32)},
        headers={"Idempotency-Key": "receive-1"},
    )
    assert got.status_code == 200
    (delivery,) = got.json()["deliveries"]
    assert delivery["delivery_id"] == sent["delivery_id"] and delivery["attempts"] == 1
    message = delivery["message"]
    assert message["sender_identity"] == ENGINEER and message["sender_node"] == team.engineer.node_id
    assert message["body"] == {"question": "which way?"} and message["revision"] == "git:abc"
    url = f"/v1/deliveries/{delivery['delivery_id']}"
    ext = team.reviewer.client.post(
        f"{url}/extend",
        json={"claim_token": delivery["claim_token"], "seconds": 30, "expected_version": delivery["version"]},
        headers={"Idempotency-Key": "extend-1"},
    )
    assert ext.status_code == 200 and ext.json()["visible_after"] > delivery["visible_after"]
    ack_body = {"claim_token": delivery["claim_token"], "expected_version": ext.json()["version"]}
    ack = team.reviewer.client.post(f"{url}/ack", json=ack_body, headers={"Idempotency-Key": "ack-1"})
    assert ack.status_code == 200 and ack.json()["state"] == "ACKNOWLEDGED"
    assert (
        team.reviewer.client.post(
            f"{url}/ack", json=ack_body, headers={"Idempotency-Key": "ack-1"}
        ).status_code
        == 200
    )
    assert team.reviewer.client.post(
        "/v1/inbox/receive",
        json={"claim_seed": secrets.token_hex(32)},
        headers={"Idempotency-Key": "receive-2"},
    ).json() == {"deliveries": []}


def test_error_mapping(api_env: ApiEnv) -> None:
    team = Team(api_env)
    forbidden = team.send(team.outsider, ENGINEER)
    assert forbidden.status_code == 403 and forbidden.json()["error"] == "forbidden"
    assert team.send(team.engineer, "agent.nobody.1").status_code == 404
    bad = team.send(team.engineer, REVIEWER, type="gossip")
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    missing_key = team.engineer.client.post("/v1/messages", json={})
    assert missing_key.status_code == 422
    team.send(team.engineer, REVIEWER)
    (d1,) = team.reviewer.client.post(
        "/v1/inbox/receive",
        json={"visibility_seconds": 10, "claim_seed": secrets.token_hex(32)},
        headers={"Idempotency-Key": "receive-1"},
    ).json()["deliveries"]
    api_env.clock.advance(timedelta(seconds=11))
    (d2,) = team.reviewer.client.post(
        "/v1/inbox/receive",
        json={"visibility_seconds": 10, "claim_seed": secrets.token_hex(32)},
        headers={"Idempotency-Key": "receive-2"},
    ).json()["deliveries"]
    stale = team.reviewer.client.post(
        f"/v1/deliveries/{d1['delivery_id']}/ack",
        json={"claim_token": d1["claim_token"], "expected_version": d1["version"]},
        headers={"Idempotency-Key": "stale"},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "stale_claim"
    nf = team.reviewer.client.post(
        "/v1/deliveries/nope/ack",
        json={"claim_token": "x", "expected_version": 1},
        headers={"Idempotency-Key": "nf"},
    )
    assert nf.status_code == 404
    wrong = team.engineer.client.post(
        f"/v1/deliveries/{d2['delivery_id']}/ack",
        json={"claim_token": d2["claim_token"], "expected_version": d2["version"]},
        headers={"Idempotency-Key": "wrong"},
    )
    assert wrong.status_code == 403
    too_long = team.reviewer.client.post(
        f"/v1/deliveries/{d2['delivery_id']}/extend",
        json={"claim_token": d2["claim_token"], "seconds": 4000, "expected_version": d2["version"]},
        headers={"Idempotency-Key": "long"},
    )
    assert too_long.status_code == 422


def test_forged_identity_fields_are_ignored(api_env: ApiEnv) -> None:
    team = Team(api_env)
    res = team.send(
        team.engineer,
        REVIEWER,
        **{"from": "controller", "sender": "owner", "sender_node": api_env.owner_id, "actor": "owner"},
    )
    assert res.status_code == 201
    row = None
    with api_env.store.read() as rx:
        row = rx.fetchone("SELECT sender_node FROM messages WHERE id = ?", (res.json()["message_id"],))
        ev = rx.fetchone("SELECT actor_node FROM events WHERE type = 'message.sent'")
    assert row is not None and row["sender_node"] == team.engineer.node_id
    assert ev is not None and ev["actor_node"] == team.engineer.node_id


def test_escalation_routes(api_env: ApiEnv) -> None:
    team = Team(api_env)
    payload = {
        "task_id": team.task["id"],
        "audience": "controller",
        "question": "Which?",
        "options": ["a", "b"],
    }
    res = team.engineer.client.post("/v1/escalations", json=payload, headers={"Idempotency-Key": "e1"})
    assert res.status_code == 201, res.text
    esc = res.json()
    assert esc["state"] == "open" and esc["cause"] == "explicit" and esc["raised_by"] == team.engineer.node_id
    again = team.engineer.client.post("/v1/escalations", json=payload, headers={"Idempotency-Key": "e1"})
    assert again.json() == esc
    assert team.engineer.client.post("/v1/escalations", json=payload).status_code == 422
    assert (
        team.outsider.client.post(
            "/v1/escalations", json=payload, headers={"Idempotency-Key": "e2"}
        ).status_code
        == 403
    )
    # listing is for owner and controller
    assert team.engineer.client.get("/v1/escalations").status_code == 403
    listed = team.controller.client.get("/v1/escalations", params={"state": "open", "audience": "controller"})
    assert [e["id"] for e in listed.json()] == [esc["id"]]
    assert api_env.client.get("/v1/escalations", params={"state": "resolved"}).json() == []
    denied = team.engineer.client.post(
        f"/v1/escalations/{esc['id']}/resolve",
        json={"resolution": "x", "expected_version": 1},
        headers={"Idempotency-Key": "denied"},
    )
    assert denied.status_code == 403
    stale = team.controller.client.post(
        f"/v1/escalations/{esc['id']}/resolve",
        json={"resolution": "x", "expected_version": 5},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    ok = team.controller.client.post(
        f"/v1/escalations/{esc['id']}/resolve",
        json={"resolution": "go a", "expected_version": 1},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert ok.status_code == 200 and ok.json()["state"] == "resolved" and ok.json()["version"] == 2
    (notice,) = team.engineer.client.post(
        "/v1/inbox/receive", json={"claim_seed": secrets.token_hex(32)}, headers={"Idempotency-Key": "notice"}
    ).json()["deliveries"]
    assert notice["message"]["type"] == "status_notice" and notice["message"]["body"]["resolution"] == "go a"


def test_escalation_resolve_requires_key_and_replays(api_env: ApiEnv) -> None:
    team = Team(api_env)
    raised = team.engineer.client.post(
        "/v1/escalations",
        json={"task_id": team.task["id"], "audience": "controller", "question": "Which?"},
        headers={"Idempotency-Key": "raise"},
    )
    assert raised.status_code == 201
    path = f"/v1/escalations/{raised.json()['id']}/resolve"
    body = {"resolution": "answer", "expected_version": 1}
    assert team.controller.client.post(path, json=body).status_code == 422
    assert team.controller.client.post(path, json=body, headers={"Idempotency-Key": " "}).status_code == 422
    headers = {"Idempotency-Key": "resolve"}
    first = team.controller.client.post(path, json=body, headers=headers)
    assert first.status_code == 200, first.text
    replay = team.controller.client.post(path, json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()
    changed = team.controller.client.post(path, json={**body, "resolution": "different"}, headers=headers)
    assert changed.status_code == 409 and changed.json()["error"] == "idempotency_conflict"
    with api_env.store.read() as rx:
        events = rx.fetchone("SELECT COUNT(*) AS n FROM events WHERE type = 'escalation.resolved'")
        notices = rx.fetchone("SELECT COUNT(*) AS n FROM messages WHERE type = 'status_notice'")
    assert events is not None and events["n"] == 1
    assert notices is not None and notices["n"] == 1


def test_a2_11_attempt_limit_produces_an_escalation_and_409(api_env: ApiEnv) -> None:
    team = Team(api_env, attempt_limit=1)
    task_id = team.task["id"]
    started = team.engineer.client.post(
        f"/v1/tasks/{task_id}/attempts",
        json={"expected_version": team.task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert started.status_code == 200, started.text
    task, attempt = started.json()["task"], started.json()["attempt"]
    failed = team.engineer.client.post(
        f"/v1/tasks/{task_id}/attempts/{attempt['id']}/fail",
        json={"reason": "boom", "expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert failed.status_code == 200
    task = failed.json()["task"]
    res = team.engineer.client.post(
        f"/v1/tasks/{task_id}/attempts",
        json={"expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res.status_code == 409
    body = res.json()
    assert body["error"] == "attempt_limit_reached"
    escalation_id = body["details"]["escalation_id"]
    assert body["details"]["task_id"] == task_id and body["details"]["limit"] == 1
    (esc,) = team.controller.client.get("/v1/escalations", params={"state": "open"}).json()
    assert esc["id"] == escalation_id and esc["cause"] == "attempt_limit" and esc["audience"] == "controller"
    # the failed operation changed nothing on the task, and a repeat reuses the open escalation
    assert team.engineer.client.get(f"/v1/tasks/{task_id}").json()["version"] == task["version"]
    res2 = team.engineer.client.post(
        f"/v1/tasks/{task_id}/attempts",
        json={"expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res2.status_code == 409 and res2.json()["details"]["escalation_id"] == escalation_id
    events = api_env.client.get("/v1/events", params={"entity": "task", "entity_id": task_id}).json()[
        "events"
    ]
    assert [e["type"] for e in events].count("escalation.raised") == 1
    # other attempt-start errors do not escalate
    stale = team.engineer.client.post(
        f"/v1/tasks/{task_id}/attempts",
        json={"expected_version": 1},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    assert len(team.controller.client.get("/v1/escalations").json()) == 1
