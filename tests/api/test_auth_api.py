"""H2.01-H2.04 over REST: authentication, forged identity, node, token and participant routes."""

from typing import Any
from uuid import uuid4

from tests.api.conftest import ApiEnv
from trishul_agent_hub.auth.tokens import generate_token, hash_token

TASK = {"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": "tier2"}


def _create_task(env: ApiEnv, client: Any = None, **extra: Any) -> dict[str, Any]:
    res = (client or env.client).post(
        "/v1/tasks", json={**TASK, **extra}, headers={"Idempotency-Key": env.ids.new()}
    )
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


def _to_ready_and_assign(env: ApiEnv, task: dict[str, Any], owner_node: str) -> dict[str, Any]:
    t = env.client.post(
        f"/v1/tasks/{task['id']}/transition",
        json={"to": "READY", "expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    out: dict[str, Any] = env.client.post(
        f"/v1/tasks/{t['id']}/assign",
        json={"owner_node": owner_node, "owner_provider": "codex", "expected_version": t["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    return out


def _v1_routes(env: ApiEnv) -> list[tuple[str, str]]:
    paths: dict[str, dict[str, Any]] = env.app.openapi()["paths"]
    return [
        (method.upper(), path)
        for path, operations in paths.items()
        if path.startswith("/v1")
        for method in operations
    ]


def test_a2_9_every_route_requires_a_live_token(api_env: ApiEnv) -> None:
    routes = _v1_routes(api_env)
    assert ("POST", "/v1/nodes") in routes and ("DELETE", "/v1/nodes/{node_id}/token") in routes
    assert ("POST", "/v1/tasks/{task_id}/participants") in routes
    worker = api_env.add_node("w.revoked")
    api_env.tokens.revoke(api_env.owner_id, worker.node_id, uuid4().hex)
    bare = api_env.bare_client()
    for label, client in (
        ("missing", bare),
        ("unknown", api_env.client_with("hub_not_a_real_token")),
        ("revoked", api_env.client_with(worker.token)),
    ):
        for method, path in routes:
            url = path
            for name in ("task_id", "node_id", "attempt_id", "artifact_id"):
                url = url.replace("{" + name + "}", "x")
            res = client.request(method, url, json={})
            assert res.status_code == 401, (label, method, path, res.status_code)
            assert res.json()["error"] == "unauthenticated"
            assert res.headers["www-authenticate"] == "Bearer"
    for method, path in routes:
        res = bare.request(method, path.replace("{task_id}", "x"), headers={"Authorization": "Basic abc"})
        assert res.status_code == 401, (method, path)
    assert bare.get("/health").status_code == 200
    assert api_env.client_with("hub_garbage").get("/health").status_code == 200


def test_health_reveals_nothing_new(api_env: ApiEnv) -> None:
    body = api_env.bare_client().get("/health").json()
    assert set(body) == {"status", "version", "project", "config_hash", "database"}
    assert set(body["database"]) == {"schema_version", "wal"}


def test_a2_3_forged_identity_fields_are_ignored(api_env: ApiEnv) -> None:
    ctrl = api_env.add_node("controller.x", kind="controller", provider="claude", role="controller")
    forged = {"from": "FORGED", "sender": "FORGED", "sender_node": api_env.owner_id, "actor": "FORGED"}
    task = _create_task(api_env, ctrl.client, **forged)
    with api_env.store.read() as rx:
        event = rx.fetchone(
            "SELECT actor_node FROM events WHERE entity_id = ? AND type = 'task.created'", (task["id"],)
        )
        dump = " ".join(
            repr(tuple(r)) for t in ("tasks", "events") for r in rx.fetchall(f"SELECT * FROM {t}")
        )
    assert event is not None and event["actor_node"] == ctrl.node_id
    assert "FORGED" not in dump and "sender_node" not in dump
    res = ctrl.client.post(
        f"/v1/tasks/{task['id']}/transition",
        json={"to": "READY", "expected_version": task["version"], **forged},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res.status_code == 200
    with api_env.store.read() as rx:
        last = rx.fetchone(
            "SELECT actor_node FROM events WHERE entity_id = ? ORDER BY seq DESC", (task["id"],)
        )
    assert last is not None and last["actor_node"] == ctrl.node_id


def test_a2_2_specialist_cannot_accept_assign_or_manage(api_env: ApiEnv) -> None:
    eng = api_env.add_node("agent.core-engineer.1")
    task = _to_ready_and_assign(api_env, _create_task(api_env), eng.node_id)
    with api_env.store.read() as rx:
        before = rx.fetchone("SELECT COUNT(*) AS c FROM events")
    assert before is not None
    v = task["version"]
    for path, body in (
        (f"/v1/tasks/{task['id']}/transition", {"to": "ACCEPTED", "expected_version": v}),
        (
            f"/v1/tasks/{task['id']}/assign",
            {"owner_node": eng.node_id, "owner_provider": "x", "expected_version": v},
        ),
        (f"/v1/tasks/{task['id']}/participants", {"node_ids": [eng.node_id], "expected_version": v}),
        (f"/v1/tasks/{task['id']}/dependencies", {"prerequisite_id": task["id"], "expected_version": v}),
        ("/v1/nodes", {"identity": "n.x", "kind": "specialist"}),
        (f"/v1/nodes/{eng.node_id}/token", {"verifier": hash_token(generate_token())}),
    ):
        res = eng.client.post(path, json=body, headers={"Idempotency-Key": "k"})
        assert res.status_code == 403, (path, res.text)
        assert res.json()["error"] == "forbidden"
        assert res.json()["details"]["operation"]
    assert eng.client.get("/v1/nodes").status_code == 403
    assert (
        eng.client.delete(f"/v1/nodes/{eng.node_id}/token", headers={"Idempotency-Key": "k"}).status_code
        == 403
    )
    with api_env.store.read() as rx:
        after = rx.fetchone("SELECT COUNT(*) AS c FROM events")
    assert after is not None and after["c"] == before["c"]
    fresh = api_env.client.get(f"/v1/tasks/{task['id']}").json()
    assert fresh["version"] == v and fresh["status"] == "ASSIGNED"
    res = eng.client.post(
        f"/v1/tasks/{task['id']}/attempts",
        json={"expected_version": v},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res.status_code == 200 and res.json()["task"]["status"] == "RUNNING"


def test_node_and_token_routes(api_env: ApiEnv) -> None:
    res = api_env.client.post(
        "/v1/nodes",
        json={
            "identity": "agent.core-engineer.1",
            "kind": "specialist",
            "provider": "codex",
            "role": "core-engineer",
        },
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res.status_code == 201, res.text
    node = res.json()
    assert node["identity"] == "agent.core-engineer.1" and node["has_token"] is False
    assert "token_sha256" not in node

    bad = api_env.client.post(
        "/v1/nodes",
        json={"identity": "n.2", "kind": "specialist", "provider": "nope"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    dup = api_env.client.post(
        "/v1/nodes",
        json={"identity": "agent.core-engineer.1", "kind": "specialist"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert dup.status_code == 409
    owner_kind = api_env.client.post(
        "/v1/nodes",
        json={"identity": "owner2", "kind": "owner"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert owner_kind.status_code == 409

    token = generate_token()
    issued = api_env.client.post(
        f"/v1/nodes/{node['id']}/token",
        json={"verifier": hash_token(token)},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert issued.status_code == 200
    assert issued.json() == {"node_id": node["id"], "identity": "agent.core-engineer.1"}
    listing = api_env.client.get("/v1/nodes")
    assert listing.status_code == 200
    names = {n["identity"]: n for n in listing.json()}
    assert names["agent.core-engineer.1"]["has_token"] is True
    assert token not in listing.text and "token_sha256" not in listing.text

    mine = api_env.client_with(token)
    assert mine.get("/v1/tasks").status_code == 200
    rotated = generate_token()
    assert (
        api_env.client.post(
            f"/v1/nodes/{node['id']}/token",
            json={"verifier": hash_token(rotated)},
            headers={"Idempotency-Key": uuid4().hex},
        ).status_code
        == 200
    )
    assert mine.get("/v1/tasks").status_code == 401
    assert api_env.client_with(rotated).get("/v1/tasks").status_code == 200

    gone = api_env.client.delete(f"/v1/nodes/{node['id']}/token", headers={"Idempotency-Key": uuid4().hex})
    assert gone.status_code == 200 and gone.json() == {"node_id": node["id"], "revoked": True}
    assert api_env.client_with(rotated).get("/v1/tasks").status_code == 401
    assert (
        api_env.client.delete(
            f"/v1/nodes/{node['id']}/token", headers={"Idempotency-Key": uuid4().hex}
        ).status_code
        == 409
    )
    verifier = {"verifier": hash_token(generate_token())}
    assert (
        api_env.client.post(
            "/v1/nodes/missing/token", json=verifier, headers={"Idempotency-Key": uuid4().hex}
        ).status_code
        == 404
    )
    assert (
        api_env.client.post(
            f"/v1/nodes/{api_env.policy_id}/token",
            json=verifier,
            headers={"Idempotency-Key": uuid4().hex},
        ).status_code
        == 409
    )


def test_participants_route(api_env: ApiEnv) -> None:
    rev = api_env.add_node("agent.cross-reviewer.1", provider="claude", role="architect")
    task = _create_task(api_env)
    assert rev.client.get(f"/v1/tasks/{task['id']}").status_code == 403
    path = f"/v1/tasks/{task['id']}/participants"
    res = api_env.client.post(
        path,
        json={"node_ids": [rev.node_id], "expected_version": task["version"]},
        headers={"Idempotency-Key": "part-1"},
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert updated["participants"] == [rev.node_id] and updated["version"] == task["version"] + 1
    again = api_env.client.post(
        path,
        json={"node_ids": [rev.node_id], "expected_version": task["version"]},
        headers={"Idempotency-Key": "part-1"},
    )
    assert again.status_code == 200 and again.json() == updated
    stale = api_env.client.post(
        path,
        json={"node_ids": [], "expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    unknown = api_env.client.post(
        path,
        json={"node_ids": ["ghost"], "expected_version": updated["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert unknown.status_code == 404
    assert rev.client.get(f"/v1/tasks/{task['id']}").status_code == 200
    assert rev.client.get("/v1/tasks").json()[0]["id"] == task["id"]


def test_reads_are_scoped_to_task_access(api_env: ApiEnv) -> None:
    eng = api_env.add_node("agent.core-engineer.1")
    rev = api_env.add_node("agent.cross-reviewer.1", provider="claude", role="architect")
    mine = _to_ready_and_assign(api_env, _create_task(api_env), eng.node_id)
    other = _create_task(api_env)
    assert [t["id"] for t in eng.client.get("/v1/tasks").json()] == [mine["id"]]
    assert rev.client.get("/v1/tasks").json() == []
    assert eng.client.get(f"/v1/tasks/{other['id']}").status_code == 403
    assert {t["id"] for t in api_env.client.get("/v1/tasks").json()} == {mine["id"], other["id"]}

    seen = eng.client.get("/v1/events").json()["events"]
    assert seen and {e["entity_id"] for e in seen} == {mine["id"]}
    assert rev.client.get("/v1/events").json()["events"] == []
    own = eng.client.get(f"/v1/events?entity=task&entity_id={mine['id']}")
    assert own.status_code == 200 and own.json()["events"]
    assert eng.client.get(f"/v1/events?entity=task&entity_id={other['id']}").status_code == 403
    everything = api_env.client.get("/v1/events").json()["events"]
    assert {e["entity_id"] for e in everything} >= {mine["id"], other["id"]}


def test_artifact_routes_follow_task_access(api_env: ApiEnv) -> None:
    eng = api_env.add_node("agent.core-engineer.1")
    rev = api_env.add_node("agent.cross-reviewer.1", provider="claude", role="architect")
    task = _to_ready_and_assign(api_env, _create_task(api_env), eng.node_id)
    files = {"file": ("a.txt", b"hello")}
    form = {"kind": "log", "task_id": task["id"]}
    assert (
        rev.client.post(
            "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data=form
        ).status_code
        == 403
    )
    res = eng.client.post(
        "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data=form
    )
    assert res.status_code == 201
    art = res.json()
    assert art["created_by"] == eng.node_id
    assert eng.client.get(f"/v1/artifacts/{art['id']}").status_code == 200
    assert eng.client.get(f"/v1/artifacts/{art['id']}/content").content == b"hello"
    assert rev.client.get(f"/v1/artifacts/{art['id']}").status_code == 403
    assert rev.client.get(f"/v1/artifacts/{art['id']}/content").status_code == 403
    assert (
        eng.client.post(
            "/v1/artifacts", headers={"Idempotency-Key": "artifact-test"}, files=files, data={"kind": "log"}
        ).status_code
        == 403
    )
