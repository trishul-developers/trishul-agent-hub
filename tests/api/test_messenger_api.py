"""The messenger over REST (messenger.md section 11.2): projects, roles, participants, messages, status."""

from pathlib import Path
from typing import Any
from uuid import uuid4

from tests.api.conftest import ApiEnv, Who
from trishul_agent_hub.auth.tokens import generate_token, hash_token


def _h() -> dict[str, str]:
    return {"Idempotency-Key": uuid4().hex}


def _participant(env: ApiEnv, project: str, name: str, role: str) -> Who:
    res = env.client.post(
        "/v1/participants", json={"project": project, "name": name, "role": role}, headers=_h()
    )
    assert res.status_code == 201, res.text
    node = res.json()
    assert node["identity"] == f"{project}/{name}" and node["kind"] == "specialist"
    token = generate_token()
    env.tokens.issue_token(env.owner_id, node["id"], hash_token(token), uuid4().hex)
    return Who(env.client_with(token), node["id"], token)


def _setup(env: ApiEnv, tmp_path: Path) -> dict[str, Who]:
    for name in ("a", "b"):
        directory = tmp_path / name
        directory.mkdir()
        res = env.client.post(
            "/v1/projects", json={"project_dir": str(directory), "name": name}, headers=_h()
        )
        assert res.status_code == 201, res.text
        res = env.client.put(
            f"/v1/projects/{name}/roles/dev",
            json={"instructions": "Do the work.", "manage": False},
            headers=_h(),
        )
        assert res.status_code == 200, res.text
    return {"a/x": _participant(env, "a", "x", "dev"), "b/y": _participant(env, "b", "y", "dev")}


def test_projects_register_list_and_are_idempotent_per_root(api_env: ApiEnv, tmp_path: Path) -> None:
    _setup(api_env, tmp_path)
    again = api_env.client.post(
        "/v1/projects", json={"project_dir": str(tmp_path / "a"), "name": "other"}, headers=_h()
    )
    assert again.status_code == 200 and again.json()["name"] == "a" and again.json()["created"] is False
    taken = api_env.client.post(
        "/v1/projects", json={"project_dir": str(tmp_path), "name": "a"}, headers=_h()
    )
    assert taken.status_code == 409 and taken.json()["error"] == "project_name_taken"
    listed = api_env.client.get("/v1/projects")
    assert [p["name"] for p in listed.json()] == ["a", "b", api_env.config.project.name]


def test_roles_are_defined_and_updated_with_a_version(api_env: ApiEnv, tmp_path: Path) -> None:
    who = _setup(api_env, tmp_path)
    roles = api_env.client.get("/v1/projects/a/roles").json()
    assert [(r["name"], r["version"]) for r in roles] == [("dev", 1)]
    stale = api_env.client.put(
        "/v1/projects/a/roles/dev",
        json={"instructions": "New.", "manage": True, "expected_version": 5},
        headers=_h(),
    )
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    ok = api_env.client.put(
        "/v1/projects/a/roles/dev",
        json={"instructions": "New.", "manage": True, "expected_version": 1},
        headers=_h(),
    )
    assert ok.status_code == 200 and ok.json()["version"] == 2
    refused = who["b/y"].client.put("/v1/projects/a/roles/qa", json={"instructions": "x"}, headers=_h())
    assert refused.status_code == 403
    missing = api_env.client.post(
        "/v1/participants", json={"project": "a", "name": "z", "role": "ghost"}, headers=_h()
    )
    assert missing.status_code == 404 and missing.json()["error"] == "role_unknown"


def test_message_flow_reply_status_and_errors_over_rest(api_env: ApiEnv, tmp_path: Path) -> None:
    who = _setup(api_env, tmp_path)
    x, y = who["a/x"], who["b/y"]
    sent = x.client.post("/v1/messages", json={"to": "b/y", "body": {"q": "ready?"}}, headers=_h())
    assert sent.status_code == 201, sent.text
    out: dict[str, Any] = sent.json()
    assert out["state"] == "PENDING" and out["recipient"] == "b/y"
    assert x.client.get(f"/v1/messages/{out['message_id']}/status").json()["state"] == "PENDING"
    assert y.client.get(f"/v1/messages/{out['message_id']}/status").status_code == 403
    assert y.client.get(f"/v1/messages/{out['message_id']}/status").json()["error"] == "not_sender"

    bare = x.client.post("/v1/messages", json={"to": "y", "body": {}}, headers=_h())
    assert bare.status_code == 404 and bare.json()["error"] == "recipient_not_addressable"
    stolen = x.client.post("/v1/messages", json={"reply_to": out["message_id"], "body": {}}, headers=_h())
    assert stolen.status_code == 403 and stolen.json()["error"] == "reply_to_not_yours"

    got = y.client.post("/v1/inbox/receive", json={"visibility_seconds": 120}, headers=_h()).json()[
        "deliveries"
    ]
    assert len(got) == 1 and got[0]["message"]["body"] == {"q": "ready?"}
    reply = y.client.post(
        "/v1/messages", json={"reply_to": out["message_id"], "body": {"a": "yes"}}, headers=_h()
    )
    assert reply.status_code == 201 and reply.json()["recipient"] == "a/x"
    assert reply.json()["correlation_id"] == out["correlation_id"]
    assert len(x.client.post("/v1/inbox/receive", json={}, headers=_h()).json()["deliveries"]) == 1

    bad = x.client.post(
        "/v1/messages", json={"to": "b/y", "recipient_identity": "a/x", "body": {}}, headers=_h()
    )
    assert bad.status_code == 422 or bad.status_code == 400


def test_participants_are_listed_and_removed_over_rest(api_env: ApiEnv, tmp_path: Path) -> None:
    who = _setup(api_env, tmp_path)
    listed = who["a/x"].client.get("/v1/participants", params={"project": "a"}).json()
    assert [(p["address"], p["role"], p["status"], p["waiting"]) for p in listed] == [
        ("a/x", "dev", "active", False)
    ]
    assert who["a/x"].client.delete("/v1/participants/a/x", headers=_h()).status_code == 403
    removed = api_env.client.delete("/v1/participants/a/x", headers=_h())
    assert removed.status_code == 200 and removed.json()["address"] == "a/x"
    assert api_env.client.get("/v1/participants", params={"project": "a"}).json() == []
    kept = api_env.client.get("/v1/participants", params={"project": "a", "include_retired": True}).json()
    assert [p["status"] for p in kept] == ["retired"]
    assert who["a/x"].client.get("/v1/projects").status_code == 401  # the token died with the node


def test_projects_are_updated_and_removed_over_rest(api_env: ApiEnv, tmp_path: Path) -> None:
    who = _setup(api_env, tmp_path)
    moved = tmp_path / "moved"
    moved.mkdir()
    key = {"Idempotency-Key": "update-1"}
    body = {"project_dir": str(moved), "expected_version": 1}
    assert who["a/x"].client.put("/v1/projects/a", json=body, headers=_h()).status_code == 403
    done = api_env.client.put("/v1/projects/a", json=body, headers=key)
    assert done.status_code == 200 and done.json()["version"] == 2 and done.json()["changed"] is True
    assert api_env.client.put("/v1/projects/a", json=body, headers=key).json() == done.json()  # the replay
    stale = api_env.client.put("/v1/projects/a", json=body, headers=_h())
    assert stale.status_code == 409 and stale.json()["error"] == "version_conflict"
    taken = api_env.client.put(
        "/v1/projects/a", json={"project_dir": str(tmp_path / "b"), "expected_version": 2}, headers=_h()
    )
    assert taken.status_code == 409 and taken.json()["error"] == "project_root_taken"

    assert (
        who["a/x"].client.delete("/v1/projects/a", params={"expected_version": 2}, headers=_h()).status_code
        == 403
    )
    assert api_env.client.delete("/v1/projects/a", headers=_h()).status_code == 422  # a version is required
    busy = api_env.client.delete("/v1/projects/a", params={"expected_version": 2}, headers=_h())
    assert busy.status_code == 409 and busy.json()["error"] == "project_in_use"
    assert [p["address"] for p in busy.json()["details"]["participants"]] == ["a/x"]

    assert api_env.client.delete("/v1/participants/a/x", headers=_h()).status_code == 200
    gone = api_env.client.delete(
        "/v1/projects/a", params={"expected_version": 2}, headers={"Idempotency-Key": "r"}
    )
    assert gone.status_code == 200 and gone.json()["state"] == "retired" and gone.json()["former_name"] == "a"
    names = [p["name"] for p in api_env.client.get("/v1/projects").json()]
    assert "a" not in names and "b" in names
    everything = api_env.client.get("/v1/projects", params={"include_retired": True}).json()
    assert {p["name"]: p["state"] for p in everything}["b"] == "active"
    assert [p["former_name"] for p in everything if p["state"] == "retired"] == ["a"]
    missing = api_env.client.delete("/v1/projects/a", params={"expected_version": 3}, headers=_h())
    assert missing.status_code == 404
