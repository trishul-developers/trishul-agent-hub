"""Delivery claim retry and concurrency guarantees."""

import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.errors import Forbidden, IdempotencyConflict, VersionConflict
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.store.db import Store


def test_receive_replays_snapshot_without_storing_secrets(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    seed = secrets.token_hex(32)
    first = env.deliveries.receive(env.reviewer, idempotency_key="receive-1", claim_seed=seed)
    replay = env.deliveries.receive(env.reviewer, idempotency_key="receive-1", claim_seed=seed)
    assert first == replay
    record = env.row("SELECT result FROM idempotency_records WHERE key = ?", ("receive-1",))
    assert seed not in record["result"] and first[0].claim_token not in record["result"]
    row = env.row("SELECT claim_token FROM deliveries WHERE id = ?", (first[0].delivery_id,))
    assert row["claim_token"].startswith("sha256:")
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(env.reviewer, idempotency_key="receive-1", claim_seed=secrets.token_hex(32))


def test_ack_rejects_stale_version(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    (claim,) = env.deliveries.receive(
        env.reviewer, idempotency_key="receive-2", claim_seed=secrets.token_hex(32)
    )
    with pytest.raises(VersionConflict):
        env.deliveries.ack(env.reviewer, claim.delivery_id, claim.claim_token, claim.version - 1, "ack-1")


def test_replay_refuses_revoked_access_without_writes(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    seed = secrets.token_hex(32)
    env.deliveries.receive(env.reviewer, idempotency_key="receive-revoked", claim_seed=seed)
    env.tasks.set_participants(env.controller, env.task.id, [], env.task.version, idempotency_key=uuid4().hex)
    events = env.count("events")
    with pytest.raises(Forbidden):
        env.deliveries.receive(env.reviewer, idempotency_key="receive-revoked", claim_seed=seed)
    assert env.count("events") == events


def test_legacy_reconciliation_preserves_claim_and_acknowledgement(msg_env: MsgEnv) -> None:
    env = msg_env
    sent = env.send(env.engineer, "agent.cross-reviewer.1")
    token = "legacy-claim-token"
    with env.store.write() as tx:
        tx.execute(
            "UPDATE deliveries SET state = 'CLAIMED', claim_token = ? WHERE id = ?", (token, sent.delivery_id)
        )
    env.deliveries.reconcile_claim_tokens()
    state = env.deliveries.claim_status(env.reviewer, sent.delivery_id, token)
    assert state["state"] == "CLAIMED"
    ack = env.deliveries.ack(env.reviewer, sent.delivery_id, token, state["version"], "legacy-ack")
    assert env.deliveries.ack(env.reviewer, sent.delivery_id, token, state["version"], "legacy-ack") == ack
    env.deliveries.reconcile_claim_tokens()
    assert len(env.events("delivery.claim_token_reconciled")) == 1


def test_reconciliation_failure_rolls_back_all_rows(msg_env: MsgEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    env = msg_env
    first = env.send(env.engineer, "agent.cross-reviewer.1", correlation_id="legacy-a")
    second = env.send(env.engineer, "agent.cross-reviewer.1", correlation_id="legacy-b")
    with env.store.write() as tx:
        for delivery in (first, second):
            tx.execute(
                "UPDATE deliveries SET state = 'CLAIMED', claim_token = ? WHERE id = ?",
                ("legacy-token", delivery.delivery_id),
            )
    events = env.count("events")
    original = env.deliveries._writer.events.emit
    calls = 0

    def fail_on_second(*args: object, **kwargs: object) -> str:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated crash")
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(env.deliveries._writer.events, "emit", fail_on_second)
    with pytest.raises(RuntimeError, match="simulated crash"):
        env.deliveries.reconcile_claim_tokens()
    assert env.count("events") == events
    assert all(row["claim_token"] == "legacy-token" for row in env.rows("SELECT claim_token FROM deliveries"))


def test_reconciliation_preserves_legacy_acknowledged_token(msg_env: MsgEnv) -> None:
    env = msg_env
    sent = env.send(env.engineer, "agent.cross-reviewer.1")
    token = "12345678-1234-4234-8234-123456789abc"
    with env.store.write() as tx:
        tx.execute(
            "UPDATE deliveries SET state = 'ACKNOWLEDGED', claim_token = ?, acked_at = ? WHERE id = ?",
            (token, "2026-10-26T10:00:00.000Z", sent.delivery_id),
        )
    env.deliveries.reconcile_claim_tokens()
    status = env.deliveries.claim_status(env.reviewer, sent.delivery_id, token)
    assert status["state"] == "ACKNOWLEDGED"
    result = env.deliveries.ack(env.reviewer, sent.delivery_id, token, status["version"], "legacy-ack-retry")
    assert result.state == "ACKNOWLEDGED" and result.acked_at == "2026-10-26T10:00:00.000Z"


def test_concurrent_receivers_claim_once(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")

    def receive(index: int) -> int:
        return len(
            env.deliveries.receive(
                env.reviewer, idempotency_key=f"parallel-{index}", claim_seed=secrets.token_hex(32)
            )
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(receive, range(2))) == [0, 1]
    assert len(env.events("delivery.claimed")) == 1


def test_claim_status_recovers_version_after_extend(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    (claim,) = env.deliveries.receive(
        env.reviewer, idempotency_key="recover", claim_seed=secrets.token_hex(32)
    )
    extended = env.deliveries.extend(
        env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "ext"
    )
    status = env.deliveries.claim_status(env.reviewer, claim.delivery_id, claim.claim_token)
    assert status == {
        "version": extended.version,
        "state": "CLAIMED",
        "visible_after": extended.visible_after,
    }
    assert (
        env.deliveries.ack(env.reviewer, claim.delivery_id, claim.claim_token, status["version"], "ack").state
        == "ACKNOWLEDGED"
    )


def test_extend_and_ack_replay_and_conflict(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    (claim,) = env.deliveries.receive(
        env.reviewer, idempotency_key="replay", claim_seed=secrets.token_hex(32)
    )
    extended = env.deliveries.extend(
        env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "e"
    )
    assert (
        env.deliveries.extend(env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "e")
        == extended
    )
    with pytest.raises(IdempotencyConflict):
        env.deliveries.extend(env.reviewer, claim.delivery_id, claim.claim_token, 11, claim.version, "e")
    ack = env.deliveries.ack(env.reviewer, claim.delivery_id, claim.claim_token, extended.version, "a")
    assert (
        env.deliveries.ack(env.reviewer, claim.delivery_id, claim.claim_token, extended.version, "a") == ack
    )
    assert (
        env.deliveries.extend(env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "e")
        == extended
    )


def test_receive_replay_survives_restart_and_returns_original_snapshot(
    msg_env: MsgEnv, tmp_path: Path
) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    seed = secrets.token_hex(32)
    (original,) = env.deliveries.receive(env.reviewer, idempotency_key="restart-replay", claim_seed=seed)
    env.clock.advance(timedelta(seconds=301))
    reopened = Store(tmp_path / "hub.db")
    try:
        service = DeliveryService(reopened, env.clock, env.ids)
        assert service.receive(env.reviewer, idempotency_key="restart-replay", claim_seed=seed) == [original]
        assert len(env.events("delivery.claimed")) == 1
    finally:
        reopened.close()


def test_two_extensions_from_one_version_allow_only_one_change(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    (claim,) = env.deliveries.receive(
        env.reviewer, idempotency_key="two-extensions", claim_seed=secrets.token_hex(32)
    )
    env.deliveries.extend(env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "first")
    with pytest.raises(VersionConflict):
        env.deliveries.extend(env.reviewer, claim.delivery_id, claim.claim_token, 10, claim.version, "second")
    assert len(env.events("delivery.extended")) == 1
