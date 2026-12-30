"""M2 REST: the owner issues and revokes app credentials; app credentials are refused on REST."""

from uuid import uuid4

import pytest

from tests.api.conftest import ApiEnv
from trishul_agent_hub import cli as hub_cli
from trishul_agent_hub.auth.tokens import generate_token, hash_token


def test_owner_issues_rotates_and_revokes_an_app_credential(api_env: ApiEnv) -> None:
    first = generate_token()
    issued = api_env.client.post(
        "/v1/app-credentials",
        json={"app": "my-app", "provider": "codex", "verifier": hash_token(first)},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert issued.status_code == 201, issued.text
    assert issued.json()["app"] == "my-app" and "token_sha256" not in issued.text

    refused = api_env.client_with(first).get("/v1/bindings")
    assert refused.status_code == 403

    listed = api_env.client.get("/v1/bindings")
    assert listed.status_code == 200 and listed.json() == []

    revoked = api_env.client.post(
        "/v1/app-credentials/my-app/revoke", headers={"Idempotency-Key": uuid4().hex}
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked"] == 1

    again = api_env.client.post("/v1/app-credentials/my-app/revoke", headers={"Idempotency-Key": uuid4().hex})
    assert again.status_code == 409


def test_a_bad_app_name_is_refused(api_env: ApiEnv) -> None:
    response = api_env.client.post(
        "/v1/app-credentials",
        json={"app": "Bad Name", "provider": "codex", "verifier": hash_token(generate_token())},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 422


def _issue(api_env: ApiEnv, app: str, token: str) -> None:
    response = api_env.client.post(
        "/v1/app-credentials",
        json={"app": app, "provider": "codex", "verifier": hash_token(token)},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 201, response.text


def test_the_identity_endpoint_tells_each_credential_apart(api_env: ApiEnv) -> None:
    mine, other = generate_token(), generate_token()
    _issue(api_env, "my-app", mine)
    _issue(api_env, "other-app", other)

    assert api_env.client_with(mine).get("/v1/app-credentials/self").json() == {
        "identity": "app.my-app",
        "kind": "gateway",
        "app_credential": True,
    }
    assert api_env.client_with(other).get("/v1/app-credentials/self").json()["identity"] == "app.other-app"
    owner = api_env.client.get("/v1/app-credentials/self").json()
    assert owner["app_credential"] is False and owner["identity"] != "app.my-app"
    assert api_env.client_with(generate_token()).get("/v1/app-credentials/self").status_code == 401


def test_connect_accepts_only_the_apps_own_live_credential(
    api_env: ApiEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    def via_api(
        port: int, token: str, method: str, path: str, body: object = None, key: str | None = None
    ) -> object:
        response = api_env.client_with(token).request(method, "/v1" + path)
        if response.status_code >= 400:
            raise hub_cli.HubRequestError(response.status_code, response.text)
        return response.json()

    monkeypatch.setattr(hub_cli, "_request", via_api)
    mine, other = generate_token(), generate_token()
    owner = api_env.client.headers["Authorization"].removeprefix("Bearer ")
    _issue(api_env, "my-app", mine)
    _issue(api_env, "other-app", other)

    assert hub_cli._token_is_registered(0, mine, "my-app") is True
    assert hub_cli._token_is_registered(0, mine, "other-app") is False  # another app's credential
    assert hub_cli._token_is_registered(0, other, "my-app") is False
    assert hub_cli._token_is_registered(0, owner, "my-app") is False  # a node token, wrong kind
    assert hub_cli._token_is_registered(0, generate_token(), "my-app") is False  # unknown

    revoke = api_env.client.post(
        "/v1/app-credentials/my-app/revoke", headers={"Idempotency-Key": uuid4().hex}
    )
    assert revoke.status_code == 200, revoke.text
    assert hub_cli._token_is_registered(0, mine, "my-app") is False  # revoked


def test_a_verifier_with_a_trailing_newline_is_refused(api_env: ApiEnv) -> None:
    response = api_env.client.post(
        "/v1/app-credentials",
        json={"app": "my-app", "provider": "codex", "verifier": hash_token(generate_token()) + "\n"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 422
