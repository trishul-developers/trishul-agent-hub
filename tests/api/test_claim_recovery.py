"""The recovery route authenticates the recipient and never mutates the claim."""

import secrets

from tests.api.conftest import ApiEnv
from tests.api.test_messaging_api import REVIEWER, Team


def test_claim_recovery_requires_recipient_and_token(api_env: ApiEnv) -> None:
    team = Team(api_env)
    team.send(team.engineer, REVIEWER)
    response = team.reviewer.client.post(
        "/v1/inbox/receive",
        json={"claim_seed": secrets.token_hex(32)},
        headers={"Idempotency-Key": "receive"},
    )
    assert response.status_code == 200
    (claim,) = response.json()["deliveries"]
    url = f"/v1/deliveries/{claim['delivery_id']}/claim-status"
    body = {"claim_token": claim["claim_token"]}
    assert team.engineer.client.post(url, json=body).status_code == 403
    assert team.reviewer.client.post(url, json={"claim_token": "wrong"}).status_code == 409
    status = team.reviewer.client.post(url, json=body)
    assert status.status_code == 200
    assert status.json() == {
        "version": claim["version"],
        "state": "CLAIMED",
        "visible_after": claim["visible_after"],
    }
