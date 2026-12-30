"""H2.06 deliveries (A2.5, A2.6, A2.14)."""

import threading
from datetime import timedelta
from uuid import uuid4

import pytest

from tests.delivery_helpers import ack, extend, receive
from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.errors import DomainValidationError, Forbidden, NotFound, StaleClaim

ENGINEER = "agent.core-engineer.1"
REVIEWER = "agent.cross-reviewer.1"


def _state(env: MsgEnv, delivery_id: str) -> str:
    return str(env.row("SELECT state FROM deliveries WHERE id = ?", (delivery_id,))["state"])


def test_receive_claims_in_message_order_and_respects_max(msg_env: MsgEnv) -> None:
    env = msg_env
    sent = [env.send(env.engineer, REVIEWER, correlation_id=f"t{i}") for i in range(4)]
    got = receive(env.deliveries, env.reviewer, max=3)
    assert [g.delivery_id for g in got] == [s.delivery_id for s in sent[:3]]
    first = got[0]
    assert first.message["id"] == sent[0].message_id
    assert first.message["sender_identity"] == ENGINEER
    assert first.message["type"] == "clarification_request"
    assert first.message["body"] == {"question": "which way?"}
    assert first.message["task_id"] == env.task.id and first.message["correlation_id"] == "t0"
    assert first.claim_token and len({g.claim_token for g in got}) == 3
    row = env.row("SELECT * FROM deliveries WHERE id = ?", (first.delivery_id,))
    assert (
        row["state"] == "CLAIMED"
        and row["attempts"] == 1
        and row["claim_token"].startswith("sha256:")
        and row["claim_token"] != first.claim_token
    )
    assert (
        row["visible_after"]
        > env.row("SELECT created_at FROM messages WHERE id = ?", (first.message["id"],))["created_at"]
    )
    claimed = env.events("delivery.claimed")
    assert len(claimed) == 3 and claimed[0][1] == env.reviewer
    assert claimed[0][2]["delivery_id"] == first.delivery_id
    # the claimed ones are invisible; the rest follow
    rest = receive(env.deliveries, env.reviewer, max=10)
    assert [g.delivery_id for g in rest] == [sent[3].delivery_id]
    assert receive(env.deliveries, env.reviewer) == []


def test_receive_only_returns_the_actors_own_deliveries(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER)
    assert receive(env.deliveries, env.engineer) == []
    assert receive(env.deliveries, env.outsider) == []
    assert len(receive(env.deliveries, env.reviewer)) == 1


def test_receive_validates_parameters(msg_env: MsgEnv) -> None:
    env = msg_env
    for kw in ({"max": 0}, {"max": 1001}, {"visibility_seconds": 0}, {"visibility_seconds": 3601}):
        with pytest.raises(DomainValidationError):
            receive(env.deliveries, env.reviewer, **kw)  # type: ignore[arg-type]


def test_a2_5_unacked_delivery_is_redelivered_with_new_token(msg_env: MsgEnv) -> None:
    env = msg_env
    sent = env.send(env.engineer, REVIEWER)
    (first,) = receive(env.deliveries, env.reviewer, visibility_seconds=60)
    env.clock.advance(timedelta(seconds=59))
    assert receive(env.deliveries, env.reviewer) == []
    env.clock.advance(timedelta(seconds=2))
    (second,) = receive(env.deliveries, env.reviewer, visibility_seconds=60)
    assert second.delivery_id == first.delivery_id == sent.delivery_id
    assert second.claim_token != first.claim_token and second.attempts == 2
    with pytest.raises(StaleClaim):
        ack(env.deliveries, env.reviewer, first.delivery_id, first.claim_token)
    assert _state(env, first.delivery_id) == "CLAIMED"
    ack(env.deliveries, env.reviewer, second.delivery_id, second.claim_token)
    assert _state(env, first.delivery_id) == "ACKNOWLEDGED"
    assert env.row("SELECT acked_at FROM deliveries WHERE id = ?", (first.delivery_id,))["acked_at"]
    assert [e[0] for e in env.events("delivery.")] == [
        "delivery.claimed",
        "delivery.claimed",
        "delivery.acknowledged",
    ]
    env.clock.advance(timedelta(hours=1))
    assert receive(env.deliveries, env.reviewer) == []


def test_ack_is_idempotent_with_the_same_token_and_emits_one_event(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER)
    (got,) = receive(env.deliveries, env.reviewer)
    first = ack(env.deliveries, env.reviewer, got.delivery_id, got.claim_token)
    again = ack(env.deliveries, env.reviewer, got.delivery_id, got.claim_token)
    assert first.state == again.state == "ACKNOWLEDGED"
    assert len(env.events("delivery.acknowledged")) == 1
    with pytest.raises(StaleClaim):
        ack(env.deliveries, env.reviewer, got.delivery_id, "some-other-token")


def test_ack_by_a_non_recipient_is_forbidden_and_unknown_is_not_found(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER)
    (got,) = receive(env.deliveries, env.reviewer)
    for intruder in (env.engineer, env.controller, env.owner):
        with pytest.raises(Forbidden):
            ack(env.deliveries, intruder, got.delivery_id, got.claim_token)
        with pytest.raises(Forbidden):
            extend(env.deliveries, intruder, got.delivery_id, got.claim_token, 10)
    assert _state(env, got.delivery_id) == "CLAIMED"
    assert env.events("delivery.acknowledged") == []
    with pytest.raises(NotFound):
        ack(env.deliveries, env.reviewer, "no-such-delivery", "x")


def test_extend_pushes_visibility_and_is_capped_per_claim(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER)
    (got,) = receive(env.deliveries, env.reviewer, visibility_seconds=60)
    claimed_at = env.row("SELECT at FROM events WHERE type = 'delivery.claimed'")["at"]
    res = extend(env.deliveries, env.reviewer, got.delivery_id, got.claim_token, 600)
    row = env.row("SELECT visible_after, version FROM deliveries WHERE id = ?", (got.delivery_id,))
    assert row["visible_after"] == res.visible_after and res.visible_after > got.visible_after
    assert len(env.events("delivery.extended")) == 1
    env.clock.advance(timedelta(seconds=300))
    assert receive(env.deliveries, env.reviewer) == []  # still claimed: extended beyond 300 s
    # the total for one claim may not exceed 3600 s from the claim
    with pytest.raises(DomainValidationError):
        extend(env.deliveries, env.reviewer, got.delivery_id, got.claim_token, 3600)
    assert (
        env.row("SELECT visible_after FROM deliveries WHERE id = ?", (got.delivery_id,))["visible_after"]
        == res.visible_after
    )
    assert claimed_at <= res.visible_after
    for seconds in (0, -5):
        with pytest.raises(DomainValidationError):
            extend(env.deliveries, env.reviewer, got.delivery_id, got.claim_token, seconds)


def test_extend_with_a_stale_token_fails_and_a_new_claim_resets_the_cap(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER)
    (first,) = receive(env.deliveries, env.reviewer, visibility_seconds=60)
    env.clock.advance(timedelta(seconds=61))
    (second,) = receive(env.deliveries, env.reviewer, visibility_seconds=60)
    with pytest.raises(StaleClaim):
        extend(env.deliveries, env.reviewer, first.delivery_id, first.claim_token, 10)
    extend(env.deliveries, env.reviewer, second.delivery_id, second.claim_token, 3000)


def test_a2_6_dead_letter_after_max_attempts_and_controller_escalation(msg_env: MsgEnv) -> None:
    env = msg_env
    sent = env.send(env.engineer, REVIEWER)
    for attempt in range(1, 6):
        (got,) = receive(env.deliveries, env.reviewer, visibility_seconds=30)
        assert got.attempts == attempt
        env.clock.advance(timedelta(seconds=31))
    assert receive(env.deliveries, env.reviewer) == []
    row = env.row("SELECT * FROM deliveries WHERE id = ?", (sent.delivery_id,))
    assert row["state"] == "DEAD_LETTER" and row["attempts"] == 6
    dead = env.events("delivery.dead_lettered")
    assert len(dead) == 1 and dead[0][2]["delivery_id"] == sent.delivery_id
    esc = env.row("SELECT * FROM escalations WHERE cause = 'dead_letter'")
    assert esc["audience"] == "controller" and esc["state"] == "open"
    assert esc["task_id"] == env.task.id and esc["source_message_id"] == sent.message_id
    note = env.row(
        "SELECT d.recipient_node FROM deliveries d JOIN messages m ON m.id = d.message_id "
        "WHERE m.type = 'escalation' AND m.task_id = ?",
        (env.task.id,),
    )
    assert note["recipient_node"] == env.controller
    assert [e[0] for e in env.events("escalation.")] == ["escalation.raised"]
    # the controller can claim the escalation
    (esc_delivery,) = receive(env.deliveries, env.controller)
    assert esc_delivery.message["type"] == "escalation"
    # a late ack of the dead letter fails and nothing is delivered again
    with pytest.raises(StaleClaim):
        ack(env.deliveries, env.reviewer, sent.delivery_id, got.claim_token)
    env.clock.advance(timedelta(days=1))
    assert receive(env.deliveries, env.reviewer) == []
    assert env.count("escalations") == 1


def test_status_counts_per_recipient_and_state(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, REVIEWER, correlation_id="a")
    env.send(env.engineer, REVIEWER, correlation_id="b")
    env.send(env.reviewer, ENGINEER, correlation_id="a")
    (got,) = receive(env.deliveries, env.engineer)
    ack(env.deliveries, env.engineer, got.delivery_id, got.claim_token)
    receive(env.deliveries, env.reviewer, max=1)
    status = env.deliveries.status()
    assert status[(REVIEWER, "PENDING")] == 1
    assert status[(REVIEWER, "CLAIMED")] == 1
    assert status[(ENGINEER, "ACKNOWLEDGED")] == 1


@pytest.mark.slow
def test_a2_14_two_receivers_never_claim_the_same_delivery(msg_env: MsgEnv) -> None:
    env = msg_env
    total = 1000
    with env.store.write() as tx:
        task_id = env.task.id
        for i in range(total):
            mid, did = env.ids.new(), env.ids.new()
            tx.execute(
                "INSERT INTO messages "
                "(id, sender_node, type, task_id, correlation_id, expected_response, body, created_at) "
                "VALUES (?, ?, 'status_notice', ?, ?, 'none', '{}', '2026-10-26T10:00:00.000Z')",
                (mid, env.engineer, task_id, f"c{i}"),
            )
            tx.execute(
                "INSERT INTO deliveries (id, message_id, recipient_node, state, visible_after) "
                "VALUES (?, ?, ?, 'PENDING', '2026-10-26T10:00:00.000Z')",
                (did, mid, env.reviewer),
            )
    claimed: list[list[str]] = [[], [], [], []]
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(claimed))

    def worker(index: int) -> None:
        try:
            barrier.wait()
            while True:
                got = receive(env.deliveries, env.reviewer, max=7, visibility_seconds=3600)
                if not got:
                    return
                claimed[index].extend(g.delivery_id for g in got)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(claimed))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    everything = [d for part in claimed for d in part]
    assert len(everything) == total and len(set(everything)) == total
    assert env.count("deliveries", "state = 'CLAIMED' AND attempts = 1") == total
    assert env.count("events", "type = 'delivery.claimed'") == total
    env.store.close()


def test_receive_filters_revoked_task_before_limit_and_restores_access(msg_env: MsgEnv) -> None:
    env = msg_env
    blocked = env.send(env.engineer, REVIEWER, correlation_id="blocked")
    original = env.task
    env.task = env.tasks.set_participants(
        env.controller, original.id, [], original.version, idempotency_key=uuid4().hex
    )
    from trishul_agent_hub.domain.tasks import TaskFields

    other = env.tasks.create_task(
        env.controller,
        original.project_id,
        TaskFields(kind="impl", title="other", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=uuid4().hex,
    )
    other = env.tasks.transition(
        env.controller, other.id, "READY", other.version, idempotency_key=uuid4().hex
    )
    other = env.tasks.assign(
        env.controller,
        other.id,
        env.engineer,
        "codex",
        other.version,
        idempotency_key=uuid4().hex,
    )
    other = env.tasks.set_participants(
        env.controller,
        other.id,
        [env.reviewer],
        other.version,
        idempotency_key=uuid4().hex,
    )
    allowed = env.send(env.engineer, REVIEWER, correlation_id="allowed", task_id=other.id)
    (received,) = receive(env.deliveries, env.reviewer, max=1)
    assert received.delivery_id == allowed.delivery_id
    row = env.row("SELECT state, attempts, version FROM deliveries WHERE id = ?", (blocked.delivery_id,))
    assert (row["state"], row["attempts"], row["version"]) == ("PENDING", 0, 1)
    env.task = env.tasks.set_participants(
        env.controller,
        original.id,
        [env.reviewer],
        env.task.version,
        idempotency_key=uuid4().hex,
    )
    (restored,) = receive(env.deliveries, env.reviewer, max=1)
    assert restored.delivery_id == blocked.delivery_id
