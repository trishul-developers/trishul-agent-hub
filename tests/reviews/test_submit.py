"""A4.1, A4.2 and the review submission rules (PLAN 3.2)."""

import json
from typing import Any
from uuid import uuid4

import pytest

from tests.delivery_helpers import receive
from tests.reviews.conftest import RevEnv
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    IdempotencyConflict,
    IllegalState,
    NotFound,
    StaleRevision,
    VersionConflict,
)
from trishul_agent_hub.store.db import Tx

FINDING = {"severity": "major", "file": "src/a.py", "line": 7, "text": "off by one"}


def test_a4_1_review_of_an_older_revision_is_stale(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting(revision="rev1")
    env.review(env.reviewer, task, "changes_requested", findings=[FINDING])
    task = env.candidate(env.current(task), "rev2")
    events_before = len(env.events())
    with pytest.raises(StaleRevision) as info:
        env.review(env.reviewer, task, revision="rev1")
    assert info.value.code == "stale_revision"
    assert info.value.revision == "rev1" and info.value.latest == "rev2"
    assert env.count("reviews") == 1 and len(env.events()) == events_before
    assert env.current(task).status == "AWAITING_REVIEW"


def test_a4_1_task_owner_cannot_review_its_own_task(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting(participants=[env.reviewer])
    with pytest.raises(Forbidden) as info:
        env.review(env.engineer, task)
    assert info.value.operation == "review.submit"
    # even a task owner that also lists itself as participant is not a reviewer of its own work
    task = env.tasks.set_participants(
        env.controller, task.id, [env.engineer], task.version, idempotency_key=uuid4().hex
    )
    with pytest.raises(Forbidden):
        env.review(env.engineer, task)
    assert env.count("reviews") == 0


@pytest.mark.parametrize("who", ["controller", "outsider", "owner", "policy"])
def test_only_participating_reviewers_may_submit(rev_env: RevEnv, who: str) -> None:
    env = rev_env
    task = env.awaiting()
    events_before = len(env.events())
    with pytest.raises(Forbidden):
        env.review(getattr(env, who), task)
    assert env.count("reviews") == 0 and len(env.events()) == events_before


def test_review_requires_awaiting_review(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "changes_requested", findings=[FINDING])
    running = env.current(task)
    assert running.status == "RUNNING"
    with pytest.raises(IllegalState) as info:
        env.review(env.reviewer, running, revision="rev1")
    assert info.value.code == "illegal_state" and info.value.status == "RUNNING"
    assert env.count("reviews") == 1


def test_review_of_unknown_task_is_not_found(rev_env: RevEnv) -> None:
    with pytest.raises(NotFound):
        rev_env.reviews.submit_review(
            rev_env.reviewer, "missing", "rev1", "approve", "s", [], 1, idempotency_key="k"
        )


def test_approve_stores_row_events_and_notifies_the_owner(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    minor = {"severity": "nit", "text": "rename"}
    result = env.review(env.reviewer, task, "approve", findings=[minor])
    review = result.review
    assert review.task_id == task.id and review.reviewer_node == env.reviewer
    assert review.revision == "rev1" and review.verdict == "approve" and review.summary == "summary"
    assert review.findings == [minor] and review.created_at is not None
    # an approval changes nothing on the task
    assert result.task == env.current(task) and result.task.status == "AWAITING_REVIEW"
    assert result.task.version == task.version
    submitted = [e for e in env.events("review.") if e[0] == ev.REVIEW_SUBMITTED]
    assert len(submitted) == 1
    _, actor, details = submitted[0]
    assert actor == env.reviewer
    assert details["review_id"] == review.id and details["verdict"] == "approve"
    assert details["revision"] == "rev1" and details["reviewer_node"] == env.reviewer
    (delivery,) = receive(env.deliveries, env.engineer)
    msg = delivery.message
    assert msg["type"] == "review_findings" and msg["sender_node"] == env.reviewer
    assert msg["revision"] == "rev1" and msg["task_id"] == task.id
    assert msg["body"] == {
        "review_id": review.id,
        "verdict": "approve",
        "summary": "summary",
        "findings": [minor],
    }
    # the reviewer does not get a copy; nobody else is notified
    assert receive(env.deliveries, env.reviewer) == []


def test_a4_2_changes_requested_returns_the_task_to_running(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    policy_events_before = [e for e in env.events("task.status_changed") if e[1] == env.policy]
    result = env.review(env.reviewer, task, "changes_requested", findings=[FINDING])
    assert result.review.verdict == "changes_requested"
    current = env.current(task)
    assert result.task == current
    assert current.status == "RUNNING" and current.status_reason == "changes_requested"
    assert current.version == task.version + 1
    changed = [e for e in env.events("task.status_changed") if e[1] == env.policy]
    assert len(changed) == len(policy_events_before) + 1
    _, actor, details = changed[-1]
    assert actor == env.policy
    assert details["from"] == "AWAITING_REVIEW" and details["to"] == "RUNNING"
    assert details["reason"] == "changes_requested"
    assert details["reviewer_node"] == env.reviewer and details["review_id"] == result.review.id
    (delivery,) = receive(env.deliveries, env.engineer)
    assert delivery.message["type"] == "review_findings"
    assert delivery.message["expected_response"] == "action"
    assert delivery.message["body"]["findings"] == [FINDING]
    # the author then starts a new attempt, as H1.05 allows
    again = env.tasks.start_attempt(env.engineer, task.id, None, current.version, idempotency_key=uuid4().hex)
    assert again.task.status == "RUNNING" and again.attempt.n == 2


def test_submit_is_atomic_when_the_transition_fails(rev_env: RevEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = rev_env
    task = env.awaiting()
    original = EventLog.emit

    def failing(
        self: EventLog, tx: Tx, entity: str, entity_id: str, type: str, actor: str, details: dict[str, Any]
    ) -> str:
        if type == ev.TASK_STATUS_CHANGED:
            raise RuntimeError("boom before commit")
        return original(self, tx, entity, entity_id, type, actor, details)

    monkeypatch.setattr(EventLog, "emit", failing)
    events_before = len(env.events())
    with pytest.raises(RuntimeError):
        env.review(env.reviewer, task, "changes_requested", findings=[FINDING], key="atomic")
    monkeypatch.setattr(EventLog, "emit", original)
    assert env.count("reviews") == 0
    assert env.count("messages", "type = 'review_findings'") == 0
    assert env.count("idempotency_records", "key = 'atomic'") == 0
    assert len(env.events()) == events_before
    assert env.current(task) == task


def test_submit_is_idempotent(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    first = env.review(env.reviewer, task, "changes_requested", findings=[FINDING], key="k1")
    again = env.review(env.reviewer, task, "changes_requested", findings=[FINDING], key="k1")
    assert again == first
    assert env.count("reviews") == 1
    assert env.count("messages", "type = 'review_findings'") == 1
    assert env.current(task).version == task.version + 1
    with pytest.raises(IdempotencyConflict):
        env.review(env.reviewer, task, "changes_requested", findings=[FINDING], key="k1", revision="other")
    with pytest.raises(DomainValidationError):
        env.reviews.submit_review(
            env.reviewer, task.id, "rev1", "approve", "s", [], task.version, idempotency_key=" "
        )


@pytest.mark.parametrize(
    "findings",
    [
        [{"severity": "critical", "text": "x"}],
        [{"severity": "major"}],
        [{"severity": "major", "text": ""}],
        [{"severity": "major", "text": "x", "extra": 1}],
        [{"severity": "major", "text": "x", "line": "seven"}],
        [{"severity": "major", "text": "x", "line": 0}],
        ["just text"],
    ],
)
def test_findings_are_validated(rev_env: RevEnv, findings: list[Any]) -> None:
    env = rev_env
    task = env.awaiting()
    with pytest.raises(DomainValidationError):
        env.review(env.reviewer, task, findings=findings)
    assert env.count("reviews") == 0


@pytest.mark.parametrize(
    ("verdict", "summary", "revision"),
    [("maybe", "s", "rev1"), ("approve", " ", "rev1"), ("approve", "s", "")],
)
def test_review_fields_are_validated(rev_env: RevEnv, verdict: str, summary: str, revision: str) -> None:
    env = rev_env
    task = env.awaiting()
    with pytest.raises(DomainValidationError):
        env.reviews.submit_review(
            env.reviewer, task.id, revision, verdict, summary, [], task.version, idempotency_key="k"
        )
    assert env.count("reviews") == 0


def test_list_reviews_is_permission_filtered(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting(participants=[env.reviewer, env.codex_reviewer])
    first = env.review(env.reviewer, task, "approve").review
    second = env.review(env.codex_reviewer, task, "approve").review
    for reader in (env.owner, env.controller, env.engineer, env.reviewer, env.policy):
        listed = env.reviews.list_reviews(reader, task.id)
        assert [r.id for r in listed] == [first.id, second.id]
    assert json.dumps([r.to_dict() for r in listed])
    with pytest.raises(Forbidden) as info:
        env.reviews.list_reviews(env.outsider, task.id)
    assert info.value.operation == "review.read"
    with pytest.raises(NotFound):
        env.reviews.list_reviews(env.owner, "missing")


@pytest.mark.parametrize("verdict", ["approve", "changes_requested"])
def test_submit_rejects_stale_version_without_side_effects(rev_env: RevEnv, verdict: str) -> None:
    env = rev_env
    task = env.awaiting()
    events = len(env.events())
    with pytest.raises(VersionConflict):
        env.reviews.submit_review(env.reviewer, task.id, "rev1", verdict, "s", [], task.version - 1, "stale")
    assert env.count("reviews") == 0
    assert env.count("messages", "type = 'review_findings'") == 0
    assert env.count("idempotency_records", "key = 'stale'") == 0
    assert len(env.events()) == events and env.current(task) == task


def test_submit_version_is_part_of_idempotency_request(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    first = env.review(env.reviewer, task, "changes_requested", key="version")
    assert env.review(env.reviewer, task, "changes_requested", key="version") == first
    with pytest.raises(IdempotencyConflict):
        env.review(env.reviewer, env.current(task), "changes_requested", key="version")


@pytest.mark.parametrize("target", ["INTEGRATING", "VERIFYING", "ACCEPTED"])
def test_generic_transition_cannot_enter_acceptance_states(rev_env: RevEnv, target: str) -> None:
    env = rev_env
    task = env.awaiting()
    before = len(env.events())
    with pytest.raises(DomainValidationError):
        env.tasks.transition(env.controller, task.id, target, task.version, idempotency_key=uuid4().hex)
    assert env.current(task) == task and len(env.events()) == before
