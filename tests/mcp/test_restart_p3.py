"""A3.6: the inbox state survives a restart of the server on the same data directory."""

from datetime import timedelta

from tests.mcp.conftest import REVIEWER, ApiEnv, LiveServer, client_for
from tests.mcp.test_demo_p3 import REQUEST, setup_team
from trishul_agent_hub.app import create_app
from trishul_agent_hub.store.db import Store


def test_a3_6_unacked_delivery_is_redelivered_after_restart(api_env: ApiEnv, live: LiveServer) -> None:
    env = api_env
    t = setup_team(env, live)
    reviewer_token = t["reviewer"].token
    sent = t["engineer"].ok(
        "message_send", recipient_identity=REVIEWER, task_id=t["task"]["id"], idempotency_key="k", **REQUEST
    )
    (first,) = t["reviewer"].ok("inbox_receive")["deliveries"]

    live.stop()
    env.store.close()
    reopened = Store(env.settings.data_dir / "hub.db")
    app = create_app(env.settings, env.config, store=reopened, clock=env.clock, ids=env.ids)
    restarted = LiveServer(app).start()
    try:
        reviewer = client_for(restarted, reviewer_token)
        assert reviewer.ok("inbox_receive")["deliveries"] == []  # still claimed
        env.clock.advance(timedelta(seconds=301))
        (again,) = reviewer.ok("inbox_receive")["deliveries"]
        assert again["delivery_id"] == first["delivery_id"] == sent["delivery_id"]
        assert again["attempts"] == 2 and again["claim_token"] != first["claim_token"]
        stale = reviewer.call(
            "message_ack", delivery_id=first["delivery_id"], claim_token=first["claim_token"]
        )
        assert stale.is_error and stale.data["error"] == "stale_claim"
        ok = reviewer.ok("message_ack", delivery_id=again["delivery_id"], claim_token=again["claim_token"])
        assert ok["state"] == "ACKNOWLEDGED"
    finally:
        restarted.stop()
        reopened.close()
