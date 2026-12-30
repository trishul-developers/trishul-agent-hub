"""H1.05 task service and acceptance checks A1.2 - A1.7."""

import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest

from tests.domain.conftest import Env
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.task_states import TaskStatus
from trishul_agent_hub.domain.tasks import Task, TaskFields, TaskFilter
from trishul_agent_hub.errors import (
    AttemptLimitReached,
    DependencyCycle,
    DependencyNotAccepted,
    DomainValidationError,
    GuardFailed,
    IdempotencyConflict,
    IllegalTransition,
    NotFound,
    VersionConflict,
)


def _fields(**kw: Any) -> TaskFields:
    base: dict[str, Any] = {
        "kind": "impl",
        "title": "T",
        "objective": "obj",
        "acceptance": {"checks": ["a"]},
        "risk_tier": "low",
    }
    base.update(kw)
    return TaskFields(**base)


# ---------------------------------------------------------------- create / read


def test_create_task_draft_v1_with_event(env: Env) -> None:
    task = env.svc.create_task(
        env.owner,
        env.project,
        _fields(priority=7, branch="b", portable=True),
        idempotency_key=uuid4().hex,
    )
    assert task.status == TaskStatus.DRAFT
    assert task.version == 1
    assert (task.priority, task.branch, task.portable, task.attempt_limit) == (7, "b", True, 2)
    assert task.acceptance == {"checks": ["a"]}
    assert task.participants == ()
    assert task.owner_node is None and task.blocked_from is None
    assert task.created_at == task.updated_at
    assert env.events("task", task.id) == [
        ("task.created", {"project_id": env.project, "kind": "impl", "title": "T"})
    ]
    assert env.svc.get_task(task.id) == task


def test_create_task_validation_and_unknown_project(env: Env) -> None:
    with pytest.raises(NotFound):
        env.svc.create_task(env.owner, "nope", _fields(), idempotency_key=uuid4().hex)
    for bad in (
        _fields(title=""),
        _fields(objective="  "),
        _fields(kind=""),
        _fields(risk_tier=""),
        _fields(attempt_limit=0),
        _fields(acceptance={"x": object()}),
    ):
        with pytest.raises(DomainValidationError):
            env.svc.create_task(env.owner, env.project, bad, idempotency_key=uuid4().hex)
    with pytest.raises(NotFound):
        env.svc.create_task(
            env.owner,
            env.project,
            _fields(parent_id="missing"),
            idempotency_key=uuid4().hex,
        )
    assert env.count("tasks") == 0 and env.count("events") == 0


def test_create_task_parent(env: Env) -> None:
    parent = env.new_task("parent")
    child = env.svc.create_task(
        env.owner, env.project, _fields(parent_id=parent.id), idempotency_key=uuid4().hex
    )
    assert child.parent_id == parent.id


def test_get_task_not_found(env: Env) -> None:
    with pytest.raises(NotFound):
        env.svc.get_task("missing")


# ---------------------------------------------------------------- A1.3 idempotency


def test_create_same_key_same_request_one_row_one_event(env: Env) -> None:
    a = env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="k")
    b = env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="k")
    assert a == b
    assert env.count("tasks") == 1
    assert [t for t, _ in env.events()] == ["task.created"]


def test_create_same_key_different_request_conflicts(env: Env) -> None:
    env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="k")
    with pytest.raises(IdempotencyConflict):
        env.svc.create_task(env.owner, env.project, _fields(title="other"), idempotency_key="k")
    assert env.count("tasks") == 1


def test_replay_returns_stored_result_even_after_task_changed(env: Env) -> None:
    t = env.new_task()
    first = env.svc.transition(env.owner, t.id, "READY", t.version, idempotency_key="k")
    again = env.svc.transition(env.owner, t.id, "READY", t.version, idempotency_key="k")
    assert first == again and first.version == 2
    assert env.raw_task(t.id)["version"] == 2
    assert [e for e, _ in env.events("task", t.id)] == ["task.created", "task.status_changed"]


def test_idempotency_on_each_mutation(env: Env) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    d1 = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key="dep")
    d2 = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key="dep")
    assert d1 == d2 and d1.version == 2
    worker = env.node("w")
    ready = env.to_ready(a)
    s1 = env.svc.assign(env.owner, a.id, worker, "p", ready.version, idempotency_key="as")
    s2 = env.svc.assign(env.owner, a.id, worker, "p", ready.version, idempotency_key="as")
    assert s1 == s2
    r1 = env.svc.start_attempt(env.owner_of(a.id), a.id, "sess", s1.version, idempotency_key="st")
    r2 = env.svc.start_attempt(env.owner_of(a.id), a.id, "sess", s1.version, idempotency_key="st")
    assert r1 == r2 and env.count("task_attempts") == 1
    c1 = env.svc.submit_candidate(
        env.owner_of(a.id), a.id, r1.attempt.id, "rev", r1.task.version, idempotency_key="sc"
    )
    c2 = env.svc.submit_candidate(
        env.owner_of(a.id), a.id, r1.attempt.id, "rev", r1.task.version, idempotency_key="sc"
    )
    assert c1 == c2 and c1.task.status == TaskStatus.AWAITING_REVIEW
    with pytest.raises(IdempotencyConflict):
        env.svc.submit_candidate(
            env.owner_of(a.id), a.id, r1.attempt.id, "other", r1.task.version, idempotency_key="sc"
        )

    t = env.new_task("c")
    t = env.to_running(t)
    att = env.svc.get_attempts(t.id)[-1]
    f1 = env.svc.fail_attempt(env.owner_of(t.id), t.id, att.id, "oops", t.version, idempotency_key="fa")
    f2 = env.svc.fail_attempt(env.owner_of(t.id), t.id, att.id, "oops", t.version, idempotency_key="fa")
    assert f1 == f2 and f1.task.version == t.version + 1


# ---------------------------------------------------------------- A1.2 versions


def _stale_cases(env: Env) -> dict[str, Callable[[], object]]:
    """One callable per mutating operation, each using a stale version of a suitable task."""
    svc, o = env.svc, env.owner

    draft = env.new_task("draft")
    prereq = env.new_task("prereq")
    ready = env.to_ready(env.new_task("ready"))
    assigned = svc.assign(
        o,
        env.to_ready(env.new_task("assigned")).id,
        env.node("w1"),
        "p",
        2,
        idempotency_key=uuid4().hex,
    )
    running = env.to_running(env.new_task("running"))
    run_attempt = svc.get_attempts(running.id)[-1]
    failing = env.to_running(env.new_task("failing"))
    fail_attempt = svc.get_attempts(failing.id)[-1]
    stale = 99
    return {
        "transition": lambda: svc.transition(o, draft.id, "READY", stale, idempotency_key=uuid4().hex),
        "add_dependency": lambda: svc.add_dependency(
            o, draft.id, prereq.id, stale, idempotency_key=uuid4().hex
        ),
        "assign": lambda: svc.assign(o, ready.id, env.node("w2"), "p", stale, idempotency_key=uuid4().hex),
        "start_attempt": lambda: svc.start_attempt(
            env.owner_of(assigned.id), assigned.id, "s", stale, idempotency_key=uuid4().hex
        ),
        "submit_candidate": lambda: svc.submit_candidate(
            env.owner_of(running.id),
            running.id,
            run_attempt.id,
            "r",
            stale,
            idempotency_key=uuid4().hex,
        ),
        "fail_attempt": lambda: svc.fail_attempt(
            env.owner_of(failing.id),
            failing.id,
            fail_attempt.id,
            "x",
            stale,
            idempotency_key=uuid4().hex,
        ),
    }


@pytest.mark.parametrize(
    "op", ["transition", "add_dependency", "assign", "start_attempt", "submit_candidate", "fail_attempt"]
)
def test_stale_version_conflicts_without_event_or_change(env: Env, op: str) -> None:
    call = _stale_cases(env)[op]
    with env.store.read() as rx:
        before_tasks = [dict(r) for r in rx.fetchall("SELECT * FROM tasks ORDER BY id")]
        before_attempts = [dict(r) for r in rx.fetchall("SELECT * FROM task_attempts ORDER BY id")]
        before_deps = rx.fetchall("SELECT * FROM task_dependencies")
    events_before = env.count("events")
    with pytest.raises(VersionConflict) as exc:
        call()
    assert exc.value.expected == 99
    with env.store.read() as rx:
        assert [dict(r) for r in rx.fetchall("SELECT * FROM tasks ORDER BY id")] == before_tasks
        assert [dict(r) for r in rx.fetchall("SELECT * FROM task_attempts ORDER BY id")] == before_attempts
        assert len(rx.fetchall("SELECT * FROM task_dependencies")) == len(before_deps)
    assert env.count("events") == events_before


def test_version_conflict_not_recorded_as_idempotent_result(env: Env) -> None:
    t = env.new_task()
    before = env.count("idempotency_records")
    with pytest.raises(VersionConflict):
        env.svc.transition(env.owner, t.id, "READY", 5, idempotency_key="k")
    assert env.count("idempotency_records") == before
    assert env.svc.transition(env.owner, t.id, "READY", 1, idempotency_key="k").version == 2


def test_missing_task_is_not_found_for_every_operation(env: Env) -> None:
    other = env.new_task()
    w = env.node("w")
    for call in (
        lambda: env.svc.transition(env.owner, "x", "READY", 1, idempotency_key=uuid4().hex),
        lambda: env.svc.add_dependency(env.owner, "x", other.id, 1, idempotency_key=uuid4().hex),
        lambda: env.svc.add_dependency(env.owner, other.id, "x", 1, idempotency_key=uuid4().hex),
        lambda: env.svc.assign(env.owner, "x", w, "p", 1, idempotency_key=uuid4().hex),
        lambda: env.svc.start_attempt(env.owner, "x", "s", 1, idempotency_key=uuid4().hex),
        lambda: env.svc.submit_candidate(env.owner, "x", "a", "r", 1, idempotency_key=uuid4().hex),
        lambda: env.svc.fail_attempt(env.owner, "x", "a", "r", 1, idempotency_key=uuid4().hex),
    ):
        with pytest.raises(NotFound):
            call()


# ---------------------------------------------------------------- A1.4 dependencies


def test_add_dependency_records_row_event_and_bumps_version(env: Env) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    b2 = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    assert b2.version == b.version + 1
    assert env.svc.get_prerequisites(b.id) == (a.id,)
    assert env.events("task", b.id)[-1] == ("task.dependency_added", {"prerequisite_id": a.id})
    assert env.raw_task(a.id)["version"] == a.version


def test_dependency_cycle_of_length_two(env: Env) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    a2 = env.svc.add_dependency(
        env.owner, a.id, b.id, a.version, idempotency_key=uuid4().hex
    )  # a depends on b
    with pytest.raises(DependencyCycle) as exc:
        env.svc.add_dependency(
            env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex
        )  # b depends on a
    assert exc.value.path == (b.id, a.id, b.id)
    assert env.svc.get_prerequisites(b.id) == ()
    assert env.raw_task(a.id)["version"] == a2.version


def test_dependency_cycle_of_length_three(env: Env) -> None:
    a, b, c = env.new_task("a"), env.new_task("b"), env.new_task("c")
    env.svc.add_dependency(env.owner, a.id, b.id, a.version, idempotency_key=uuid4().hex)  # a -> b
    env.svc.add_dependency(env.owner, b.id, c.id, b.version, idempotency_key=uuid4().hex)  # b -> c
    with pytest.raises(DependencyCycle) as exc:
        env.svc.add_dependency(
            env.owner, c.id, a.id, c.version, idempotency_key=uuid4().hex
        )  # c -> a closes the loop
    assert exc.value.path == (c.id, a.id, b.id, c.id)


def test_self_dependency_rejected_as_cycle(env: Env) -> None:
    a = env.new_task()
    with pytest.raises(DependencyCycle) as exc:
        env.svc.add_dependency(env.owner, a.id, a.id, a.version, idempotency_key=uuid4().hex)
    assert exc.value.path == (a.id, a.id)


def test_duplicate_dependency_rejected(env: Env) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    b2 = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    with pytest.raises(DomainValidationError):
        env.svc.add_dependency(env.owner, b.id, a.id, b2.version, idempotency_key=uuid4().hex)


def test_diamond_is_not_a_cycle(env: Env) -> None:
    a, b, c, d = (env.new_task(n) for n in "abcd")
    d1 = env.svc.add_dependency(env.owner, d.id, b.id, d.version, idempotency_key=uuid4().hex)
    env.svc.add_dependency(env.owner, d.id, c.id, d1.version, idempotency_key=uuid4().hex)
    b1 = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    env.svc.add_dependency(env.owner, c.id, a.id, c.version, idempotency_key=uuid4().hex)
    assert b1.version == 2
    assert set(env.svc.get_prerequisites(d.id)) == {b.id, c.id}


def test_add_dependency_rejected_past_ready(env: Env) -> None:
    a = env.new_task("a")
    ready = env.to_ready(env.new_task("r"))
    env.svc.add_dependency(
        env.owner, ready.id, a.id, ready.version, idempotency_key=uuid4().hex
    )  # READY still allowed
    running = env.to_running(env.new_task("run"))
    with pytest.raises(GuardFailed) as exc:
        env.svc.add_dependency(env.owner, running.id, a.id, running.version, idempotency_key=uuid4().hex)
    assert exc.value.guard == "task_past_ready"
    done = env.to_accepted(env.new_task("done"))
    with pytest.raises(GuardFailed):
        env.svc.add_dependency(env.owner, done.id, a.id, done.version, idempotency_key=uuid4().hex)


def test_ready_blocked_until_all_prerequisites_accepted(env: Env) -> None:
    a, b, c = env.new_task("a"), env.new_task("b"), env.new_task("c")
    c = env.svc.add_dependency(env.owner, c.id, a.id, c.version, idempotency_key=uuid4().hex)
    c = env.svc.add_dependency(env.owner, c.id, b.id, c.version, idempotency_key=uuid4().hex)
    with pytest.raises(DependencyNotAccepted) as exc:
        env.svc.transition(env.owner, c.id, "READY", c.version, idempotency_key=uuid4().hex)
    assert set(exc.value.unaccepted) == {a.id, b.id}
    env.to_accepted(a)
    with pytest.raises(DependencyNotAccepted) as exc2:
        env.svc.transition(env.owner, c.id, "READY", c.version, idempotency_key=uuid4().hex)
    assert exc2.value.unaccepted == (b.id,)
    env.to_accepted(b)
    assert (
        env.svc.transition(env.owner, c.id, "READY", c.version, idempotency_key=uuid4().hex).status
        == TaskStatus.READY
    )


def test_failed_prerequisite_never_unblocks(env: Env) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    b = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    env.svc.transition(env.owner, a.id, "FAILED", a.version, reason="no", idempotency_key=uuid4().hex)
    with pytest.raises(DependencyNotAccepted):
        env.svc.transition(env.owner, b.id, "READY", b.version, idempotency_key=uuid4().hex)


# ---------------------------------------------------------------- transitions


def test_demo_walk_to_accepted_with_ordered_events(env: Env) -> None:
    a = env.new_task("a")
    b = env.new_task("b")
    b = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    with pytest.raises(DependencyNotAccepted):
        env.svc.transition(env.owner, b.id, "READY", b.version, idempotency_key=uuid4().hex)
    a = env.to_accepted(a)
    assert a.status == TaskStatus.ACCEPTED
    assert (
        env.svc.transition(env.owner, b.id, "READY", b.version, idempotency_key=uuid4().hex).status
        == TaskStatus.READY
    )
    kinds = [t for t, _ in env.events("task", a.id)]
    changes = [d["to"] for t, d in env.events("task", a.id) if t == "task.status_changed"]
    assert changes == [
        "READY",
        "ASSIGNED",
        "RUNNING",
        "AWAITING_REVIEW",
        "INTEGRATING",
        "VERIFYING",
        "ACCEPTED",
    ]
    assert kinds[0] == "task.created"


def test_transition_illegal_and_guard_errors_leave_no_trace(env: Env) -> None:
    t = env.new_task()
    before = env.count("events")
    with pytest.raises(IllegalTransition):
        env.svc.transition(env.owner, t.id, "RUNNING", t.version, idempotency_key=uuid4().hex)
    with pytest.raises(DomainValidationError):
        env.svc.transition(env.owner, t.id, "NOPE", t.version, idempotency_key=uuid4().hex)
    assert env.count("events") == before
    assert env.raw_task(t.id)["version"] == t.version


def test_transition_event_carries_from_to_reason(env: Env) -> None:
    t = env.new_task()
    env.svc.transition(
        env.owner,
        t.id,
        "CANCELLED",
        t.version,
        reason="dropped",
        idempotency_key=uuid4().hex,
    )
    assert env.events("task", t.id)[-1] == (
        "task.status_changed",
        {"from": "DRAFT", "to": "CANCELLED", "reason": "dropped"},
    )
    cancelled = env.svc.get_task(t.id)
    assert cancelled.status == TaskStatus.CANCELLED and cancelled.status_reason == "dropped"
    with pytest.raises(IllegalTransition):
        env.svc.transition(env.owner, t.id, "READY", cancelled.version, idempotency_key=uuid4().hex)


def test_block_and_unblock_restore_previous_status(env: Env) -> None:
    t = env.to_running(env.new_task())
    with pytest.raises(GuardFailed):
        env.svc.transition(env.owner, t.id, "BLOCKED", t.version, idempotency_key=uuid4().hex)
    blocked = env.svc.transition(
        env.owner,
        t.id,
        "BLOCKED",
        t.version,
        reason="waiting on infra",
        idempotency_key=uuid4().hex,
    )
    assert blocked.status == TaskStatus.BLOCKED and blocked.blocked_from == TaskStatus.RUNNING
    assert blocked.status_reason == "waiting on infra"
    with pytest.raises(IllegalTransition):
        env.svc.transition(env.owner, t.id, "READY", blocked.version, idempotency_key=uuid4().hex)
    with pytest.raises(IllegalTransition):
        env.svc.transition(
            env.owner,
            t.id,
            "BLOCKED",
            blocked.version,
            reason="again",
            idempotency_key=uuid4().hex,
        )
    back = env.svc.transition(env.owner, t.id, "RUNNING", blocked.version, idempotency_key=uuid4().hex)
    assert back.status == TaskStatus.RUNNING and back.blocked_from is None
    assert back.owner_node == t.owner_node


def test_unblock_to_assigned_preserves_owner_and_emits_no_assigned_event(env: Env) -> None:
    t = env.to_ready(env.new_task())
    w = env.node("worker", provider="codex")
    assigned = env.svc.assign(env.owner, t.id, w, "codex", t.version, idempotency_key=uuid4().hex)
    blocked = env.svc.transition(
        env.owner,
        t.id,
        "BLOCKED",
        assigned.version,
        reason="wait",
        idempotency_key=uuid4().hex,
    )
    assert blocked.blocked_from == TaskStatus.ASSIGNED
    assigned_events = [e for e, _ in env.events("task", t.id) if e == "task.assigned"]
    with pytest.raises(GuardFailed) as exc:
        env.svc.transition(
            env.owner,
            t.id,
            "ASSIGNED",
            blocked.version,
            owner_node=env.owner,
            idempotency_key=uuid4().hex,
        )
    assert exc.value.guard == "owner_not_applicable"
    back = env.svc.transition(env.owner, t.id, "ASSIGNED", blocked.version, idempotency_key=uuid4().hex)
    assert back.status == TaskStatus.ASSIGNED and back.blocked_from is None
    assert (back.owner_node, back.owner_provider) == (w, "codex")
    after = [e for e, _ in env.events("task", t.id) if e == "task.assigned"]
    assert after == assigned_events and len(after) == 1


def test_blocked_task_can_fail_and_clears_blocked_from(env: Env) -> None:
    t = env.new_task()
    blocked = env.svc.transition(
        env.owner, t.id, "BLOCKED", t.version, reason="r", idempotency_key=uuid4().hex
    )
    assert blocked.blocked_from == TaskStatus.DRAFT
    failed = env.svc.transition(
        env.owner,
        t.id,
        "FAILED",
        blocked.version,
        reason="dead",
        idempotency_key=uuid4().hex,
    )
    assert failed.status == TaskStatus.FAILED and failed.blocked_from is None


def test_assign_sets_owner_and_emits_events(env: Env) -> None:
    t = env.to_ready(env.new_task())
    w = env.node("worker", provider="codex")
    assigned = env.svc.assign(env.owner, t.id, w, "codex", t.version, idempotency_key=uuid4().hex)
    assert (assigned.status, assigned.owner_node, assigned.owner_provider) == (
        TaskStatus.ASSIGNED,
        w,
        "codex",
    )
    types = [e for e, _ in env.events("task", t.id)]
    assert types[-2:] == ["task.status_changed", "task.assigned"]
    assigned_event = next(d for e, d in env.events("task", t.id) if e == "task.assigned")
    assert assigned_event == {"owner_node": w, "owner_provider": "codex"}


def test_assign_requires_ready_and_known_node(env: Env) -> None:
    t = env.new_task()
    w = env.node("worker")
    with pytest.raises(IllegalTransition):
        env.svc.assign(env.owner, t.id, w, "p", t.version, idempotency_key=uuid4().hex)
    ready = env.to_ready(t)
    with pytest.raises(NotFound):
        env.svc.assign(env.owner, t.id, "ghost", "p", ready.version, idempotency_key=uuid4().hex)


def test_generic_transition_to_assigned_needs_owner_field(env: Env) -> None:
    t = env.to_ready(env.new_task())
    with pytest.raises(GuardFailed) as exc:
        env.svc.transition(env.owner, t.id, "ASSIGNED", t.version, idempotency_key=uuid4().hex)
    assert exc.value.guard == "owner_required"
    w = env.node("w")
    assert (
        env.svc.transition(
            env.owner,
            t.id,
            "ASSIGNED",
            t.version,
            owner_node=w,
            owner_provider="p",
            idempotency_key=uuid4().hex,
        ).owner_node
        == w
    )


def test_owner_fields_rejected_for_other_targets(env: Env) -> None:
    t = env.new_task()
    with pytest.raises(DomainValidationError):
        env.svc.transition(
            env.owner,
            t.id,
            "READY",
            t.version,
            owner_node=env.owner,
            idempotency_key=uuid4().hex,
        )


def test_unassign_clears_owner(env: Env) -> None:
    t = env.to_ready(env.new_task())
    assigned = env.svc.assign(env.owner, t.id, env.node("w"), "p", t.version, idempotency_key=uuid4().hex)
    back = env.svc.transition(env.owner, t.id, "READY", assigned.version, idempotency_key=uuid4().hex)
    assert back.status == TaskStatus.READY and back.owner_node is None and back.owner_provider is None


def test_generic_transition_cannot_enter_awaiting_review_without_candidate(env: Env) -> None:
    t = env.to_running(env.new_task())
    with pytest.raises(GuardFailed) as exc:
        env.svc.transition(env.owner, t.id, "AWAITING_REVIEW", t.version, idempotency_key=uuid4().hex)
    assert exc.value.guard == "candidate_required"


def test_review_loops_require_fixed_reasons(env: Env) -> None:
    t = env.to_awaiting_review(env.new_task())
    with pytest.raises(GuardFailed):
        env.svc.transition(
            env.owner,
            t.id,
            "RUNNING",
            t.version,
            reason="meh",
            idempotency_key=uuid4().hex,
        )
    running = env.svc.transition(
        env.owner,
        t.id,
        "RUNNING",
        t.version,
        reason="changes_requested",
        idempotency_key=uuid4().hex,
    )
    assert running.status_reason == "changes_requested"


# ---------------------------------------------------------------- attempts


def test_start_attempt_from_assigned_moves_to_running(env: Env) -> None:
    t = env.to_ready(env.new_task())
    t = env.svc.assign(env.owner, t.id, env.node("w"), "p", t.version, idempotency_key=uuid4().hex)
    res = env.svc.start_attempt(env.owner_of(t.id), t.id, "sess-1", t.version, idempotency_key=uuid4().hex)
    assert res.task.status == TaskStatus.RUNNING and res.task.version == t.version + 1
    assert (res.attempt.n, res.attempt.session_id, res.attempt.outcome) == (1, "sess-1", None)
    assert res.attempt.task_id == t.id and res.attempt.ended_at is None
    types = [e for e, _ in env.events("task", t.id)]
    assert "attempt.started" in types
    assert types.count("task.status_changed") == 3  # READY, ASSIGNED, RUNNING
    started = next(d for e, d in env.events("task", t.id) if e == "attempt.started")
    assert started == {"attempt_id": res.attempt.id, "n": 1, "session_id": "sess-1"}


def test_start_attempt_rejected_in_wrong_status_or_with_open_attempt(env: Env) -> None:
    # R-P6a-8 / PLAN_V2 section 5.2: a runtime may start attempts only for the agents it runs, so a
    # task with no owner can no longer be used to reach the status guard. An owned task in a status
    # that takes no attempt (AWAITING_REVIEW) tests the same guard.
    t = env.to_awaiting_review(env.new_task())
    with pytest.raises(GuardFailed) as exc:
        env.svc.start_attempt(env.owner_of(t.id), t.id, "s", t.version, idempotency_key=uuid4().hex)
    assert exc.value.guard == "attempt_status"
    running = env.to_running(env.new_task("r"))
    with pytest.raises(GuardFailed) as exc2:
        env.svc.start_attempt(
            env.owner_of(running.id),
            running.id,
            "s",
            running.version,
            idempotency_key=uuid4().hex,
        )
    assert exc2.value.guard == "attempt_open"


def test_attempt_numbers_increment_after_changes_requested(env: Env) -> None:
    t = env.to_awaiting_review(env.new_task())
    t = env.svc.transition(
        env.owner,
        t.id,
        "RUNNING",
        t.version,
        reason="changes_requested",
        idempotency_key=uuid4().hex,
    )
    res = env.svc.start_attempt(env.owner_of(t.id), t.id, "s2", t.version, idempotency_key=uuid4().hex)
    assert res.attempt.n == 2 and res.task.status == TaskStatus.RUNNING
    attempts = env.svc.get_attempts(t.id)
    assert [(a.n, a.outcome) for a in attempts] == [(1, "candidate"), (2, None)]


def test_start_attempt_after_verification_failed(env: Env) -> None:
    t = env.to_awaiting_review(env.new_task())
    with env.store.write() as tx:
        for to in (TaskStatus.INTEGRATING, TaskStatus.VERIFYING):
            t = env.svc.change_status_in_tx(tx, env.owner, t.id, to, reason=None)
    t = env.svc.transition(
        env.owner,
        t.id,
        "RUNNING",
        t.version,
        reason="verification_failed",
        idempotency_key=uuid4().hex,
    )
    assert (
        env.svc.start_attempt(env.owner_of(t.id), t.id, "s", t.version, idempotency_key=uuid4().hex).attempt.n
        == 2
    )


def test_attempt_limit_enforced_on_start(env: Env) -> None:
    t = env.new_task(attempt_limit=2)
    t = env.to_running(t)
    for _ in range(2):
        attempt = env.svc.get_attempts(t.id)[-1]
        t = env.svc.fail_attempt(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "broke",
            t.version,
            idempotency_key=uuid4().hex,
        ).task
        if len([a for a in env.svc.get_attempts(t.id) if a.outcome == "failed"]) < 2:
            t = env.svc.start_attempt(
                env.owner_of(t.id), t.id, "s", t.version, idempotency_key=uuid4().hex
            ).task
    with pytest.raises(AttemptLimitReached) as exc:
        env.svc.start_attempt(env.owner_of(t.id), t.id, "s", t.version, idempotency_key=uuid4().hex)
    assert (exc.value.failed, exc.value.limit) == (2, 2)
    assert env.count("task_attempts") == 2


def test_attempt_limit_counts_only_failed_outcomes(env: Env) -> None:
    t = env.new_task(attempt_limit=1)
    t = env.to_awaiting_review(t)  # one candidate attempt, zero failed
    t = env.svc.transition(
        env.owner,
        t.id,
        "RUNNING",
        t.version,
        reason="changes_requested",
        idempotency_key=uuid4().hex,
    )
    assert (
        env.svc.start_attempt(env.owner_of(t.id), t.id, "s", t.version, idempotency_key=uuid4().hex).attempt.n
        == 2
    )


def test_submit_candidate_at_limit_still_allowed(env: Env) -> None:
    t = env.new_task(attempt_limit=1)
    t = env.to_running(t)
    attempt = env.svc.get_attempts(t.id)[-1]
    res = env.svc.submit_candidate(
        env.owner_of(t.id), t.id, attempt.id, "r", t.version, idempotency_key=uuid4().hex
    )
    assert res.task.status == TaskStatus.AWAITING_REVIEW


def test_submit_candidate_closes_attempt_and_emits(env: Env) -> None:
    t = env.to_running(env.new_task())
    attempt = env.svc.get_attempts(t.id)[-1]
    res = env.svc.submit_candidate(
        env.owner_of(t.id),
        t.id,
        attempt.id,
        "abc123",
        t.version,
        idempotency_key=uuid4().hex,
    )
    assert res.attempt.outcome == "candidate" and res.attempt.candidate_revision == "abc123"
    assert res.attempt.ended_at is not None
    assert res.task.status == TaskStatus.AWAITING_REVIEW and res.task.version == t.version + 1
    evs = env.events("task", t.id)
    assert ("attempt.candidate", {"attempt_id": attempt.id, "revision": "abc123"}) in evs
    assert evs[-1][0] == "task.status_changed" and evs[-2][0] == "attempt.candidate"


def test_submit_candidate_validations(env: Env) -> None:
    t = env.to_running(env.new_task())
    attempt = env.svc.get_attempts(t.id)[-1]
    with pytest.raises(DomainValidationError):
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            " ",
            t.version,
            idempotency_key=uuid4().hex,
        )
    other = env.to_running(env.new_task("o"))
    with pytest.raises(NotFound):
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            "missing",
            "r",
            t.version,
            idempotency_key=uuid4().hex,
        )
    other_attempt = env.svc.get_attempts(other.id)[-1]
    with pytest.raises(NotFound):
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            other_attempt.id,
            "r",
            t.version,
            idempotency_key=uuid4().hex,
        )
    done = env.svc.submit_candidate(
        env.owner_of(t.id), t.id, attempt.id, "r", t.version, idempotency_key=uuid4().hex
    ).task
    back = env.svc.transition(
        env.owner,
        t.id,
        "RUNNING",
        done.version,
        reason="changes_requested",
        idempotency_key=uuid4().hex,
    )
    with pytest.raises(GuardFailed) as exc:
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "r2",
            back.version,
            idempotency_key=uuid4().hex,
        )
    assert exc.value.guard == "attempt_closed"


def test_submit_candidate_requires_running(env: Env) -> None:
    t = env.to_awaiting_review(env.new_task())
    attempt = env.svc.get_attempts(t.id)[-1]
    with pytest.raises(IllegalTransition):
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "r",
            t.version,
            idempotency_key=uuid4().hex,
        )


def test_fail_attempt_records_reason_bumps_version_keeps_status(env: Env) -> None:
    t = env.to_running(env.new_task())
    attempt = env.svc.get_attempts(t.id)[-1]
    res = env.svc.fail_attempt(
        env.owner_of(t.id),
        t.id,
        attempt.id,
        "tests red",
        t.version,
        idempotency_key=uuid4().hex,
    )
    assert res.attempt.outcome == "failed" and res.attempt.failure_reason == "tests red"
    assert res.attempt.ended_at is not None
    assert res.task.status == TaskStatus.RUNNING and res.task.version == t.version + 1
    assert env.events("task", t.id)[-1] == (
        "attempt.failed",
        {"attempt_id": attempt.id, "reason": "tests red"},
    )
    with pytest.raises(GuardFailed):
        env.svc.fail_attempt(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "again",
            res.task.version,
            idempotency_key=uuid4().hex,
        )
    with pytest.raises(DomainValidationError):
        env.svc.fail_attempt(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "",
            res.task.version,
            idempotency_key=uuid4().hex,
        )


# ---------------------------------------------------------------- A1.6 gates


def _gate(env: Env, task_id: str, bound: str | None, state: str = "passed") -> str:
    gate_id = env.ids.new()
    with env.store.write() as tx:
        tx.execute(
            "INSERT INTO gates (id, task_id, kind, spec, state, bound_revision) "
            "VALUES (?, ?, 'ci', '{}', ?, ?)",
            (gate_id, task_id, state, bound),
        )
    return gate_id


def test_submit_candidate_invalidates_gates_bound_to_other_revisions(env: Env) -> None:
    t = env.to_running(env.new_task())
    old = _gate(env, t.id, "rev-old")
    same = _gate(env, t.id, "rev-new")
    unbound = _gate(env, t.id, None, state="pending")
    other_task = env.to_running(env.new_task("other"))
    foreign = _gate(env, other_task.id, "rev-old")
    attempt = env.svc.get_attempts(t.id)[-1]
    env.svc.submit_candidate(
        env.owner_of(t.id),
        t.id,
        attempt.id,
        "rev-new",
        t.version,
        idempotency_key=uuid4().hex,
    )
    with env.store.read() as rx:
        rows = {r["id"]: dict(r) for r in rx.fetchall("SELECT * FROM gates")}
    assert (rows[old]["state"], rows[old]["bound_revision"], rows[old]["version"]) == ("pending", None, 2)
    assert (rows[same]["state"], rows[same]["bound_revision"], rows[same]["version"]) == (
        "passed",
        "rev-new",
        1,
    )
    assert (rows[unbound]["state"], rows[unbound]["version"]) == ("pending", 1)
    assert (rows[foreign]["state"], rows[foreign]["bound_revision"]) == ("passed", "rev-old")
    invalidated = [d for e, d in env.events("task", t.id) if e == "gate.invalidated"]
    assert invalidated == [{"gate_id": old, "previous_revision": "rev-old", "revision": "rev-new"}]


def test_submit_candidate_with_no_gates_emits_no_gate_events(env: Env) -> None:
    t = env.to_awaiting_review(env.new_task())
    assert "gate.invalidated" not in [e for e, _ in env.events("task", t.id)]


# ---------------------------------------------------------------- A1.7 atomicity


class _Boom(Exception):
    pass


def _explode_after_emit(env: Env, monkeypatch: pytest.MonkeyPatch, only: str | None = None) -> None:
    original = EventLog.emit

    def emit(
        self: EventLog, tx: Any, entity: str, entity_id: str, type: str, actor: str, details: dict[str, Any]
    ) -> str:
        result = original(self, tx, entity, entity_id, type, actor, details)
        if only is None or type == only:
            raise _Boom
        return result

    monkeypatch.setattr(EventLog, "emit", emit)


def test_create_is_atomic_with_its_event(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _explode_after_emit(env, monkeypatch)
    with pytest.raises(_Boom):
        env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="k")
    assert env.count("tasks") == 0 and env.count("events") == 0 and env.count("idempotency_records") == 0


@pytest.mark.parametrize("only", ["task.status_changed", "task.assigned", "attempt.started"])
def test_assign_and_start_are_atomic_with_events(
    env: Env, monkeypatch: pytest.MonkeyPatch, only: str
) -> None:
    t = env.to_ready(env.new_task())
    w = env.node("w")
    events_before, attempts_before = env.count("events"), env.count("task_attempts")
    _explode_after_emit(env, monkeypatch, only)
    with pytest.raises(_Boom):
        env.svc.assign(env.owner, t.id, w, "p", t.version, idempotency_key=uuid4().hex)
        env.svc.start_attempt(env.owner_of(t.id), t.id, "s", t.version + 1, idempotency_key=uuid4().hex)
    raw = env.raw_task(t.id)
    expected_status = "ASSIGNED" if only == "attempt.started" else "READY"
    assert raw["status"] == expected_status
    if only == "attempt.started":
        assert env.count("task_attempts") == attempts_before and raw["version"] == t.version + 1
        assert env.count("events") == events_before + 2
    else:
        assert raw["owner_node"] is None and raw["version"] == t.version
        assert env.count("events") == events_before


def test_dependency_and_candidate_atomic_with_events(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = env.new_task("a"), env.new_task("b")
    t = env.to_running(env.new_task("c"))
    attempt = env.svc.get_attempts(t.id)[-1]
    gate = _gate(env, t.id, "old")
    events_before = env.count("events")
    _explode_after_emit(env, monkeypatch, "task.dependency_added")
    with pytest.raises(_Boom):
        env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    assert env.svc.get_prerequisites(b.id) == () and env.raw_task(b.id)["version"] == b.version
    monkeypatch.undo()
    _explode_after_emit(env, monkeypatch, "task.status_changed")
    with pytest.raises(_Boom):
        env.svc.submit_candidate(
            env.owner_of(t.id),
            t.id,
            attempt.id,
            "new",
            t.version,
            idempotency_key=uuid4().hex,
        )
    with env.store.read() as rx:
        a_row = rx.fetchone(
            "SELECT outcome, candidate_revision FROM task_attempts WHERE id = ?", (attempt.id,)
        )
        g_row = rx.fetchone("SELECT state, bound_revision FROM gates WHERE id = ?", (gate,))
    assert a_row is not None and (a_row["outcome"], a_row["candidate_revision"]) == (None, None)
    assert g_row is not None and (g_row["state"], g_row["bound_revision"]) == ("passed", "old")
    assert env.raw_task(t.id)["status"] == "RUNNING"
    assert env.count("events") == events_before


def test_every_status_change_has_exactly_one_status_changed_event(env: Env) -> None:
    t = env.new_task()
    t = env.to_awaiting_review(t)
    t = env.svc.transition(env.owner, t.id, "BLOCKED", t.version, reason="r", idempotency_key=uuid4().hex)
    t = env.svc.transition(env.owner, t.id, "AWAITING_REVIEW", t.version, idempotency_key=uuid4().hex)
    t = env.svc.transition(env.owner, t.id, "CANCELLED", t.version, reason="end", idempotency_key=uuid4().hex)
    pairs = [(d["from"], d["to"]) for e, d in env.events("task", t.id) if e == "task.status_changed"]
    assert pairs == [
        ("DRAFT", "READY"),
        ("READY", "ASSIGNED"),
        ("ASSIGNED", "RUNNING"),
        ("RUNNING", "AWAITING_REVIEW"),
        ("AWAITING_REVIEW", "BLOCKED"),
        ("BLOCKED", "AWAITING_REVIEW"),
        ("AWAITING_REVIEW", "CANCELLED"),
    ]


def test_event_details_are_json_and_actor_is_the_caller(env: Env) -> None:
    other = env.node("agent-x", kind="controller")
    t = env.svc.create_task(other, env.project, _fields(), idempotency_key=uuid4().hex)
    env.svc.transition(other, t.id, "READY", t.version, idempotency_key=uuid4().hex)
    with env.store.read() as rx:
        rows = rx.fetchall("SELECT actor_node, details FROM events")
    assert {r["actor_node"] for r in rows} == {other}
    for r in rows:
        json.loads(r["details"])


# ---------------------------------------------------------------- list


def test_list_tasks_filters_and_order(env: Env) -> None:
    a = env.new_task("a", priority=50)
    b = env.new_task("b", priority=10)
    c = env.new_task("c", priority=50)
    d = env.svc.create_task(
        env.owner,
        env.project,
        _fields(kind="review", title="d", priority=10),
        idempotency_key=uuid4().hex,
    )
    assert [t.id for t in env.svc.list_tasks()] == [b.id, d.id, a.id, c.id]
    assert [t.id for t in env.svc.list_tasks(TaskFilter(kind="review"))] == [d.id]
    assert [t.id for t in env.svc.list_tasks(TaskFilter(status="DRAFT"))] == [b.id, d.id, a.id, c.id]
    ready = env.to_ready(a)
    assert [t.id for t in env.svc.list_tasks(TaskFilter(status="READY"))] == [a.id]
    w = env.node("w")
    env.svc.assign(env.owner, a.id, w, "p", ready.version, idempotency_key=uuid4().hex)
    assert [t.id for t in env.svc.list_tasks(TaskFilter(owner=w))] == [a.id]
    assert env.svc.list_tasks(TaskFilter(owner=env.owner)) == []
    project2 = env.ids.new()
    with env.store.write() as tx:
        tx.execute("INSERT INTO projects (id, name) VALUES (?, 'p2')", (project2,))
    e = env.svc.create_task(env.owner, project2, _fields(title="e"), idempotency_key=uuid4().hex)
    assert [t.id for t in env.svc.list_tasks(TaskFilter(project=project2))] == [e.id]
    assert len(env.svc.list_tasks(TaskFilter(project=env.project))) == 4


def test_list_tasks_ready_candidates(env: Env) -> None:
    a, b, c, lone = env.new_task("a"), env.new_task("b"), env.new_task("c"), env.new_task("lone")
    b = env.svc.add_dependency(env.owner, b.id, a.id, b.version, idempotency_key=uuid4().hex)
    c = env.svc.add_dependency(env.owner, c.id, a.id, c.version, idempotency_key=uuid4().hex)
    c = env.svc.add_dependency(env.owner, c.id, b.id, c.version, idempotency_key=uuid4().hex)
    assert env.svc.list_tasks(TaskFilter(ready_candidates=True)) == []
    env.to_accepted(a)
    assert [t.id for t in env.svc.list_tasks(TaskFilter(ready_candidates=True))] == [b.id]
    # listing does not move anything
    assert env.svc.get_task(b.id).status == TaskStatus.DRAFT
    b_ready = env.svc.transition(env.owner, b.id, "READY", b.version, idempotency_key=uuid4().hex)
    assert env.svc.list_tasks(TaskFilter(ready_candidates=True)) == []
    assert b_ready.status == TaskStatus.READY
    assert lone.id not in [t.id for t in env.svc.list_tasks(TaskFilter(ready_candidates=True))]


def test_task_to_dict_roundtrip(env: Env) -> None:
    t = env.to_running(env.new_task())
    assert Task.from_dict(t.to_dict()) == t
    json.dumps(t.to_dict())


def test_mutation_requires_nonblank_idempotency_key(env: Env) -> None:
    with pytest.raises(DomainValidationError):
        env.svc.create_task(env.owner, env.project, _fields())
    with pytest.raises(DomainValidationError):
        env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="  ")


def test_attempt_replay_rechecks_current_owner(env: Env) -> None:
    from trishul_agent_hub.errors import Forbidden

    task = env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="create")
    ready = env.svc.transition(env.owner, task.id, "READY", task.version, idempotency_key="ready")
    worker = env.node("worker")
    assigned = env.svc.assign(env.owner, task.id, worker, "p", ready.version, idempotency_key="assign")
    first = env.svc.start_attempt(worker, task.id, None, assigned.version, idempotency_key="start")
    assert env.svc.start_attempt(worker, task.id, None, assigned.version, idempotency_key="start") == first
    other = env.node("replacement")
    with env.store.write() as tx:
        tx.execute("UPDATE tasks SET owner_node = ? WHERE id = ?", (other, task.id))
    before = env.events("task", task.id)
    with pytest.raises(Forbidden):
        env.svc.start_attempt(worker, task.id, None, assigned.version, idempotency_key="start")
    assert env.events("task", task.id) == before


@pytest.mark.parametrize("key", [None, "", "   "])
def test_all_task_mutations_reject_missing_or_blank_key(env: Env, key: str | None) -> None:
    calls = (
        lambda: env.svc.create_task(env.owner, env.project, _fields(), idempotency_key=key),
        lambda: env.svc.add_dependency(env.owner, "task", "dep", 1, idempotency_key=key),
        lambda: env.svc.transition(env.owner, "task", "READY", 1, idempotency_key=key),
        lambda: env.svc.assign(env.owner, "task", "worker", "p", 1, idempotency_key=key),
        lambda: env.svc.start_attempt(env.owner, "task", None, 1, idempotency_key=key),
        lambda: env.svc.submit_candidate(env.owner, "task", "attempt", "rev", 1, idempotency_key=key),
        lambda: env.svc.fail_attempt(env.owner, "task", "attempt", "reason", 1, idempotency_key=key),
        lambda: env.svc.set_participants(env.owner, "task", [], 1, idempotency_key=key),
    )
    for call in calls:
        with pytest.raises(DomainValidationError, match="idempotency_key"):
            call()
    assert env.count("events") == 0


def test_transition_replay_uses_original_permission(env: Env) -> None:
    from trishul_agent_hub.errors import Forbidden, IdempotencyConflict

    task = env.new_task()
    ready = env.svc.transition(env.policy, task.id, "READY", task.version, idempotency_key="ready")
    worker = env.node("worker")
    assigned = env.svc.assign(env.owner, task.id, worker, "p", ready.version, idempotency_key="assign")
    assert env.svc.transition(env.policy, task.id, "READY", task.version, idempotency_key="ready") == ready
    controller = env.node("controller", kind="controller")
    unassigned = env.svc.transition(
        controller, task.id, "READY", assigned.version, idempotency_key="unassign"
    )
    assert (
        env.svc.transition(controller, task.id, "READY", assigned.version, idempotency_key="unassign")
        == unassigned
    )
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'policy' WHERE id = ?", (controller,))
    with pytest.raises(Forbidden):
        env.svc.transition(controller, task.id, "READY", assigned.version, idempotency_key="unassign")
    with pytest.raises(Forbidden):
        env.svc.transition(controller, task.id, "READY", assigned.version + 1, idempotency_key="unassign")
    with pytest.raises(IdempotencyConflict):
        env.svc.transition(env.policy, task.id, "READY", task.version + 1, idempotency_key="ready")


def test_owner_unassign_replay(env: Env) -> None:
    task = env.to_ready(env.new_task())
    assigned = env.svc.assign(
        env.owner, task.id, env.node("worker"), "p", task.version, idempotency_key="assign"
    )
    first = env.svc.transition(env.owner, task.id, "READY", assigned.version, idempotency_key="unassign")
    assert (
        env.svc.transition(env.owner, task.id, "READY", assigned.version, idempotency_key="unassign") == first
    )


def test_transition_legacy_replay_fails_closed_only_for_ready(env: Env) -> None:
    import json

    from trishul_agent_hub.errors import Forbidden

    task = env.new_task()
    ready = env.svc.transition(env.owner, task.id, "READY", task.version, idempotency_key="ready")
    blocked = env.svc.transition(
        env.owner, task.id, "BLOCKED", ready.version, reason="why", idempotency_key="blocked"
    )
    with env.store.write() as tx:
        for key in ("ready", "blocked"):
            row = tx.fetchone(
                "SELECT result FROM idempotency_records WHERE caller_node = ? "
                "AND operation = 'task.transition' AND key = ?",
                (env.owner, key),
            )
            assert row is not None
            result = json.loads(row["result"])
            result.pop("_authorization_operation", None)
            tx.execute(
                "UPDATE idempotency_records SET result = ? WHERE caller_node = ? "
                "AND operation = 'task.transition' AND key = ?",
                (json.dumps(result), env.owner, key),
            )
    with pytest.raises(Forbidden):
        env.svc.transition(env.owner, task.id, "READY", task.version, idempotency_key="ready")
    assert (
        env.svc.transition(
            env.owner, task.id, "BLOCKED", ready.version, reason="why", idempotency_key="blocked"
        )
        == blocked
    )


def test_subtask_replay_rechecks_parent_authorization(env: Env) -> None:
    from trishul_agent_hub.errors import Forbidden

    parent = env.svc.create_task(env.owner, env.project, _fields(), idempotency_key="parent")
    ready = env.svc.transition(env.owner, parent.id, "READY", parent.version, idempotency_key="ready")
    worker = env.node("worker")
    env.svc.assign(env.owner, parent.id, worker, "p", ready.version, idempotency_key="assign")
    orchestrator = env.node("orchestrator", kind="orchestrator", provider="p")
    fields = _fields(parent_id=parent.id)
    first = env.svc.create_task(orchestrator, env.project, fields, idempotency_key="child")
    assert env.svc.create_task(orchestrator, env.project, fields, idempotency_key="child") == first
    with env.store.write() as tx:
        tx.execute("UPDATE tasks SET owner_provider = ? WHERE id = ?", ("q", parent.id))
    before = env.count("events")
    with pytest.raises(Forbidden):
        env.svc.create_task(orchestrator, env.project, fields, idempotency_key="child")
    assert env.count("events") == before


def test_create_replay_rechecks_actor_authority(env: Env) -> None:
    from trishul_agent_hub.errors import Forbidden

    actor = env.node("controller", kind="controller")
    first = env.svc.create_task(actor, env.project, _fields(), idempotency_key="create")
    assert env.svc.create_task(actor, env.project, _fields(), idempotency_key="create") == first
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = ? WHERE id = ?", ("specialist", actor))
    before = env.count("events")
    with pytest.raises(Forbidden):
        env.svc.create_task(actor, env.project, _fields(), idempotency_key="create")
    assert env.count("events") == before
