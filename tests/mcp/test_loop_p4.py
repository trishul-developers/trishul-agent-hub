"""A4.6: the P4 core loop over MCP with three tokens (controller, codex engineer, claude reviewer)."""

from typing import Any
from uuid import uuid4

from tests.mcp.conftest import ENGINEER, REVIEWER, ApiEnv, LiveServer, McpClient
from tests.mcp.test_demo_p3 import setup_team

MAJOR = {"severity": "major", "file": "src/a.py", "line": 12, "text": "off by one"}
NIT = {"severity": "nit", "text": "rename"}


def _submit(engineer: McpClient, task: dict[str, Any], revision: str) -> dict[str, Any]:
    started = engineer.ok(
        "attempt_start",
        task_id=task["id"],
        expected_version=task["version"],
        idempotency_key=uuid4().hex,
    )
    done = engineer.ok(
        "attempt_submit_candidate",
        task_id=task["id"],
        attempt_id=started["attempt"]["id"],
        revision=revision,
        expected_version=started["task"]["version"],
        idempotency_key=uuid4().hex,
    )
    assert done["task"]["status"] == "AWAITING_REVIEW"
    return dict(done["task"])


def test_a4_6_review_loop_over_mcp(api_env: ApiEnv, live: LiveServer) -> None:
    env = api_env
    t = setup_team(env, live)
    controller, engineer, reviewer, ids = t["controller"], t["engineer"], t["reviewer"], t["ids"]
    task = t["task"]
    tid = task["id"]

    # candidate rev1, then the reviewer requests changes
    task = _submit(engineer, task, "rev1")
    first = reviewer.ok(
        "review_submit",
        task_id=tid,
        revision="rev1",
        verdict="changes_requested",
        expected_version=task["version"],
        summary="needs a fix",
        findings=[MAJOR],
        idempotency_key="rv1",
    )
    assert first["review"]["reviewer_node"] == ids["reviewer"]
    assert first["task"]["status"] == "RUNNING" and first["task"]["status_reason"] == "changes_requested"
    replay = reviewer.ok(
        "review_submit",
        task_id=tid,
        revision="rev1",
        verdict="changes_requested",
        summary="needs a fix",
        findings=[MAJOR],
        expected_version=task["version"],
        idempotency_key="rv1",
    )
    assert replay == first
    conflict = reviewer.call(
        "review_submit",
        task_id=tid,
        revision="rev1",
        verdict="changes_requested",
        summary="needs a fix",
        findings=[MAJOR],
        expected_version=first["task"]["version"],
        idempotency_key="rv1",
    )
    assert conflict.is_error and conflict.data["error"] == "idempotency_conflict"
    (delivery,) = engineer.ok("inbox_receive")["deliveries"]
    assert delivery["message"]["type"] == "review_findings"
    assert delivery["message"]["sender_node"] == ids["reviewer"]
    assert delivery["message"]["body"]["findings"] == [MAJOR]
    engineer.ok("message_ack", delivery_id=delivery["delivery_id"], claim_token=delivery["claim_token"])

    # the author reworks and submits rev2
    task = _submit(engineer, first["task"], "rev2")

    # wrong callers and wrong revisions are refused with the REST error body
    stale = reviewer.call(
        "review_submit",
        task_id=tid,
        revision="rev1",
        verdict="approve",
        summary="s",
        expected_version=task["version"],
        idempotency_key="old",
    )
    assert stale.is_error and stale.data["error"] == "stale_revision"
    assert stale.data["details"]["latest_revision"] == "rev2"
    own = engineer.call(
        "review_submit",
        task_id=tid,
        revision="rev2",
        verdict="approve",
        summary="s",
        expected_version=task["version"],
        idempotency_key="own",
    )
    assert own.is_error and own.data["error"] == "forbidden"
    early = controller.call(
        "task_accept",
        task_id=tid,
        revision="rev2",
        expected_version=task["version"],
        idempotency_key="early",
    )
    assert early.is_error and early.data["error"] == "gate_not_satisfied"
    assert early.data["details"]["reason"] == "no_approval"
    by_engineer = engineer.call(
        "task_accept", task_id=tid, revision="rev2", expected_version=task["version"], idempotency_key="e"
    )
    assert by_engineer.is_error and by_engineer.data["error"] == "forbidden"

    # approve rev2 (replaying the call with the same key returns the same review)
    approve_args = {
        "task_id": tid,
        "revision": "rev2",
        "verdict": "approve",
        "expected_version": task["version"],
        "summary": "looks good",
        "findings": [NIT],
        "idempotency_key": "rv2",
    }
    approved = reviewer.ok("review_submit", **approve_args)
    assert reviewer.ok("review_submit", **approve_args) == approved
    assert approved["task"]["status"] == "AWAITING_REVIEW"
    listed = engineer.ok("review_list", task_id=tid)
    assert [r["verdict"] for r in listed] == ["changes_requested", "approve"]
    assert [r["revision"] for r in listed] == ["rev1", "rev2"]

    # the controller accepts rev2
    accepted = controller.ok(
        "task_accept",
        task_id=tid,
        revision="rev2",
        expected_version=approved["task"]["version"],
        merged_revision="merge-1",
        idempotency_key="acc",
    )
    assert accepted["status"] == "ACCEPTED"
    assert controller.ok("task_get", task_id=tid)["status"] == "ACCEPTED"

    # the events show the three identities and the policy transition
    page = controller.ok("events_read", entity="task", entity_id=tid)
    seen = [(e["type"], e["actor_node"], e["details"]) for e in page["events"]]
    review_events = [(a, d["verdict"]) for ty, a, d in seen if ty == "review.submitted"]
    assert review_events == [(ids["reviewer"], "changes_requested"), (ids["reviewer"], "approve")]
    policy_steps = [d for ty, a, d in seen if ty == "task.status_changed" and a == env.policy_id]
    assert [(d["from"], d["to"]) for d in policy_steps] == [("AWAITING_REVIEW", "RUNNING")]
    assert policy_steps[0]["reviewer_node"] == ids["reviewer"]
    tail = [(ty, a) for ty, a, _ in seen[-4:]]
    assert tail == [("task.status_changed", ids["controller"])] * 3 + [("task.accepted", ids["controller"])]
    assert seen[-1][2]["revision"] == "rev2" and seen[-1][2]["merged_revision"] == "merge-1"
    who = reviewer.ok("whoami")
    assert who["identity"] == REVIEWER and who["open_tasks"] == []
    assert engineer.ok("whoami")["identity"] == ENGINEER


def test_review_version_and_generic_acceptance_transitions_over_mcp(
    api_env: ApiEnv, live: LiveServer
) -> None:
    team = setup_team(api_env, live)
    controller, engineer, reviewer = team["controller"], team["engineer"], team["reviewer"]
    task = _submit(engineer, team["task"], "rev1")
    for verdict in ("approve", "changes_requested"):
        result = reviewer.call(
            "review_submit",
            task_id=task["id"],
            revision="rev1",
            verdict=verdict,
            summary="s",
            expected_version=task["version"] - 1,
            idempotency_key=verdict,
        )
        assert result.is_error and result.data["error"] == "version_conflict"
    for target in ("INTEGRATING", "VERIFYING", "ACCEPTED"):
        result = controller.call(
            "task_transition",
            task_id=task["id"],
            to=target,
            expected_version=task["version"],
            idempotency_key=uuid4().hex,
        )
        assert result.is_error and result.data["error"] == "validation_error"
    assert reviewer.ok("review_list", task_id=task["id"]) == []
