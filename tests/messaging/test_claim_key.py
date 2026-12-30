"""P6f: hub-derived claim tokens (v2), the claim key file, and the v1 seed path (PLAN_V2 5.2)."""

import logging
import os
import secrets
import stat
import subprocess
from pathlib import Path

import pytest

from tests.delivery_helpers import ack
from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.auth.claim_key import CLAIM_KEY_FILENAME, load_or_create_claim_key
from trishul_agent_hub.auth.permissions import ActingNode
from trishul_agent_hub.errors import ClaimKeyError, IdempotencyConflict
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.store.db import Store


def test_receive_without_seed_returns_tokens_that_ack(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    (claim,) = env.deliveries.receive(env.reviewer, idempotency_key="v2-ack")
    assert len(claim.claim_token) == 64
    assert ack(env.deliveries, env.reviewer, claim.delivery_id, claim.claim_token).state == "ACKNOWLEDGED"


def test_replay_without_seed_survives_restart_with_same_key_file(msg_env: MsgEnv, tmp_path: Path) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    key = load_or_create_claim_key(tmp_path)
    service = DeliveryService(env.store, env.clock, env.ids, claim_key=key)
    (first,) = service.receive(env.reviewer, idempotency_key="v2-restart")
    reopened = Store(tmp_path / "hub.db")
    try:
        rebuilt = DeliveryService(reopened, env.clock, env.ids, claim_key=load_or_create_claim_key(tmp_path))
        assert rebuilt.receive(env.reviewer, idempotency_key="v2-restart") == [first]
        assert ack(rebuilt, env.reviewer, first.delivery_id, first.claim_token).state == "ACKNOWLEDGED"
    finally:
        reopened.close()


def test_same_key_under_two_runs_is_an_idempotency_conflict(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    env.deliveries.receive(ActingNode(env.reviewer, "run-a"), idempotency_key="v2-runs")
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(ActingNode(env.reviewer, "run-b"), idempotency_key="v2-runs")


def test_same_run_replaying_a_key_gets_deliveries_whose_tokens_ack(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    run = ActingNode(env.reviewer, "run-a")
    (first,) = env.deliveries.receive(run, idempotency_key="v2-same-run")
    (replayed,) = env.deliveries.receive(run, idempotency_key="v2-same-run")
    assert replayed == first
    assert ack(env.deliveries, run, replayed.delivery_id, replayed.claim_token).state == "ACKNOWLEDGED"


def test_node_token_and_run_token_with_the_same_key_conflict(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    env.deliveries.receive(env.reviewer, idempotency_key="v2-node-first")
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(ActingNode(env.reviewer, "run-a"), idempotency_key="v2-node-first")
    env.deliveries.receive(ActingNode(env.reviewer, "run-a"), idempotency_key="v2-run-first")
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(env.reviewer, idempotency_key="v2-run-first")


def test_v1_seed_path_still_works_and_stored_v1_record_replays(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    seed = secrets.token_hex(32)
    (first,) = env.deliveries.receive(env.reviewer, idempotency_key="v1-path", claim_seed=seed)
    stored = env.row("SELECT request_sha256 FROM idempotency_records WHERE key = ?", ("v1-path",))
    assert env.deliveries.receive(env.reviewer, idempotency_key="v1-path", claim_seed=seed) == [first]
    # a service that holds no claim key at all (the old shape) replays the same v1 record
    legacy = DeliveryService(env.store, env.clock, env.ids)
    assert legacy.receive(env.reviewer, idempotency_key="v1-path", claim_seed=seed) == [first]
    assert env.row("SELECT request_sha256 FROM idempotency_records WHERE key = ?", ("v1-path",)) == stored
    assert ack(env.deliveries, env.reviewer, first.delivery_id, first.claim_token).state == "ACKNOWLEDGED"


def test_switching_between_seed_and_no_seed_is_an_idempotency_conflict(msg_env: MsgEnv) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    env.deliveries.receive(env.reviewer, idempotency_key="seed-then-none", claim_seed=secrets.token_hex(32))
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(env.reviewer, idempotency_key="seed-then-none")
    env.deliveries.receive(env.reviewer, idempotency_key="none-then-seed")
    with pytest.raises(IdempotencyConflict):
        env.deliveries.receive(
            env.reviewer, idempotency_key="none-then-seed", claim_seed=secrets.token_hex(32)
        )


def test_claim_key_file_created_private_reused_and_wrong_length_refused(tmp_path: Path) -> None:
    path = tmp_path / CLAIM_KEY_FILENAME
    assert not path.exists()
    key = load_or_create_claim_key(tmp_path)
    assert len(key) == 32 and path.read_bytes() == key
    if os.name == "nt":
        acl = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True).stdout
        assert "(F)" in acl and "(I)" not in acl
    else:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert load_or_create_claim_key(tmp_path) == key
    assert [p.name for p in tmp_path.iterdir()] == [CLAIM_KEY_FILENAME]  # no temp file left behind
    for bad in (b"", key[:31], key + b"x"):
        path.write_bytes(bad)
        with pytest.raises(ClaimKeyError):
            load_or_create_claim_key(tmp_path)
        assert path.read_bytes() == bad  # never silently regenerated


def test_key_bytes_never_reach_logs_events_or_records(
    msg_env: MsgEnv, tmp_path: Path, caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str]
) -> None:
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1")
    key = load_or_create_claim_key(tmp_path)
    service = DeliveryService(env.store, env.clock, env.ids, claim_key=key)
    with caplog.at_level(logging.DEBUG):
        (claim,) = service.receive(env.reviewer, idempotency_key="v2-secrecy")
    out = capfd.readouterr()
    haystacks = [caplog.text, out.out, out.err]
    haystacks += [str(e) for e in env.events()]
    haystacks += [r["result"] for r in env.rows("SELECT result FROM idempotency_records")]
    haystacks += [r["claim_token"] or "" for r in env.rows("SELECT claim_token FROM deliveries")]
    for text in haystacks:
        assert key.hex() not in text and repr(key) not in text
        assert claim.claim_token not in text
