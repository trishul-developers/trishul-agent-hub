"""AV.4 over MCP: the next catalog tool call sees the new version without a restart."""

from uuid import uuid4

import yaml

from tests.api.conftest import ApiEnv
from tests.mcp.conftest import LiveServer, client_for


def test_av4_next_mcp_tool_call_sees_the_version_applied_over_rest(api_env: ApiEnv, live: LiveServer) -> None:
    owner = client_for(live, api_env.owner_token)
    assert owner.ok("catalog_get")["version"] == 1

    rest_files = api_env.client.get("/v1/catalog").json()["files"]
    data = yaml.safe_load(rest_files["providers.yaml"])
    data["providers"]["claude"]["daily_runs"] = 41
    applied = api_env.client.post(
        "/v1/catalog/apply",
        json={
            "files": {"providers.yaml": yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": api_env.client.get("/v1/catalog").json()["sha256"],
            "note": "rest",
        },
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert applied.status_code == 200

    seen = owner.ok("catalog_get")
    assert seen["version"] == 2
    assert seen["sha256"] == applied.json()["sha256"]


def test_av4_mcp_apply_is_seen_by_the_next_rest_request(api_env: ApiEnv, live: LiveServer) -> None:
    owner = client_for(live, api_env.owner_token)
    first = owner.ok("catalog_get")
    data = yaml.safe_load(first["files"]["providers.yaml"])
    data["providers"]["claude"]["daily_runs"] = 42

    applied = owner.ok(
        "catalog_apply",
        files={"providers.yaml": yaml.safe_dump(data, sort_keys=True)},
        expected_sha256=first["sha256"],
        note="mcp",
        idempotency_key=uuid4().hex,
    )

    assert applied["changed"] is True
    assert api_env.client.get("/v1/catalog").json()["version"] == applied["version"] == 2
