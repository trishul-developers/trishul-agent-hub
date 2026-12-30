"""A2.2 and H2.03 enforcement inside the H1 task and artifact services."""

from uuid import uuid4

import pytest

from tests.agent_helpers import insert_agent
from tests.auth.conftest import AuthEnv
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.tasks import TaskFields, TaskFilter
from trishul_agent_hub.errors import DomainValidationError, Forbidden, NotFound, VersionConflict


def snapshot(env: AuthEnv) -> tuple[int, int, int]:
    return env.count("events"), env.count("tasks"), env.count("idempotency_records")


@pytest.fixture
def world(auth_env: AuthEnv) -> AuthEnv:
    auth_env.eng = auth_env.node("agent.core-engineer.1")  # type: ignore[attr-defined]
    auth_env.rev = auth_env.node("agent.cross-reviewer.1", provider="claude", role="architect")  # type: ignore[attr-defined]
    auth_env.ctrl = auth_env.node("controller", kind="controller", provider="claude", role="controller")  # type: ignore[attr-defined]
    auth_env.rt = auth_env.node("runtime", kind="runtime", provider=None, role=None)  # type: ignore[attr-defined]
    return auth_env


def test_specialist_cannot_create_assign_accept_or_edit(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    task = world.ready(world.task())
    running = world.running(eng)
    snap = snapshot(world)
    fields = TaskFields(kind="impl", title="x", objective="o", acceptance=[], risk_tier="tier2")
    with pytest.raises(Forbidden):
        world.tasks.create_task(eng, world.project, fields, idempotency_key=uuid4().hex)
    with pytest.raises(Forbidden):
        world.tasks.assign(eng, task.id, eng, "codex", task.version, idempotency_key=uuid4().hex)
    with pytest.raises(Forbidden):
        world.tasks.transition(eng, running.id, "ACCEPTED", running.version, idempotency_key=uuid4().hex)
    with pytest.raises(Forbidden):
        world.tasks.transition(
            eng,
            task.id,
            "ASSIGNED",
            task.version,
            owner_node=eng,
            idempotency_key=uuid4().hex,
        )
    with pytest.raises(Forbidden):
        world.tasks.transition(
            eng,
            running.id,
            "CANCELLED",
            running.version,
            reason="x",
            idempotency_key=uuid4().hex,
        )
    with pytest.raises(Forbidden):
        world.tasks.add_dependency(eng, task.id, running.id, task.version, idempotency_key=uuid4().hex)
    with pytest.raises(Forbidden):
        world.tasks.set_participants(eng, task.id, [eng], task.version, idempotency_key=uuid4().hex)
    assert snapshot(world) == snap
    assert world.tasks.get_task(task.id).version == task.version


def test_forbidden_beats_version_conflict_and_idempotency_is_not_recorded(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    task = world.task()
    snap = snapshot(world)
    with pytest.raises(Forbidden):
        world.tasks.transition(eng, task.id, "READY", 999, idempotency_key="k")
    assert snapshot(world) == snap
    with pytest.raises(NotFound):
        world.tasks.transition(eng, "missing", "READY", 1, idempotency_key=uuid4().hex)


def test_task_owner_may_block_but_not_accept(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    running = world.running(eng)
    blocked = world.tasks.transition(
        eng,
        running.id,
        "BLOCKED",
        running.version,
        reason="waiting",
        idempotency_key=uuid4().hex,
    )
    assert blocked.status == "BLOCKED"
    other: str = world.rev  # type: ignore[attr-defined]
    with pytest.raises(Forbidden):
        world.tasks.transition(other, blocked.id, "RUNNING", blocked.version, idempotency_key=uuid4().hex)
    with pytest.raises(Forbidden):
        world.tasks.transition(
            eng, blocked.id, "RUNNING", blocked.version, idempotency_key=uuid4().hex
        )  # unblock is not the owner's
    resumed = world.tasks.transition(
        world.owner, blocked.id, "RUNNING", blocked.version, idempotency_key=uuid4().hex
    )
    assert resumed.status == "RUNNING"


def test_controller_and_owner_accept_policy_cannot(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    ctrl: str = world.ctrl  # type: ignore[attr-defined]
    running = world.running(eng)
    attempt = world.tasks.get_attempts(running.id)[-1]
    t = world.tasks.submit_candidate(
        eng, running.id, attempt.id, "r1", running.version, idempotency_key=uuid4().hex
    ).task
    reviews = ReviewService(world.store, world.clock, world.ids, world.tasks, ())
    with pytest.raises(Forbidden):
        reviews.accept_task(world.policy, t.id, "r1", t.version, idempotency_key="policy")
    with pytest.raises(Forbidden):
        reviews.accept_task(ctrl, t.id, "r1", t.version, override_reason="test", idempotency_key="ctrl")
    assert (
        reviews.accept_task(
            world.owner, t.id, "r1", t.version, override_reason="test", idempotency_key="owner"
        ).status
        == "ACCEPTED"
    )


def test_attempt_rights(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    rev: str = world.rev  # type: ignore[attr-defined]
    rt: str = world.rt  # type: ignore[attr-defined]
    ctrl: str = world.ctrl  # type: ignore[attr-defined]
    task = world.assigned(eng)
    snap = snapshot(world)
    for stranger in (rev, world.owner, ctrl):
        with pytest.raises(Forbidden):
            world.tasks.start_attempt(stranger, task.id, None, task.version, idempotency_key=uuid4().hex)
    assert snapshot(world) == snap
    # PLAN_V2 section 5.2: a runtime acts only for the agents it runs. Before it runs this one, it is
    # refused (this was allowed for every runtime in H2).
    with pytest.raises(Forbidden):
        world.tasks.start_attempt(rt, task.id, "sess", task.version, idempotency_key=uuid4().hex)
    other_rt = world.node("runtime.other", kind="runtime", provider=None, role=None)
    insert_agent(world.store, eng, other_rt)
    with pytest.raises(Forbidden):
        world.tasks.start_attempt(rt, task.id, "sess", task.version, idempotency_key=uuid4().hex)
    with world.store.write() as tx:
        tx.execute(
            "UPDATE agents SET runner_node = ?, workdir = '/w', workdir_key = '/w' WHERE node_id = ?",
            (rt, eng),
        )
    started = world.tasks.start_attempt(
        rt, task.id, "sess", task.version, idempotency_key=uuid4().hex
    )  # runtime acts for a session
    attempt = started.attempt
    with pytest.raises(Forbidden):
        world.tasks.submit_candidate(
            rt, task.id, attempt.id, "r", started.task.version, idempotency_key=uuid4().hex
        )
    with pytest.raises(Forbidden):
        world.tasks.submit_candidate(
            rev,
            task.id,
            attempt.id,
            "r",
            started.task.version,
            idempotency_key=uuid4().hex,
        )
    failed = world.tasks.fail_attempt(
        rt, task.id, attempt.id, "crash", started.task.version, idempotency_key=uuid4().hex
    )
    assert failed.attempt.outcome == "failed"
    again = world.tasks.start_attempt(eng, task.id, None, failed.task.version, idempotency_key=uuid4().hex)
    done = world.tasks.submit_candidate(
        eng,
        task.id,
        again.attempt.id,
        "r2",
        again.task.version,
        idempotency_key=uuid4().hex,
    )
    assert done.task.status == "AWAITING_REVIEW"


def test_create_subtask_rules(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    rev: str = world.rev  # type: ignore[attr-defined]
    parent = world.assigned(eng)
    sub = TaskFields(
        kind="impl", title="sub", objective="o", acceptance=[], risk_tier="tier2", parent_id=parent.id
    )
    created = world.tasks.create_task(
        eng, world.project, sub, idempotency_key=uuid4().hex
    )  # role core-engineer has subtask, owns parent
    assert created.parent_id == parent.id
    with pytest.raises(Forbidden):
        world.tasks.create_task(
            rev, world.project, sub, idempotency_key=uuid4().hex
        )  # not the owner of the parent
    orch = world.node("orch", kind="orchestrator", provider="codex", role="controller")
    assert (
        world.tasks.create_task(orch, world.project, sub, idempotency_key=uuid4().hex).parent_id == parent.id
    )  # owner's provider
    orch_other = world.node("orch2", kind="orchestrator", provider="claude", role="controller")
    with pytest.raises(Forbidden):
        world.tasks.create_task(orch_other, world.project, sub, idempotency_key=uuid4().hex)
    plain = TaskFields(kind="impl", title="top", objective="o", acceptance=[], risk_tier="tier2")
    with pytest.raises(Forbidden):
        world.tasks.create_task(orch, world.project, plain, idempotency_key=uuid4().hex)


def test_unknown_actor_is_forbidden(world: AuthEnv) -> None:
    fields = TaskFields(kind="impl", title="x", objective="o", acceptance=[], risk_tier="tier2")
    with pytest.raises(Forbidden):
        world.tasks.create_task("no-such-node", world.project, fields, idempotency_key=uuid4().hex)


def test_task_reads_are_scoped(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    rev: str = world.rev  # type: ignore[attr-defined]
    ctrl: str = world.ctrl  # type: ignore[attr-defined]
    mine = world.assigned(eng)
    other = world.task()
    assert world.tasks.get_task_for(eng, mine.id).id == mine.id
    with pytest.raises(Forbidden):
        world.tasks.get_task_for(rev, mine.id)
    with pytest.raises(NotFound):
        world.tasks.get_task_for(rev, "missing")
    assert world.tasks.get_task_for(ctrl, other.id).id == other.id
    assert world.tasks.get_task_for(world.policy, other.id).id == other.id
    assert {t.id for t in world.tasks.list_tasks_for(eng, TaskFilter())} == {mine.id}
    assert world.tasks.list_tasks_for(rev, TaskFilter()) == []
    assert {t.id for t in world.tasks.list_tasks_for(ctrl, TaskFilter())} == {mine.id, other.id}
    mine2 = world.tasks.set_participants(
        world.owner, mine.id, [rev], mine.version, idempotency_key=uuid4().hex
    )
    assert world.tasks.get_task_for(rev, mine2.id).id == mine.id
    assert {t.id for t in world.tasks.list_tasks_for(rev, TaskFilter())} == {mine.id}


def test_set_participants(world: AuthEnv) -> None:
    eng: str = world.eng  # type: ignore[attr-defined]
    rev: str = world.rev  # type: ignore[attr-defined]
    ctrl: str = world.ctrl  # type: ignore[attr-defined]
    task = world.assigned(eng)
    before = len(world.events())
    updated = world.tasks.set_participants(
        ctrl, task.id, [rev, rev, ctrl], task.version, idempotency_key=uuid4().hex
    )
    assert updated.participants == (rev, ctrl)
    assert updated.version == task.version + 1
    new = world.events()[before:]
    assert [(t, e, a) for t, e, a, _ in new] == [("task.participants_set", "task", ctrl)]
    assert new[0][3]["participants"] == [rev, ctrl]
    cleared = world.tasks.set_participants(
        world.owner, task.id, [], updated.version, idempotency_key=uuid4().hex
    )
    assert cleared.participants == ()
    with pytest.raises(VersionConflict):
        world.tasks.set_participants(world.owner, task.id, [rev], task.version, idempotency_key=uuid4().hex)
    with pytest.raises(NotFound):
        world.tasks.set_participants(
            world.owner, task.id, ["ghost"], cleared.version, idempotency_key=uuid4().hex
        )
    with pytest.raises(DomainValidationError):
        world.tasks.set_participants(world.owner, task.id, [""], cleared.version, idempotency_key=uuid4().hex)
    with pytest.raises(NotFound):
        world.tasks.set_participants(world.owner, "missing", [rev], 1, idempotency_key=uuid4().hex)


def test_set_participants_idempotent(world: AuthEnv) -> None:
    rev: str = world.rev  # type: ignore[attr-defined]
    task = world.task()
    a = world.tasks.set_participants(world.owner, task.id, [rev], task.version, idempotency_key="p1")
    b = world.tasks.set_participants(world.owner, task.id, [rev], task.version, idempotency_key="p1")
    assert a == b and a.version == task.version + 1
    assert sum(1 for t, *_ in world.events() if t == "task.participants_set") == 1
