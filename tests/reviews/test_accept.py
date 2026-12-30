"""A4.3, A4.4, A4.5 and the acceptance rules (PLAN 3.2)."""

from typing import Any
from uuid import uuid4

import pytest

from tests.reviews.conftest import RevEnv
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.tasks import Task, TaskFields
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    GateNotSatisfied,
    IdempotencyConflict,
    IllegalState,
    NotFound,
    StaleRevision,
    VersionConflict,
)
from trishul_agent_hub.store.db import Tx

BLOCKING = {"severity": "blocking", "text": "data loss"}
MAJOR = {"severity": "major", "text": "wrong result"}
MINOR = {"severity": "minor", "text": "naming"}
NIT = {"severity": "nit", "text": "typo"}


def accept(env: RevEnv, task: Task, actor: str | None = None, **kw: Any) -> Task:
    current = env.current(task)
    return env.reviews.accept_task(
        actor if actor is not None else env.controller,
        task.id,
        kw.pop("revision", env.latest_revision(task)),
        kw.pop("expected_version", current.version),
        idempotency_key=kw.pop("key", env.ids.new()),
        **kw,
    )


def reason_of(info: pytest.ExceptionInfo[GateNotSatisfied]) -> str:
    return str(info.value.details["reason"])


@pytest.mark.parametrize("tier", ["tier1", "tier2"])
def test_a4_3_same_provider_approval_does_not_satisfy_a_cross_provider_tier(
    rev_env: RevEnv, tier: str
) -> None:
    env = rev_env
    task = env.awaiting(risk_tier=tier, participants=[env.reviewer, env.codex_reviewer])
    env.review(env.codex_reviewer, task, "approve")  # codex reviews codex-owned work
    with pytest.raises(GateNotSatisfied) as info:
        accept(env, task)
    assert info.value.code == "gate_not_satisfied" and reason_of(info) == "cross_provider_required"
    assert env.current(task).status == "AWAITING_REVIEW"
    env.review(env.reviewer, task, "approve")  # claude reviews codex-owned work
    accepted = accept(env, task)
    assert accepted.status == "ACCEPTED"


def test_a4_3_same_provider_is_enough_for_tier3(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting(risk_tier="tier3", participants=[env.codex_reviewer])
    env.review(env.codex_reviewer, task, "approve")
    assert accept(env, task).status == "ACCEPTED"


def test_a4_3_cross_provider_rule_comes_from_configuration(rev_env: RevEnv) -> None:
    from trishul_agent_hub.domain.reviews import ReviewService

    env = rev_env
    strict = ReviewService(env.store, env.clock, env.ids, env.tasks, cross_provider_tiers=["tier3"])
    task = env.awaiting(risk_tier="tier3", participants=[env.codex_reviewer])
    env.review(env.codex_reviewer, task, "approve")
    with pytest.raises(GateNotSatisfied):
        strict.accept_task(env.controller, task.id, "rev1", env.current(task).version, idempotency_key="k")


def test_gate_needs_an_approval_at_the_revision(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    with pytest.raises(GateNotSatisfied) as info:
        accept(env, task)
    assert reason_of(info) == "no_approval"
    assert info.value.details["revision"] == "rev1"


@pytest.mark.parametrize("finding", [BLOCKING, MAJOR])
def test_blocking_or_major_findings_fail_the_gate(rev_env: RevEnv, finding: dict[str, Any]) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve", findings=[finding, MINOR])
    with pytest.raises(GateNotSatisfied) as info:
        accept(env, task)
    assert reason_of(info) == "blocking_findings"
    # another clean approval at the same revision satisfies the gate
    env.review(env.reviewer, task, "approve", findings=[MINOR])
    assert accept(env, task).status == "ACCEPTED"


def test_minor_and_nit_findings_do_not_block(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve", findings=[MINOR, NIT])
    assert accept(env, task).status == "ACCEPTED"


def test_a4_4_approval_at_rev1_does_not_allow_accepting_rev2(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting(participants=[env.reviewer, env.codex_reviewer])
    env.review(env.reviewer, task, "approve")  # rev1 approved ...
    env.review(env.codex_reviewer, task, "changes_requested", findings=[MAJOR])  # ... then reworked
    task = env.candidate(env.current(task), "rev2")
    with pytest.raises(GateNotSatisfied) as info:
        accept(env, task, revision="rev2")
    assert reason_of(info) == "no_approval" and info.value.details["revision"] == "rev2"
    with pytest.raises(StaleRevision):
        accept(env, task, revision="rev1")  # the rev1 approval cannot be used for rev1 either
    assert env.current(task).status == "AWAITING_REVIEW"
    env.review(env.reviewer, task, "approve")
    assert accept(env, task, revision="rev2").status == "ACCEPTED"


@pytest.mark.parametrize("who", ["engineer", "reviewer", "outsider", "policy"])
def test_only_owner_and_controller_may_accept(rev_env: RevEnv, who: str) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    events_before = len(env.events())
    with pytest.raises(Forbidden):
        accept(env, task, actor=getattr(env, who))
    assert env.current(task) == task and len(env.events()) == events_before


def test_owner_may_accept_a_satisfied_gate(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    assert accept(env, task, actor=env.owner).status == "ACCEPTED"


def test_accept_requires_awaiting_review(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "changes_requested", findings=[MAJOR])
    with pytest.raises(IllegalState) as info:
        accept(env, task, revision="rev1")
    assert info.value.status == "RUNNING"
    with pytest.raises(NotFound):
        env.reviews.accept_task(env.controller, "missing", "rev1", 1, idempotency_key="k")


def test_accept_checks_expected_version(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    events_before = len(env.events())
    with pytest.raises(VersionConflict):
        accept(env, task, expected_version=task.version + 1)
    assert env.current(task) == task and len(env.events()) == events_before


def test_a4_5_accept_emits_status_events_and_task_accepted_in_one_transaction(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    with env.store.read() as rx:
        last = rx.fetchone("SELECT MAX(seq) AS s FROM events")
    assert last is not None
    accepted = accept(env, task, merged_revision="merge-sha")
    rows = env.rows("SELECT type, actor_node, details FROM events WHERE seq > ? ORDER BY seq", (last["s"],))
    assert [r["type"] for r in rows] == [
        "task.status_changed",
        "task.status_changed",
        "task.status_changed",
        "task.accepted",
    ]
    assert {r["actor_node"] for r in rows} == {env.controller}
    import json

    steps = [json.loads(r["details"]) for r in rows[:3]]
    assert [(s["from"], s["to"]) for s in steps] == [
        ("AWAITING_REVIEW", "INTEGRATING"),
        ("INTEGRATING", "VERIFYING"),
        ("VERIFYING", "ACCEPTED"),
    ]
    final = json.loads(rows[3]["details"])
    assert final["revision"] == "rev1" and final["merged_revision"] == "merge-sha"
    assert final["override_reason"] is None and final["gate_bypassed"] is False
    assert accepted.status == "ACCEPTED" and accepted == env.current(task)
    assert accepted.version == task.version + 3


def test_a4_5_accept_is_atomic(rev_env: RevEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    task = env.current(task)
    original = EventLog.emit

    def failing(
        self: EventLog, tx: Tx, entity: str, entity_id: str, type: str, actor: str, details: dict[str, Any]
    ) -> str:
        if type == ev.TASK_ACCEPTED:  # after all three status steps have been written
            raise RuntimeError("boom before commit")
        return original(self, tx, entity, entity_id, type, actor, details)

    monkeypatch.setattr(EventLog, "emit", failing)
    events_before = len(env.events())
    with pytest.raises(RuntimeError):
        accept(env, task, key="atomic")
    monkeypatch.setattr(EventLog, "emit", original)
    assert env.current(task) == task
    assert len(env.events()) == events_before
    assert env.count("idempotency_records", "key = 'atomic'") == 0
    assert accept(env, task, key="atomic").status == "ACCEPTED"  # nothing stuck: a retry works


def test_a4_5_override_is_recorded_and_only_the_owner_may_use_it(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()  # no review at all
    with pytest.raises(Forbidden) as info:
        accept(env, task, actor=env.controller, override_reason="ship it")
    assert "override" in info.value.reason
    assert env.current(task) == task
    with pytest.raises(DomainValidationError):
        accept(env, task, actor=env.owner, override_reason="  ")
    done = accept(env, task, actor=env.owner, override_reason="owner decision: hotfix")
    assert done.status == "ACCEPTED"
    (accepted_event,) = [e for e in env.events("task.accepted") if e[1] == env.owner]
    _, _, details = accepted_event
    assert details["override_reason"] == "owner decision: hotfix" and details["gate_bypassed"] is True
    assert details["revision"] == "rev1" and details["merged_revision"] is None


def test_override_cannot_skip_the_state_and_revision_checks(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    with pytest.raises(StaleRevision):
        accept(env, task, actor=env.owner, revision="old", override_reason="because")
    env.review(env.reviewer, task, "changes_requested", findings=[MAJOR])
    with pytest.raises(IllegalState):
        accept(env, task, actor=env.owner, revision="rev1", override_reason="because")


def test_accept_is_idempotent(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    version = env.current(task).version
    first = env.reviews.accept_task(env.controller, task.id, "rev1", version, idempotency_key="acc")
    again = env.reviews.accept_task(env.controller, task.id, "rev1", version, idempotency_key="acc")
    assert again == first and first.status == "ACCEPTED"
    assert len(env.events("task.accepted")) == 1
    with pytest.raises(IdempotencyConflict):
        env.reviews.accept_task(
            env.controller, task.id, "rev1", version, merged_revision="x", idempotency_key="acc"
        )
    with pytest.raises(DomainValidationError):
        env.reviews.accept_task(env.controller, task.id, "rev1", version, idempotency_key="")


def test_accepted_task_unblocks_nothing_else(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task, "approve")
    accept(env, task)
    with pytest.raises(IllegalState):
        accept(env, task, revision="rev1", expected_version=env.current(task).version)


@pytest.mark.parametrize("generic", [False, True])
@pytest.mark.parametrize("provider", ["wrong", None])
def test_assignment_rejects_inconsistent_provider(
    rev_env: RevEnv, generic: bool, provider: str | None
) -> None:
    env = rev_env
    task = env.tasks.create_task(
        env.controller,
        env.row("SELECT id FROM projects")["id"],
        TaskFields(kind="impl", title="t", objective="o", acceptance=["ok"], risk_tier="tier1"),
        idempotency_key=uuid4().hex,
    )
    task = env.tasks.transition(env.controller, task.id, "READY", task.version, idempotency_key=uuid4().hex)
    before = len(env.events())
    with pytest.raises(DomainValidationError):
        if generic:
            env.tasks.transition(
                env.controller,
                task.id,
                "ASSIGNED",
                task.version,
                owner_node=env.engineer,
                owner_provider=provider,
                idempotency_key=uuid4().hex,
            )
        else:
            env.tasks.assign(
                env.controller,
                task.id,
                env.engineer,
                provider,
                task.version,
                idempotency_key=uuid4().hex,
            )
    assert env.current(task) == task and len(env.events()) == before


@pytest.mark.parametrize("tier", ["tier1", "tier2"])
def test_empty_config_cannot_disable_cross_provider_floor(rev_env: RevEnv, tier: str) -> None:
    env = rev_env
    service = ReviewService(env.store, env.clock, env.ids, env.tasks, ())
    task = env.awaiting(risk_tier=tier, participants=[env.reviewer, env.codex_reviewer])
    env.review(env.codex_reviewer, task)
    before = len(env.events())
    with pytest.raises(GateNotSatisfied):
        service.accept_task(env.controller, task.id, "rev1", task.version, idempotency_key="bad")
    assert env.current(task) == task and len(env.events()) == before
    env.review(env.reviewer, task)
    assert (
        service.accept_task(env.controller, task.id, "rev1", task.version, idempotency_key="good").status
        == "ACCEPTED"
    )


@pytest.mark.parametrize("provider", [None, "other", "node_missing"])
def test_accept_rejects_inconsistent_persisted_provider_with_override_available(
    rev_env: RevEnv, provider: str | None
) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task)
    with env.store.write() as tx:
        if provider == "node_missing":
            tx.execute("UPDATE nodes SET provider = NULL WHERE id = ?", (env.engineer,))
        else:
            tx.execute("UPDATE tasks SET owner_provider = ? WHERE id = ?", (provider, task.id))
    before = len(env.events())
    with pytest.raises(GateNotSatisfied):
        accept(env, task)
    assert env.current(task).status == "AWAITING_REVIEW" and len(env.events()) == before
    accepted = accept(env, task, actor=env.owner, override_reason="repair needed")
    assert accepted.status == "ACCEPTED"
    assert env.events("task.accepted")[-1][2]["override_reason"] == "repair needed"
