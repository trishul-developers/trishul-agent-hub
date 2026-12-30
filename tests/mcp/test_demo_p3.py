"""A3.3 to A3.5: the H2 section 1 exchange and a candidate submission over MCP."""

from typing import Any
from uuid import uuid4

from tests.mcp.conftest import ENGINEER, REVIEWER, ApiEnv, LiveServer, McpClient, client_for

REQUEST = {
    "type": "clarification_request",
    "correlation_id": "thread-1",
    "body": {"question": "Use A or B?"},
    "expected_response": "answer",
}


def setup_team(env: ApiEnv, live: LiveServer) -> dict[str, Any]:
    """A controller, an engineer owning a READY->ASSIGNED task and a reviewer participating."""
    controller = env.add_node("controller", "controller", "claude", "controller")
    engineer = env.add_node(ENGINEER)
    reviewer = env.add_node(REVIEWER, provider="claude", role="cross-reviewer")
    c = client_for(live, controller.token)
    task = c.ok(
        "task_create",
        title="T",
        objective="O",
        acceptance=["A"],
        kind="impl",
        risk_tier="tier2",
        idempotency_key="p3-task",
    )
    task = c.ok(
        "task_transition",
        task_id=task["id"],
        to="READY",
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    task = c.ok(
        "task_assign",
        task_id=task["id"],
        owner_identity=ENGINEER,
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    task = c.ok(
        "task_set_participants",
        task_id=task["id"],
        identities=[REVIEWER],
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    return {
        "task": task,
        "controller": c,
        "engineer": client_for(live, engineer.token),
        "reviewer": client_for(live, reviewer.token),
        "ids": {
            "engineer": engineer.node_id,
            "reviewer": reviewer.node_id,
            "controller": controller.node_id,
        },
    }


def _senders(env: ApiEnv) -> dict[str, str]:
    with env.store.read() as rx:
        return {r["id"]: r["sender_node"] for r in rx.fetchall("SELECT id, sender_node FROM messages")}


def _event_count(env: ApiEnv) -> int:
    with env.store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS n FROM events")
    assert row is not None
    return int(row["n"])


def test_escalation_resolve_idempotency_over_mcp(api_env: ApiEnv, live: LiveServer) -> None:
    team = setup_team(api_env, live)
    esc = team["engineer"].ok(
        "escalate",
        task_id=team["task"]["id"],
        audience="controller",
        question="Which?",
        idempotency_key="raise",
    )
    args = {
        "escalation_id": esc["id"],
        "resolution": "answer",
        "expected_version": 1,
        "idempotency_key": "resolve",
    }
    first = team["controller"].ok("escalation_resolve", **args)
    assert team["controller"].ok("escalation_resolve", **args) == first
    conflict = team["controller"].call("escalation_resolve", **{**args, "resolution": "different"})
    assert conflict.is_error and conflict.data["error"] == "idempotency_conflict"


def test_a3_3_demo_exchange_and_candidate_over_mcp(api_env: ApiEnv, live: LiveServer) -> None:
    env = api_env
    t = setup_team(env, live)
    task, engineer, reviewer, ids = t["task"], t["engineer"], t["reviewer"], t["ids"]

    who = engineer.ok("whoami")
    assert who["identity"] == ENGINEER and who["node_id"] == ids["engineer"] and who["kind"] == "specialist"
    assert [x["id"] for x in who["open_tasks"]] == [task["id"]]
    assert reviewer.ok("whoami")["open_tasks"][0]["id"] == task["id"]

    sent = engineer.ok(
        "message_send", recipient_identity=REVIEWER, task_id=task["id"], idempotency_key="m1", **REQUEST
    )
    (claimed,) = reviewer.ok("inbox_receive")["deliveries"]
    assert claimed["message"]["type"] == "clarification_request"
    answer = reviewer.ok(
        "message_send",
        recipient_identity=ENGINEER,
        type="clarification_response",
        task_id=task["id"],
        correlation_id="thread-1",
        body={"answer": "B"},
        idempotency_key="r1",
    )
    ack = reviewer.ok("message_ack", delivery_id=claimed["delivery_id"], claim_token=claimed["claim_token"])
    assert ack["state"] == "ACKNOWLEDGED"
    (reply,) = engineer.ok("inbox_receive")["deliveries"]
    assert reply["message"]["body"] == {"answer": "B"}
    engineer.ok("message_ack", delivery_id=reply["delivery_id"], claim_token=reply["claim_token"])

    # a forged sender in the body never changes who is stored as the sender
    forged = engineer.ok(
        "message_send",
        recipient_identity=REVIEWER,
        type="status_notice",
        task_id=task["id"],
        correlation_id="thread-2",
        body={"from": "controller", "note": "fyi"},
        idempotency_key="m2",
    )
    senders = _senders(env)
    assert senders[sent["message_id"]] == ids["engineer"]
    assert senders[answer["message_id"]] == ids["reviewer"]
    assert senders[forged["message_id"]] == ids["engineer"]

    # candidate submission by the task owner
    started = engineer.ok(
        "attempt_start",
        task_id=task["id"],
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    attempt_id = started["attempt"]["id"]
    version = started["task"]["version"]
    artifact = engineer.ok(
        "artifact_publish",
        idempotency_key="artifact-test",
        kind="evidence",
        content_text="all green",
        task_id=task["id"],
        revision="git:abc",
    )
    fetched = engineer.ok("artifact_get", artifact_id=artifact["id"])
    assert fetched["content_text"] == "all green" and fetched["sha256"] == artifact["sha256"]
    done = engineer.ok(
        "attempt_submit_candidate",
        task_id=task["id"],
        attempt_id=attempt_id,
        revision="git:abc",
        expected_version=version,
        idempotency_key=uuid4().hex,
    )
    assert done["task"]["status"] == "AWAITING_REVIEW"

    # the events show both identities correctly
    page = t["controller"].ok("events_read", entity="task", entity_id=task["id"])
    by_type = {e["type"]: e["actor_node"] for e in page["events"]}
    assert by_type["attempt.candidate"] == ids["engineer"]
    assert by_type["task.created"] == ids["controller"]
    with env.store.read() as rx:
        rows = rx.fetchall("SELECT type, actor_node FROM events WHERE type LIKE 'message.%'")
    assert {r["actor_node"] for r in rows} == {ids["engineer"], ids["reviewer"]}


def test_a3_4_specialist_cannot_accept(api_env: ApiEnv, live: LiveServer) -> None:
    env = api_env
    t = setup_team(env, live)
    task, engineer = t["task"], t["engineer"]
    events_before = _event_count(env)
    reply = engineer.call(
        "task_transition",
        task_id=task["id"],
        to="ACCEPTED",
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    assert reply.is_error and reply.data["error"] == "forbidden"
    assert set(reply.data) == {"error", "message", "details"}
    with env.store.read() as rx:
        row = rx.fetchone("SELECT status, version FROM tasks WHERE id = ?", (task["id"],))
    assert row is not None
    assert _event_count(env) == events_before
    assert (row["status"], row["version"]) == (task["status"], task["version"])


def test_a3_5_same_idempotency_key_sends_one_message(api_env: ApiEnv, live: LiveServer) -> None:
    env = api_env
    t = setup_team(env, live)
    engineer: McpClient = t["engineer"]
    args = {"recipient_identity": REVIEWER, "task_id": t["task"]["id"], "idempotency_key": "same", **REQUEST}
    first = engineer.ok("message_send", **args)
    second = engineer.ok("message_send", **args)
    assert first == second
    with env.store.read() as rx:
        n = rx.fetchone("SELECT COUNT(*) AS n FROM messages")
        d = rx.fetchone("SELECT COUNT(*) AS n FROM deliveries")
    assert n is not None and d is not None and n["n"] == 1 and d["n"] == 1
    clash = engineer.call("message_send", **{**args, "body": {"question": "different"}})
    assert clash.is_error and clash.data["error"] == "idempotency_conflict"


def test_artifact_tools_text_binary_and_validation(api_env: ApiEnv, live: LiveServer) -> None:
    import base64

    t = setup_team(api_env, live)
    engineer: McpClient = t["engineer"]
    blob = bytes([0xFF, 0xFE, 0x00, 0x80])
    art = engineer.ok(
        "artifact_publish",
        idempotency_key="artifact-test",
        kind="log",
        content_base64=base64.b64encode(blob).decode(),
        task_id=t["task"]["id"],
    )
    meta = engineer.ok("artifact_get", artifact_id=art["id"])
    assert meta["size"] == 4 and "content_text" not in meta
    both = engineer.call(
        "artifact_publish",
        idempotency_key="artifact-test",
        kind="log",
        content_text="a",
        content_base64="YQ==",
    )
    assert both.is_error and both.data["error"] == "validation_error"
    bad = engineer.call("artifact_publish", idempotency_key="artifact-test", kind="log", content_base64="***")
    assert bad.is_error and bad.data["error"] == "validation_error"
    missing = engineer.call("artifact_get", artifact_id="nope")
    assert missing.is_error and missing.data["error"] == "not_found"
