"""H2.08 escalations (A2.2 for escalations, A2.11 service half)."""

import json

import pytest

from tests.delivery_helpers import receive
from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    GuardFailed,
    IdempotencyConflict,
    NotFound,
    VersionConflict,
)

ENGINEER = "agent.core-engineer.1"


def test_raise_explicit_escalation_to_the_controller(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = env.escalations.raise_escalation(
        env.engineer,
        env.task.id,
        "controller",
        "Which API shape?",
        ["a", "b"],
        "a",
        idempotency_key="e1",
    )
    assert esc.cause == "explicit" and esc.audience == "controller" and esc.state == "open"
    assert esc.raised_by == env.engineer and esc.options == ["a", "b"] and esc.recommendation == "a"
    assert esc.version == 1 and esc.created_at is not None and esc.source_message_id is None
    msg = env.row(
        "SELECT m.*, d.recipient_node, d.state FROM messages m JOIN deliveries d ON d.message_id = m.id "
        "WHERE m.type = 'escalation'"
    )
    assert msg["sender_node"] == env.engineer and msg["task_id"] == env.task.id
    assert msg["recipient_node"] == env.controller and msg["state"] == "PENDING"
    body = json.loads(msg["body"])
    assert body["escalation_id"] == esc.id and body["question"] == "Which API shape?"
    ((etype, actor, details),) = env.events("escalation.")
    assert (etype, actor) == ("escalation.raised", env.engineer)
    assert details["escalation_id"] == esc.id and details["cause"] == "explicit"
    # the controller receives it
    (got,) = receive(env.deliveries, env.controller)
    assert got.message["type"] == "escalation"


def test_raise_to_the_owner_goes_to_the_owner_node(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = env.escalations.raise_escalation(
        env.reviewer, env.task.id, "owner", "Budget?", None, None, idempotency_key="e2"
    )
    assert esc.options == []
    row = env.row("SELECT recipient_node FROM deliveries")
    assert row["recipient_node"] == env.owner


def test_raise_requires_task_access_and_valid_input(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(Forbidden):
        env.escalations.raise_escalation(
            env.outsider, env.task.id, "controller", "q", None, None, idempotency_key="x"
        )
    assert env.count("escalations") == 0 and env.events("escalation.") == []
    for kw in ({"audience": "everyone"}, {"question": "  "}, {"options": "nope"}):
        args = {"audience": "controller", "question": "q", "options": None, **kw}
        with pytest.raises(DomainValidationError):
            env.escalations.raise_escalation(
                env.engineer,
                env.task.id,
                args["audience"],
                args["question"],
                args["options"],
                None,
                idempotency_key="y",  # type: ignore[arg-type]
            )
    with pytest.raises(NotFound):
        env.escalations.raise_escalation(
            env.engineer, "no-task", "controller", "q", None, None, idempotency_key="z"
        )
    assert env.count("escalations") == 0


def test_raise_is_idempotent(msg_env: MsgEnv) -> None:
    env = msg_env
    a = env.escalations.raise_escalation(
        env.engineer, env.task.id, "controller", "q", None, None, idempotency_key="k"
    )
    b = env.escalations.raise_escalation(
        env.engineer, env.task.id, "controller", "q", None, None, idempotency_key="k"
    )
    assert a == b and env.count("escalations") == 1 and env.count("messages") == 1
    with pytest.raises(IdempotencyConflict):
        env.escalations.raise_escalation(
            env.engineer, env.task.id, "owner", "q", None, None, idempotency_key="k"
        )


def _raise(env: MsgEnv, audience: str = "controller", actor: str | None = None):  # type: ignore[no-untyped-def]
    return env.escalations.raise_escalation(
        actor or env.engineer, env.task.id, audience, "q?", None, None, idempotency_key=env.ids.new()
    )


def test_controller_resolves_controller_audience_and_raiser_is_notified(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = _raise(env)
    done = env.escalations.resolve(env.controller, esc.id, "go with a", esc.version, "resolve-110")
    assert done.state == "resolved" and done.resolution == "go with a"
    assert done.resolved_by == env.controller and done.resolved_at is not None and done.version == 2
    events = env.events("escalation.resolved")
    assert len(events) == 1 and events[0][1] == env.controller
    notice = env.row(
        "SELECT m.type, m.sender_node, m.body, d.recipient_node FROM messages m "
        "JOIN deliveries d ON d.message_id = m.id WHERE m.type = 'status_notice'"
    )
    assert notice["recipient_node"] == env.engineer and notice["sender_node"] == env.controller
    assert json.loads(notice["body"])["resolution"] == "go with a"
    got = receive(env.deliveries, env.engineer)
    assert got[0].message["type"] == "status_notice"
    # owner can resolve controller-audience escalations too
    other = _raise(env)
    assert (
        env.escalations.resolve(env.owner, other.id, "ok", other.version, "resolve-125").state == "resolved"
    )


def test_a2_2_specialists_cannot_resolve_and_nothing_changes(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = _raise(env)
    events_before = len(env.events())
    for who in (env.engineer, env.reviewer, env.outsider):
        with pytest.raises(Forbidden):
            env.escalations.resolve(who, esc.id, "self-approved", esc.version, "resolve-134")
    row = env.row("SELECT state, version, resolution FROM escalations WHERE id = ?", (esc.id,))
    assert (row["state"], row["version"], row["resolution"]) == ("open", 1, None)
    assert len(env.events()) == events_before


def test_owner_audience_is_owner_only(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = _raise(env, "owner")
    with pytest.raises(Forbidden):
        env.escalations.resolve(env.controller, esc.id, "no", esc.version, "resolve-144")
    assert env.escalations.resolve(env.owner, esc.id, "yes", esc.version, "resolve-145").state == "resolved"


def test_resolve_checks_version_state_and_existence(msg_env: MsgEnv) -> None:
    env = msg_env
    esc = _raise(env)
    with pytest.raises(VersionConflict):
        env.escalations.resolve(env.controller, esc.id, "x", 99, "resolve-152")
    env.escalations.resolve(env.controller, esc.id, "x", esc.version, "resolve-153")
    with pytest.raises((VersionConflict, GuardFailed)):
        env.escalations.resolve(env.controller, esc.id, "y", esc.version, "resolve-155")
    with pytest.raises(GuardFailed):
        env.escalations.resolve(env.controller, esc.id, "y", 2, "resolve-157")
    with pytest.raises(NotFound):
        env.escalations.resolve(env.controller, "nope", "y", 1, "resolve-159")
    with pytest.raises(DomainValidationError):
        fresh = _raise(env)
        env.escalations.resolve(env.controller, fresh.id, " ", fresh.version, "resolve-162")
    assert len(env.events("escalation.resolved")) == 1


def test_list_is_for_owner_and_controller_and_filters(msg_env: MsgEnv) -> None:
    env = msg_env
    a = _raise(env, "controller")
    b = _raise(env, "owner")
    env.escalations.resolve(env.controller, a.id, "done", a.version, "resolve-170")
    for who in (env.owner, env.controller):
        assert {e.id for e in env.escalations.list_escalations(who)} == {a.id, b.id}
    assert [e.id for e in env.escalations.list_escalations(env.owner, state="open")] == [b.id]
    assert [e.id for e in env.escalations.list_escalations(env.owner, audience="controller")] == [a.id]
    assert env.escalations.list_escalations(env.owner, state="open", audience="controller") == []
    for who in (env.engineer, env.reviewer, env.outsider):
        with pytest.raises(Forbidden):
            env.escalations.list_escalations(who)
    with pytest.raises(DomainValidationError):
        env.escalations.list_escalations(env.owner, state="weird")


def test_attempt_limit_escalation_is_created_once_while_open(msg_env: MsgEnv) -> None:
    env = msg_env
    first = env.escalations.raise_for_attempt_limit(env.engineer, env.task.id, 2, 2)
    assert first.cause == "attempt_limit" and first.audience == "controller"
    assert first.raised_by == env.engineer and "2" in first.question
    again = env.escalations.raise_for_attempt_limit(env.engineer, env.task.id, 2, 2)
    assert again.id == first.id and env.count("escalations") == 1
    assert len(env.events("escalation.raised")) == 1
    env.escalations.resolve(env.controller, first.id, "retry", first.version, "resolve-191")
    third = env.escalations.raise_for_attempt_limit(env.engineer, env.task.id, 2, 2)
    assert third.id != first.id and env.count("escalations") == 2
