"""The messenger tools over MCP: project, role, participant and message tools."""

from pathlib import Path
from uuid import uuid4

from tests.api.test_messenger_api import _participant
from tests.mcp.conftest import ApiEnv, LiveServer, client_for


def test_messenger_tools_end_to_end(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    owner = client_for(live, api_env.owner_token)
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
        project = owner.ok(
            "project_register", project_dir=str(tmp_path / name), name=name, idempotency_key=uuid4().hex
        )
        assert project["name"] == name and project["created"] is True
        role = owner.ok(
            "role_define",
            project=name,
            name="dev",
            instructions="Do the work.",
            idempotency_key=uuid4().hex,
        )
        assert role["version"] == 1
    x = _participant(api_env, "a", "x", "dev")
    y = _participant(api_env, "b", "y", "dev")
    ax, by = client_for(live, x.token), client_for(live, y.token)

    assert {p["name"] for p in ax.ok("project_list")} >= {"a", "b"}
    roles = ax.ok("role_list", project="a")
    assert roles[0]["instructions"] == "Do the work."
    assert "instructions" not in ax.ok("role_list", project="b")[0]
    assert [p["address"] for p in ax.ok("participant_list", project="a")] == ["a/x"]

    sent = ax.ok("message_send", to="b/y", body={"q": "ready?"}, idempotency_key=uuid4().hex)
    assert sent["state"] == "PENDING" and sent["recipient"] == "b/y"
    assert ax.ok("message_status", message_id=sent["message_id"])["state"] == "PENDING"
    refused = by.call("message_status", message_id=sent["message_id"])
    assert refused.is_error and "not_sender" in refused.text

    (delivery,) = by.ok("inbox_receive", visibility_seconds=120)["deliveries"]
    assert delivery["message"]["body"] == {"q": "ready?"}
    reply = by.ok("message_send", reply_to=sent["message_id"], body={"a": "yes"}, idempotency_key=uuid4().hex)
    assert reply["recipient"] == "a/x" and reply["correlation_id"] == sent["correlation_id"]
    bad = ax.call("message_send", to="y", body={}, idempotency_key=uuid4().hex)
    assert bad.is_error and "recipient_not_addressable" in bad.text

    removed = owner.ok("participant_remove", address="b/y", idempotency_key=uuid4().hex)
    assert removed["address"] == "b/y"


def test_project_update_and_remove_tools(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    owner = client_for(live, api_env.owner_token)
    (tmp_path / "a").mkdir()
    owner.ok("project_register", project_dir=str(tmp_path / "a"), name="a", idempotency_key=uuid4().hex)
    owner.ok("role_define", project="a", name="dev", instructions="Work.", idempotency_key=uuid4().hex)
    x = _participant(api_env, "a", "x", "dev")
    ax = client_for(live, x.token)
    (tmp_path / "moved").mkdir()

    (listed,) = [p for p in owner.ok("project_list") if p["name"] == "a"]
    assert listed["version"] == 1 and listed["state"] == "active"
    refused = ax.call(
        "project_update",
        project="a",
        project_dir=str(tmp_path / "moved"),
        expected_version=1,
        idempotency_key=uuid4().hex,
    )
    assert refused.is_error and "forbidden" in refused.text
    moved = owner.ok(
        "project_update",
        project="a",
        project_dir=str(tmp_path / "moved"),
        expected_version=1,
        idempotency_key=uuid4().hex,
    )
    assert moved["version"] == 2 and moved["changed"] is True

    busy = owner.call("project_remove", project="a", expected_version=2, idempotency_key=uuid4().hex)
    assert busy.is_error and "project_in_use" in busy.text and "a/x" in busy.text
    owner.ok("participant_remove", address="a/x", idempotency_key=uuid4().hex)
    gone = owner.ok("project_remove", project="a", expected_version=2, idempotency_key=uuid4().hex)
    assert gone["state"] == "retired" and gone["former_name"] == "a"
    assert "a" not in {p["name"] for p in owner.ok("project_list")}
    assert any(p["state"] == "retired" for p in owner.ok("project_list", include_retired=True))
