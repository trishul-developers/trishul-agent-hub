"""The stdio bridge over a live hub: relays messages, and turns failures into JSON-RPC errors."""

import io
import json

from tests.mcp.conftest import ApiEnv, LiveServer
from trishul_agent_hub.bridge import client_timeout_seconds, relay
from trishul_agent_hub.connect import mcp_url


def test_bridge_relays_messages_and_turns_failures_into_errors(api_env: ApiEnv, live: LiveServer) -> None:
    out = io.StringIO()
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}

    relay(
        [json.dumps(notification), json.dumps(listing), "", "not json"],
        out,
        mcp_url(live.port),
        api_env.owner_token,
        client_timeout_seconds(900),
    )
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert lines[0]["id"] == 1 and "tools" in lines[0]["result"]
    assert lines[1]["error"]["message"] == "the message is not valid JSON"

    refused = io.StringIO()
    relay([json.dumps(listing)], refused, mcp_url(live.port), "hub_not_a_token", client_timeout_seconds(900))
    failure = json.loads(refused.getvalue())
    assert failure["id"] == 1 and "401" in failure["error"]["message"]
