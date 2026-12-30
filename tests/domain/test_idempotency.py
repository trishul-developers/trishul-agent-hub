"""H1.06 idempotency service (the service-level half of A1.3)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.domain.idempotency import request_sha256, run_idempotent
from trishul_agent_hub.errors import IdempotencyConflict
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store, Tx
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)

Env = tuple[Store, FakeClock, str, str]


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    clock = FakeClock(START, timedelta(seconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    with store.read() as rx:
        owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
        policy = rx.fetchone("SELECT id FROM nodes WHERE identity = 'policy'")
    assert owner is not None and policy is not None
    yield store, clock, owner["id"], policy["id"]
    store.close()


def test_hash_is_canonical() -> None:
    a = request_sha256({"b": 1, "a": {"y": [1, 2], "x": None}})
    b = request_sha256({"a": {"x": None, "y": [1, 2]}, "b": 1})
    assert a == b
    assert request_sha256({"a": 1}) != request_sha256({"a": 2})
    assert request_sha256({"a": 1}) != request_sha256({"a": "1"})
    assert len(a) == 64


def test_same_key_same_request_returns_stored_result_without_calling_fn(env: Env) -> None:
    store, clock, owner, _ = env
    calls: list[int] = []

    def fn(tx: Tx) -> dict[str, Any]:
        calls.append(1)
        return {"n": len(calls)}

    for _ in range(3):
        with store.write() as tx:
            result = run_idempotent(tx, clock, owner, "op", "k1", {"x": 1}, fn)
        assert result == {"n": 1}
    assert calls == [1]
    with store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS c FROM idempotency_records")
    assert row is not None and row["c"] == 1


def test_same_key_different_request_conflicts(env: Env) -> None:
    store, clock, owner, _ = env
    with store.write() as tx:
        run_idempotent(tx, clock, owner, "op", "k1", {"x": 1}, lambda _tx: {"ok": True})
    with pytest.raises(IdempotencyConflict) as exc, store.write() as tx:
        run_idempotent(tx, clock, owner, "op", "k1", {"x": 2}, lambda _tx: {"ok": False})
    assert exc.value.key == "k1" and exc.value.operation == "op"


def test_scope_is_caller_operation_and_key(env: Env) -> None:
    store, clock, owner, policy = env
    with store.write() as tx:
        a = run_idempotent(tx, clock, owner, "op", "k", {"x": 1}, lambda _tx: {"who": "owner"})
        b = run_idempotent(tx, clock, policy, "op", "k", {"x": 1}, lambda _tx: {"who": "policy"})
        c = run_idempotent(tx, clock, owner, "op2", "k", {"x": 1}, lambda _tx: {"who": "op2"})
        d = run_idempotent(tx, clock, owner, "op", "k2", {"x": 1}, lambda _tx: {"who": "k2"})
    assert [a, b, c, d] == [{"who": "owner"}, {"who": "policy"}, {"who": "op2"}, {"who": "k2"}]


def test_failed_fn_stores_nothing_and_key_stays_usable(env: Env) -> None:
    store, clock, owner, _ = env

    def boom(_tx: Tx) -> dict[str, Any]:
        raise RuntimeError("fail")

    with pytest.raises(RuntimeError), store.write() as tx:
        run_idempotent(tx, clock, owner, "op", "k", {"x": 1}, boom)
    with store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS c FROM idempotency_records")
    assert row is not None and row["c"] == 0
    with store.write() as tx:
        assert run_idempotent(tx, clock, owner, "op", "k", {"x": 2}, lambda _tx: {"ok": 1}) == {"ok": 1}


def test_record_rolls_back_with_transaction(env: Env) -> None:
    store, clock, owner, _ = env
    with pytest.raises(RuntimeError), store.write() as tx:
        run_idempotent(tx, clock, owner, "op", "k", {"x": 1}, lambda _tx: {"ok": 1})
        raise RuntimeError("after")
    with store.write() as tx:
        assert run_idempotent(tx, clock, owner, "op", "k", {"x": 2}, lambda _tx: {"ok": 2}) == {"ok": 2}


def test_stored_row_has_hash_result_and_timestamp(env: Env) -> None:
    store, clock, owner, _ = env
    with store.write() as tx:
        run_idempotent(tx, clock, owner, "op", "k", {"x": 1}, lambda _tx: {"r": [1, 2]})
    with store.read() as rx:
        row = rx.fetchone("SELECT * FROM idempotency_records")
    assert row is not None
    assert row["request_sha256"] == request_sha256({"x": 1})
    assert row["result"] == '{"r":[1,2]}'
    assert row["caller_node"] == owner and row["operation"] == "op" and row["key"] == "k"
    assert row["at"].endswith("Z")
