"""REST routes for reviews and acceptance (PLAN 3.2): A4.1 to A4.5 over HTTP and error mapping."""

import itertools
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.api.conftest import ApiEnv, Who
from tests.delivery_helpers import receive_http

MAJOR = {"severity": "major", "file": "a.py", "line": 3, "text": "bug"}
_KEYS = itertools.count(1)


@dataclass
class Team:
    env: ApiEnv
    controller: TestClient
    engineer: Who
    reviewer: Who
    codex_reviewer: Who
    outsider: Who


def team(env: ApiEnv) -> Team:
    return Team(
        env,
        env.add_node("controller", "controller", "claude", "controller").client,
        env.add_node("agent.core-engineer.1"),
        env.add_node("agent.cross-reviewer.1", provider="claude", role="cross-reviewer"),
        env.add_node("agent.codex-reviewer.1", provider="codex", role="cross-reviewer"),
        env.add_node("agent.outsider.1"),
    )


def key(name: str) -> dict[str, str]:
    return {"Idempotency-Key": name}


def awaiting(t: Team, risk_tier: str = "tier2", revision: str = "rev1") -> dict[str, Any]:
    c = t.controller
    task = c.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": risk_tier},
        headers=key(f"task-{risk_tier}-{revision}-{t.env.ids.new()}"),
    ).json()
    for url, body in (
        (f"/v1/tasks/{task['id']}/transition", {"to": "READY"}),
        (
            f"/v1/tasks/{task['id']}/assign",
            {"owner_node": t.engineer.node_id, "owner_provider": "codex"},
        ),
        (
            f"/v1/tasks/{task['id']}/participants",
            {"node_ids": [t.reviewer.node_id, t.codex_reviewer.node_id]},
        ),
    ):
        res = c.post(
            url,
            json={**body, "expected_version": task["version"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert res.status_code == 200, res.text
        task = res.json()
    return candidate(t, task, revision)


def candidate(t: Team, task: dict[str, Any], revision: str) -> dict[str, Any]:
    started = t.engineer.client.post(
        f"/v1/tasks/{task['id']}/attempts",
        json={"expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    res = t.engineer.client.post(
        f"/v1/tasks/{task['id']}/attempts/{started['attempt']['id']}/candidate",
        json={"revision": revision, "expected_version": started["task"]["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res.status_code == 200, res.text
    return dict(res.json()["task"])


def review(
    who: Who, task: dict[str, Any], verdict: str = "approve", revision: str = "rev1", **extra: Any
) -> Any:
    body = {
        "revision": revision,
        "verdict": verdict,
        "summary": "s",
        "expected_version": task["version"],
        **extra,
    }
    return who.client.post(f"/v1/tasks/{task['id']}/reviews", json=body, headers=key(f"review-{next(_KEYS)}"))


def current(t: Team, task: dict[str, Any]) -> dict[str, Any]:
    return dict(t.controller.get(f"/v1/tasks/{task['id']}").json())


def test_review_routes_require_authentication_and_idempotency_key(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    body = {"revision": "rev1", "verdict": "approve", "summary": "s", "expected_version": task["version"]}
    for method, url, payload in (
        ("post", f"/v1/tasks/{task['id']}/reviews", body),
        ("get", f"/v1/tasks/{task['id']}/reviews", None),
        ("post", f"/v1/tasks/{task['id']}/accept", {"revision": "rev1", "expected_version": 1}),
    ):
        res = getattr(api_env.bare_client(), method)(url, **({"json": payload} if payload else {}))
        assert res.status_code == 401, url
    missing = t.reviewer.client.post(
        f"/v1/tasks/{task['id']}/reviews",
        json=body,
    )
    assert missing.status_code == 422 and missing.json()["error"] == "validation_error"
    missing = t.controller.post(
        f"/v1/tasks/{task['id']}/accept",
        json={"revision": "rev1", "expected_version": task["version"]},
    )
    assert missing.status_code == 422 and missing.json()["error"] == "validation_error"


def test_a4_1_stale_revision_is_409_and_owner_review_is_403(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    assert review(t.reviewer, task, "changes_requested", findings=[MAJOR]).status_code == 201
    task = candidate(t, current(t, task), "rev2")
    stale = review(t.reviewer, task, revision="rev1")
    assert stale.status_code == 409
    body = stale.json()
    assert body["error"] == "stale_revision"
    assert body["details"] == {"task_id": task["id"], "revision": "rev1", "latest_revision": "rev2"}
    own = review(t.engineer, task, revision="rev2")
    assert own.status_code == 403 and own.json()["error"] == "forbidden"
    assert own.json()["details"]["operation"] == "review.submit"


def test_a4_2_changes_requested_over_rest(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    res = review(t.reviewer, task, "changes_requested", findings=[MAJOR])
    assert res.status_code == 201
    data = res.json()
    assert data["review"]["verdict"] == "changes_requested" and data["review"]["findings"] == [MAJOR]
    assert data["review"]["reviewer_node"] == t.reviewer.node_id
    assert data["task"]["status"] == "RUNNING" and data["task"]["version"] == task["version"] + 1
    (delivery,) = receive_http(t.engineer.client).json()["deliveries"]
    assert delivery["message"]["type"] == "review_findings"
    assert delivery["message"]["body"]["review_id"] == data["review"]["id"]
    listed = t.reviewer.client.get(f"/v1/tasks/{task['id']}/reviews")
    assert listed.status_code == 200 and [r["id"] for r in listed.json()] == [data["review"]["id"]]
    assert t.outsider.client.get(f"/v1/tasks/{task['id']}/reviews").status_code == 403
    assert t.controller.get("/v1/tasks/missing/reviews").status_code == 404


def test_review_validation_and_state_errors(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    bad = review(t.reviewer, task, findings=[{"severity": "huge", "text": "x"}])
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    bad = review(t.reviewer, task, verdict="maybe")
    assert bad.status_code == 422
    missing_field = t.reviewer.client.post(
        f"/v1/tasks/{task['id']}/reviews", json={"revision": "rev1"}, headers=key("x")
    )
    assert missing_field.status_code == 422
    assert review(t.reviewer, task, "changes_requested", findings=[MAJOR]).status_code == 201
    wrong_state = review(t.reviewer, current(t, task), revision="rev1", summary="again")
    assert wrong_state.status_code == 409 and wrong_state.json()["error"] == "illegal_state"
    assert wrong_state.json()["details"] == {
        "task_id": task["id"],
        "status": "RUNNING",
        "required": "AWAITING_REVIEW",
    }


def test_review_is_idempotent_over_rest(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    body = {
        "revision": "rev1",
        "verdict": "changes_requested",
        "summary": "s",
        "findings": [],
        "expected_version": task["version"],
    }
    url = f"/v1/tasks/{task['id']}/reviews"
    first = t.reviewer.client.post(url, json=body, headers=key("same"))
    again = t.reviewer.client.post(url, json=body, headers=key("same"))
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    clash_version = t.reviewer.client.post(
        url, json={**body, "expected_version": task["version"] + 1}, headers=key("same")
    )
    assert clash_version.status_code == 409 and clash_version.json()["error"] == "idempotency_conflict"
    clash = t.reviewer.client.post(url, json={**body, "summary": "other"}, headers=key("same"))
    assert clash.status_code == 409 and clash.json()["error"] == "idempotency_conflict"
    assert len(t.controller.get(url).json()) == 1


@pytest.mark.parametrize(
    ("tier", "provider_ok"),
    [("tier1", False), ("tier2", False), ("tier3", True)],
)
def test_a4_3_cross_provider_rule_over_rest(api_env: ApiEnv, tier: str, provider_ok: bool) -> None:
    t = team(api_env)
    task = awaiting(t, risk_tier=tier)
    assert review(t.codex_reviewer, task).status_code == 201
    url = f"/v1/tasks/{task['id']}/accept"
    body = {"revision": "rev1", "expected_version": task["version"]}
    res = t.controller.post(url, json=body, headers=key("a1"))
    if provider_ok:
        assert res.status_code == 200 and res.json()["status"] == "ACCEPTED"
        return
    assert res.status_code == 409
    assert res.json()["error"] == "gate_not_satisfied"
    assert res.json()["details"]["reason"] == "cross_provider_required"
    assert review(t.reviewer, task, summary="claude too").status_code == 201
    done = t.controller.post(url, json=body, headers=key("a2"))
    assert done.status_code == 200 and done.json()["status"] == "ACCEPTED"


def test_a4_4_and_a4_5_accept_over_rest(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    assert review(t.reviewer, task, "approve").status_code == 201
    url = f"/v1/tasks/{task['id']}/accept"
    stale = t.controller.post(
        url, json={"revision": "rev0", "expected_version": task["version"]}, headers=key("s")
    )
    assert stale.status_code == 409 and stale.json()["error"] == "stale_revision"
    conflict = t.controller.post(url, json={"revision": "rev1", "expected_version": 1}, headers=key("v"))
    assert conflict.status_code == 409 and conflict.json()["error"] == "version_conflict"
    forbidden = t.engineer.client.post(
        url, json={"revision": "rev1", "expected_version": task["version"]}, headers=key("f")
    )
    assert forbidden.status_code == 403 and forbidden.json()["error"] == "forbidden"
    ok = t.controller.post(
        url,
        json={"revision": "rev1", "expected_version": task["version"], "merged_revision": "m1"},
        headers=key("ok"),
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "ACCEPTED" and ok.json()["version"] == task["version"] + 3
    events = t.controller.get("/v1/events", params={"entity": "task", "entity_id": task["id"]}).json()
    tail = [e["type"] for e in events["events"]][-4:]
    assert tail == ["task.status_changed"] * 3 + ["task.accepted"]
    assert events["events"][-1]["details"]["merged_revision"] == "m1"


def test_override_over_rest(api_env: ApiEnv) -> None:
    t = team(api_env)
    task = awaiting(t)
    url = f"/v1/tasks/{task['id']}/accept"
    body = {"revision": "rev1", "expected_version": task["version"], "override_reason": "owner says so"}
    denied = t.controller.post(url, json=body, headers=key("o1"))
    assert denied.status_code == 403
    gate = t.controller.post(url, json={**body, "override_reason": None}, headers=key("o2"))
    assert gate.status_code == 409 and gate.json()["error"] == "gate_not_satisfied"
    assert gate.json()["details"]["reason"] == "no_approval"
    ok = api_env.client.post(url, json=body, headers=key("o3"))
    assert ok.status_code == 200 and ok.json()["status"] == "ACCEPTED"
    events = api_env.client.get("/v1/events", params={"entity": "task", "entity_id": task["id"]}).json()
    assert events["events"][-1]["details"]["override_reason"] == "owner says so"


@pytest.mark.parametrize("verdict", ["approve", "changes_requested"])
def test_review_stale_version_and_generic_acceptance_transitions(api_env: ApiEnv, verdict: str) -> None:
    t = team(api_env)
    task = awaiting(t)
    res = review(t.reviewer, task, verdict, expected_version=task["version"] - 1)
    assert res.status_code == 409 and res.json()["error"] == "version_conflict"
    assert t.controller.get(f"/v1/tasks/{task['id']}/reviews").json() == []
    for target in ("INTEGRATING", "VERIFYING", "ACCEPTED"):
        res = t.controller.post(
            f"/v1/tasks/{task['id']}/transition",
            json={"to": target, "expected_version": task["version"]},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert res.status_code == 422 and res.json()["error"] == "validation_error"
    assert current(t, task) == task
