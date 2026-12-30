"""Node and token routes: required keys, replay, authorization before cache, no secrets."""

import logging
from typing import Any

import pytest

from tests.api.conftest import ApiEnv
from trishul_agent_hub.auth.tokens import generate_token, hash_token

NODE = {"identity": "rest.agent", "kind": "specialist", "provider": "codex", "role": "core-engineer"}


def _key(value: str) -> dict[str, str]:
    return {"Idempotency-Key": value}


def _issue(env: ApiEnv, node_id: str, token: str, key: str, client: Any = None) -> Any:
    return (client or env.client).post(
        f"/v1/nodes/{node_id}/token", json={"verifier": hash_token(token)}, headers=_key(key)
    )


def test_node_create_issue_and_revoke_require_a_key(api_env: ApiEnv) -> None:
    node = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1")).json()
    verifier = {"verifier": hash_token(generate_token())}
    before = api_env.client.get("/v1/nodes").json()
    for blank in (None, "", " "):
        headers = {} if blank is None else _key(blank)
        for res in (
            api_env.client.post("/v1/nodes", json={**NODE, "identity": "rest.other"}, headers=headers),
            api_env.client.post(f"/v1/nodes/{node['id']}/token", json=verifier, headers=headers),
            api_env.client.delete(f"/v1/nodes/{node['id']}/token", headers=headers),
        ):
            assert res.status_code == 422, (blank, res.text)
            assert res.json()["error"] == "validation_error"
    assert api_env.client.get("/v1/nodes").json() == before


def test_replay_returns_the_stored_public_result(api_env: ApiEnv) -> None:
    first = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1"))
    again = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1"))
    assert (first.status_code, again.status_code) == (201, 201)
    assert first.json() == again.json()
    node_id = first.json()["id"]
    token = generate_token()
    issued = _issue(api_env, node_id, token, "issue-1")
    assert issued.status_code == 200
    assert issued.json() == {"node_id": node_id, "identity": "rest.agent"}
    assert _issue(api_env, node_id, token, "issue-1").json() == issued.json()
    revoked = api_env.client.delete(f"/v1/nodes/{node_id}/token", headers=_key("revoke-1"))
    assert revoked.status_code == 200
    again = api_env.client.delete(f"/v1/nodes/{node_id}/token", headers=_key("revoke-1"))
    assert again.status_code == 200 and again.json() == revoked.json()
    listed = api_env.client.get("/v1/events").json()["events"]
    events = [e["type"] for e in listed if e["entity_id"] == node_id]
    assert events == ["node.created", "token.issued", "token.revoked"]


def test_the_same_key_with_a_different_request_conflicts(api_env: ApiEnv) -> None:
    node_id = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1")).json()["id"]
    assert _issue(api_env, node_id, generate_token(), "issue-1").status_code == 200
    other = {**NODE, "identity": "rest.other"}
    res = api_env.client.post("/v1/nodes", json=other, headers=_key("create-1"))
    assert res.status_code == 409 and res.json()["error"] == "idempotency_conflict"
    res = _issue(api_env, node_id, generate_token(), "issue-1")
    assert res.status_code == 409 and res.json()["error"] == "idempotency_conflict"


def test_replayed_issue_never_reinstates_a_rotated_or_revoked_token(api_env: ApiEnv) -> None:
    node_id = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1")).json()["id"]
    first, second = generate_token(), generate_token()
    assert _issue(api_env, node_id, first, "issue-1").status_code == 200
    assert _issue(api_env, node_id, second, "issue-2").status_code == 200
    assert api_env.client_with(first).get("/v1/tasks").status_code == 401
    assert _issue(api_env, node_id, first, "issue-1").status_code == 200  # historical replay
    assert api_env.client_with(first).get("/v1/tasks").status_code == 401
    assert api_env.client_with(second).get("/v1/tasks").status_code == 200
    assert api_env.client.delete(f"/v1/nodes/{node_id}/token", headers=_key("revoke-1")).status_code == 200
    for key, token in (("issue-1", first), ("issue-2", second)):
        assert _issue(api_env, node_id, token, key).status_code == 200
        assert api_env.client_with(token).get("/v1/tasks").status_code == 401


def test_a_non_owner_is_refused_before_any_cache_read(api_env: ApiEnv) -> None:
    worker = api_env.add_node("rest.worker")
    node_id = api_env.client.post("/v1/nodes", json=NODE, headers=_key("k")).json()["id"]
    token = generate_token()
    assert _issue(api_env, node_id, token, "k").status_code == 200
    assert api_env.client.delete(f"/v1/nodes/{node_id}/token", headers=_key("k")).status_code == 200
    # The worker replays the owner's keys with the owner's exact requests.
    for res in (
        worker.client.post("/v1/nodes", json=NODE, headers=_key("k")),
        _issue(api_env, node_id, token, "k", client=worker.client),
        worker.client.delete(f"/v1/nodes/{node_id}/token", headers=_key("k")),
    ):
        assert res.status_code == 403
        assert res.json()["error"] == "forbidden"
        assert node_id not in res.text and "rest.agent" not in res.text


def test_no_plaintext_token_in_responses_logs_cache_or_events(
    api_env: ApiEnv, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    node_id = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1")).json()["id"]
    token = generate_token()
    verifier = hash_token(token)
    responses = [_issue(api_env, node_id, token, "issue-1"), _issue(api_env, node_id, token, "issue-1")]
    responses.append(api_env.client.get("/v1/nodes"))
    responses.append(api_env.client.get("/v1/events"))
    for res in responses:
        assert token not in res.text and verifier not in res.text
        assert "token" not in res.json() if isinstance(res.json(), dict) else True
    assert token not in caplog.text and verifier not in caplog.text
    with api_env.store.read() as rx:
        dump = " ".join(
            repr(tuple(r))
            for t in ("events", "idempotency_records")
            for r in rx.fetchall(f"SELECT * FROM {t}")
        )
    assert token not in dump and verifier not in dump


@pytest.mark.parametrize("verifier", ["", "hub_plaintext", "A" * 64, "a" * 63])
def test_a_malformed_verifier_is_rejected(api_env: ApiEnv, verifier: str) -> None:
    node_id = api_env.client.post("/v1/nodes", json=NODE, headers=_key("create-1")).json()["id"]
    res = api_env.client.post(
        f"/v1/nodes/{node_id}/token", json={"verifier": verifier}, headers=_key("issue-1")
    )
    assert res.status_code == 422
    node = next(n for n in api_env.client.get("/v1/nodes").json() if n["id"] == node_id)
    assert node["has_token"] is False
