"""H2.10 / A2.12: messaging state survives a restart of the app and the store."""

from datetime import timedelta
from typing import Any

from fastapi.testclient import TestClient

from tests.api.conftest import ApiEnv
from tests.api.test_messaging_api import ENGINEER, REVIEWER, Team
from tests.delivery_helpers import ack_http, receive_http
from trishul_agent_hub.app import create_app
from trishul_agent_hub.store.db import Store


def _table(store: Store, sql: str) -> list[dict[str, Any]]:
    with store.read() as rx:
        return [dict(r) for r in rx.fetchall(sql)]


def test_a2_12_claimed_delivery_is_redelivered_after_restart(api_env: ApiEnv) -> None:
    env = api_env
    team = Team(env)
    request = team.send(team.engineer, REVIEWER, key="restart-1", revision="git:abc")
    assert request.status_code == 201
    sent = request.json()
    (first,) = receive_http(team.reviewer.client, visibility_seconds=300).json()["deliveries"]
    answer = team.send(
        team.reviewer,
        ENGINEER,
        key="restart-2",
        type="clarification_response",
        body={"answer": "B"},
        expected_response="none",
    )
    assert answer.status_code == 201
    messages_before = _table(env.store, "SELECT * FROM messages ORDER BY id")
    deliveries_before = _table(env.store, "SELECT id, message_id, recipient_node FROM deliveries ORDER BY id")
    events_before = _table(env.store, "SELECT seq, type FROM events ORDER BY seq")

    # stop the app, close the store, reopen the same database file
    reviewer_token = team.reviewer.token
    env.client.close()
    env.store.close()
    reopened = Store(env.settings.data_dir / "hub.db")
    try:
        app = create_app(env.settings, env.config, store=reopened, clock=env.clock, ids=env.ids)
        reviewer = TestClient(app, headers={"Authorization": f"Bearer {reviewer_token}"})
        # the claim is still in force: nothing is visible before the timeout
        assert receive_http(reviewer).json() == {"deliveries": []}
        env.clock.advance(timedelta(seconds=301))
        (again,) = receive_http(reviewer).json()["deliveries"]
        assert again["delivery_id"] == first["delivery_id"] == sent["delivery_id"]
        assert again["claim_token"] != first["claim_token"] and again["attempts"] == 2
        assert again["message"]["body"] == {"question": "which way?"}
        stale = ack_http(reviewer, first)
        assert stale.status_code == 409 and stale.json()["error"] == "stale_claim"
        ok = ack_http(reviewer, again)
        assert ok.status_code == 200
        # the thread history is intact and nothing was duplicated
        assert _table(reopened, "SELECT * FROM messages ORDER BY id") == messages_before
        assert (
            _table(reopened, "SELECT id, message_id, recipient_node FROM deliveries ORDER BY id")
            == deliveries_before
        )
        assert (
            _table(reopened, "SELECT seq, type FROM events ORDER BY seq")[: len(events_before)]
            == events_before
        )
        assert reopened is not env.store
    finally:
        reopened.close()
