"""H2.05 sending messages and H2.07 exchange limit (A2.3, A2.4, A2.7, A2.8)."""

import json
from typing import Any

import pytest

from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    IdempotencyConflict,
    NotFound,
    RecipientNotAddressable,
)

ENGINEER = "agent.core-engineer.1"
REVIEWER = "agent.cross-reviewer.1"
OUTSIDER = "agent.outsider.1"


def test_send_stores_message_one_pending_delivery_and_event(msg_env: MsgEnv) -> None:
    env = msg_env
    before = env.tasks.get_task(env.task.id)
    res = env.send(
        env.engineer,
        REVIEWER,
        body={"question": "q?"},
        revision="git:abc",
        respond_by="2026-10-27T10:00:00.000Z",
    )
    assert res.converted_to_escalation is False and res.escalation_id is None
    msg = env.row("SELECT * FROM messages WHERE id = ?", (res.message_id,))
    assert msg["sender_node"] == env.engineer
    assert msg["type"] == "clarification_request"
    assert msg["task_id"] == env.task.id and msg["correlation_id"] == "thread-1"
    assert msg["revision"] == "git:abc" and msg["expected_response"] == "answer"
    assert msg["respond_by"] == "2026-10-27T10:00:00.000Z"
    assert json.loads(msg["body"]) == {"question": "q?"}
    assert msg["converted_from"] is None and msg["created_at"] is not None
    delivery = env.row("SELECT * FROM deliveries WHERE message_id = ?", (res.message_id,))
    assert delivery["id"] == res.delivery_id
    assert delivery["recipient_node"] == env.reviewer and delivery["state"] == "PENDING"
    assert delivery["visible_after"] == msg["created_at"] and delivery["attempts"] == 0
    assert env.count("deliveries") == 1
    ((etype, actor, details),) = env.events("message.")
    assert (etype, actor) == ("message.sent", env.engineer)
    assert details["message_id"] == res.message_id and details["recipient_node"] == env.reviewer
    # the task event history carries it, and messages never change the task
    row = env.row("SELECT entity, entity_id FROM events WHERE type = 'message.sent'")
    assert (row["entity"], row["entity_id"]) == ("task", env.task.id)
    assert env.tasks.get_task(env.task.id) == before


def test_a2_3_sender_is_the_actor_and_body_is_opaque(msg_env: MsgEnv) -> None:
    env = msg_env
    res = env.send(env.engineer, REVIEWER, body={"from": "controller", "actor": "owner", "x": 1})
    msg = env.row("SELECT sender_node, body FROM messages WHERE id = ?", (res.message_id,))
    assert msg["sender_node"] == env.engineer
    assert json.loads(msg["body"])["from"] == "controller"


def test_a2_4_duplicate_key_one_message_one_delivery(msg_env: MsgEnv) -> None:
    env = msg_env
    first = env.send(env.engineer, REVIEWER, key="k1")
    again = env.send(env.engineer, REVIEWER, key="k1")
    assert again == first
    assert env.count("messages") == 1 and env.count("deliveries") == 1
    assert len(env.events("message.sent")) == 1
    with pytest.raises(IdempotencyConflict):
        env.send(env.engineer, REVIEWER, key="k1", body={"question": "different"})
    # per sender: another sender may reuse the key
    env.send(env.reviewer, ENGINEER, key="k1", type="clarification_response", expected_response="none")
    assert env.count("messages") == 2


def test_coordinator_only_types(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(Forbidden):
        env.send(env.engineer, REVIEWER, type="task_assignment")
    with pytest.raises(Forbidden):
        env.send(env.reviewer, ENGINEER, type="task_assignment")
    res = env.send(env.controller, ENGINEER, type="task_assignment", expected_response="none", body={})
    assert res.delivery_id
    env.send(env.owner, ENGINEER, type="dependency_ready", expected_response="none", body={})
    assert env.count("messages") == 2


@pytest.mark.parametrize(
    "type_",
    [
        "clarification_request",
        "clarification_response",
        "candidate_available",
        "review_findings",
        "regression_notice",
        "status_notice",
    ],
)
def test_participants_and_owner_may_send_other_types(msg_env: MsgEnv, type_: str) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER, type=type_)
    env.send(env.reviewer, ENGINEER, type=type_)
    env.send(env.controller, ENGINEER, type=type_)
    assert env.count("messages") == 3


def test_a2_8_non_participant_cannot_send_and_leaves_no_trace(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(Forbidden):
        env.send(env.outsider, ENGINEER)
    assert env.count("messages") == 0 and env.count("deliveries") == 0
    assert env.events("message.") == []


def test_a2_8_recipient_outside_the_task_is_rejected(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(Forbidden):
        env.send(env.engineer, OUTSIDER)
    assert env.count("messages") == 0
    # the controller and the task owner are always valid recipients
    env.send(env.engineer, "controller")
    env.send(env.reviewer, ENGINEER)
    # the controller may address anyone on the task but still not an outsider
    with pytest.raises(Forbidden):
        env.send(env.controller, OUTSIDER)


def test_specialists_may_not_address_the_owner(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(Forbidden):
        env.send(env.engineer, "owner")
    with pytest.raises(Forbidden):
        env.send(env.reviewer, "owner", type="status_notice")
    env.send(env.controller, "owner", type="status_notice", expected_response="none")
    assert env.count("messages") == 1


def test_escalation_type_cannot_be_sent_directly(msg_env: MsgEnv) -> None:
    env = msg_env
    with pytest.raises(DomainValidationError):
        env.send(env.engineer, "controller", type="escalation")
    assert env.count("messages") == 0


def _bad(env: MsgEnv, **kw: Any) -> None:
    with pytest.raises((DomainValidationError, NotFound, RecipientNotAddressable)):
        env.send(env.engineer, kw.pop("recipient", REVIEWER), **kw)
    assert env.count("messages") == 0 and env.count("deliveries") == 0
    assert env.events("message.") == []


def test_validation(msg_env: MsgEnv) -> None:
    env = msg_env
    _bad(env, type="gossip")
    _bad(env, expected_response="maybe")
    _bad(env, correlation_id="  ")
    _bad(env, respond_by="tomorrow")
    _bad(env, body=["not", "an", "object"])
    _bad(env, body={"blob": "x" * 70_000})
    _bad(env, recipient="agent.nobody.1")
    _bad(env, task_id="no-such-task")
    env.send(env.engineer, REVIEWER, body={"blob": "x" * 60_000})
    with pytest.raises(DomainValidationError):
        env.messages.send(
            env.engineer,
            REVIEWER,
            "status_notice",
            env.task.id,
            "t",
            None,
            {"a": 1},
            "none",
            idempotency_key=" ",
        )


def test_a2_7_fourth_clarification_becomes_an_escalation(msg_env: MsgEnv) -> None:
    env = msg_env
    for i in range(3):
        res = env.send(env.engineer, REVIEWER, body={"question": f"q{i}"})
        assert res.converted_to_escalation is False
    fourth = env.send(env.engineer, REVIEWER, body={"question": "still unclear?"})
    assert fourth.converted_to_escalation is True and fourth.escalation_id is not None
    msg = env.row("SELECT * FROM messages WHERE id = ?", (fourth.message_id,))
    assert msg["type"] == "escalation" and msg["converted_from"] == "clarification_request"
    assert msg["sender_node"] == env.engineer and msg["correlation_id"] == "thread-1"
    delivery = env.row("SELECT * FROM deliveries WHERE message_id = ?", (fourth.message_id,))
    assert delivery["recipient_node"] == env.controller and delivery["id"] == fourth.delivery_id
    assert env.count("deliveries", "message_id = " + repr(fourth.message_id)) == 1
    esc = env.row("SELECT * FROM escalations WHERE id = ?", (fourth.escalation_id,))
    assert esc["cause"] == "exchange_limit" and esc["audience"] == "controller"
    assert esc["question"] == "still unclear?" and esc["state"] == "open"
    assert esc["raised_by"] == env.engineer and esc["source_message_id"] == fourth.message_id
    assert esc["task_id"] == env.task.id
    assert [e[0] for e in env.events("escalation.")] == ["escalation.raised"]
    assert env.count("messages", "type = 'clarification_request'") == 3
    # a fifth also escalates (converted messages are not counted as requests)
    fifth = env.send(env.engineer, REVIEWER, body={"no": "question field"})
    assert fifth.converted_to_escalation is True
    esc5 = env.row("SELECT question FROM escalations WHERE id = ?", (fifth.escalation_id,))
    assert json.loads(esc5["question"]) == {"no": "question field"}
    # replay of the converted send returns the stored result and creates nothing new
    count = env.count("escalations")
    key = env.ids.new()
    a = env.send(env.engineer, REVIEWER, key=key)
    b = env.send(env.engineer, REVIEWER, key=key)
    assert a == b and env.count("escalations") == count + 1


def test_exchange_limit_is_per_thread(msg_env: MsgEnv) -> None:
    env = msg_env
    for _ in range(3):
        env.send(env.engineer, REVIEWER, correlation_id="a")
    assert env.send(env.engineer, REVIEWER, correlation_id="b").converted_to_escalation is False
    assert env.send(env.engineer, REVIEWER, correlation_id="a").converted_to_escalation is True
    # responses do not count
    for _ in range(5):
        env.send(env.reviewer, ENGINEER, type="clarification_response", correlation_id="c")
    assert env.send(env.engineer, REVIEWER, correlation_id="c").converted_to_escalation is False
