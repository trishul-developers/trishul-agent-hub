"""Replay authorization covers the requested sender and recipient."""

import pytest

from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.errors import Forbidden, IdempotencyConflict


def snapshot(env: MsgEnv) -> tuple[int, ...]:
    return tuple(env.count(table) for table in ("events", "idempotency_records", "messages", "escalations"))


@pytest.mark.parametrize("converted", [False, True])
def test_send_replay_rechecks_requested_recipient(msg_env: MsgEnv, converted: bool) -> None:
    env = msg_env
    if converted:
        for _ in range(3):
            env.send(env.engineer, "agent.cross-reviewer.1")
    result = env.send(env.engineer, "agent.cross-reviewer.1", key="send")
    assert result.converted_to_escalation == converted
    assert env.send(env.engineer, "agent.cross-reviewer.1", key="send") == result
    current = env.tasks.get_task(env.task.id)
    env.tasks.set_participants(env.controller, env.task.id, [], current.version, idempotency_key="remove")
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.send(env.engineer, "agent.cross-reviewer.1", key="send")
    assert snapshot(env) == before


def test_send_and_raise_recheck_sender(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.reviewer, "agent.core-engineer.1", key="send")
    args = (env.reviewer, env.task.id, "controller", "q", None, None)
    raised = env.escalations.raise_escalation(*args, idempotency_key="raise")
    assert env.escalations.raise_escalation(*args, idempotency_key="raise") == raised
    current = env.tasks.get_task(env.task.id)
    env.tasks.set_participants(env.controller, env.task.id, [], current.version, idempotency_key="remove")
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.send(env.reviewer, "agent.core-engineer.1", key="send")
    with pytest.raises(Forbidden):
        env.escalations.raise_escalation(*args, idempotency_key="raise")
    assert snapshot(env) == before


def test_resolve_replay_rechecks_resolver(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = env.escalations.raise_escalation(
        env.engineer, env.task.id, "controller", "q", None, None, idempotency_key="raise"
    )
    result = env.escalations.resolve(env.controller, esc.id, "answer", esc.version, "resolve")
    assert env.escalations.resolve(env.controller, esc.id, "answer", esc.version, "resolve") == result
    with pytest.raises(IdempotencyConflict):
        env.escalations.resolve(env.controller, esc.id, "different", esc.version, "resolve")
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'specialist' WHERE id = ?", (env.controller,))
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.escalations.resolve(env.controller, esc.id, "answer", esc.version, "resolve")
    assert snapshot(env) == before
