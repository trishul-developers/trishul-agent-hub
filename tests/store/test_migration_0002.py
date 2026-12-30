"""Migration 0002 (messaging and auth schema, H2 section 3)."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import discover_migrations, migrate


@pytest.fixture
def store(tmp_path: Path) -> Store:
    clock = FakeClock(datetime(2026, 10, 26, tzinfo=UTC))
    s = Store(tmp_path / "hub.db")
    migrate(s, IdFactory(clock), clock)
    return s


def columns(store: Store, table: str) -> dict[str, sqlite3.Row]:
    with store.read() as rx:
        return {r["name"]: r for r in rx.fetchall(f"PRAGMA table_info({table})")}


def test_migration_0002_is_discovered_in_order() -> None:
    assert [m.name for m in discover_migrations()][:2] == ["core", "messaging_auth"]


def test_nodes_gain_token_columns(store: Store) -> None:
    cols = columns(store, "nodes")
    for name in ("token_sha256", "token_issued_at", "revoked_at"):
        assert name in cols and cols[name]["notnull"] == 0
    with store.read() as rx:
        idx = [r for r in rx.fetchall("PRAGMA index_list(nodes)") if r["unique"]]
        unique_cols = {rx.fetchone(f"PRAGMA index_info({i['name']})")["name"] for i in idx}  # type: ignore[index]
    assert "token_sha256" in unique_cols


def test_message_delivery_escalation_tables(store: Store) -> None:
    assert set(columns(store, "messages")) == {
        "id",
        "sender_node",
        "type",
        "task_id",
        "correlation_id",
        "revision",
        "expected_response",
        "respond_by",
        "body",
        "converted_from",
        "reply_to",  # added by 0007_messenger (M1)
        "created_at",
    }
    assert set(columns(store, "deliveries")) == {
        "id",
        "message_id",
        "recipient_node",
        "state",
        "claim_token",
        "visible_after",
        "attempts",
        "acked_at",
        "version",
        "claimed_by_run",  # added by 0006_runs (PLAN_V2 section 5.1)
    }
    assert set(columns(store, "escalations")) == {
        "id",
        "task_id",
        "raised_by",
        "audience",
        "cause",
        "question",
        "options",
        "recommendation",
        "source_message_id",
        "state",
        "resolution",
        "resolved_by",
        "resolved_at",
        "version",
        "created_at",
    }


def test_check_constraints(store: Store) -> None:
    with store.read() as rx:
        owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
    assert owner is not None
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO messages (id, sender_node, type, task_id, correlation_id, expected_response, body) "
            "VALUES ('m', ?, 't', 'missing', 'c', 'bogus', '{}')",
            (owner["id"],),
        )
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO deliveries (id, message_id, recipient_node, state, visible_after) "
            "VALUES ('d', 'm', ?, 'WHATEVER', 'x')",
            (owner["id"],),
        )
