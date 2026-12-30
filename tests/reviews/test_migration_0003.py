"""Migration 0003 (reviews table, PLAN 3.2)."""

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


def test_migration_0003_is_discovered_in_order() -> None:
    assert [m.name for m in discover_migrations()][:3] == ["core", "messaging_auth", "reviews"]


def test_reviews_table_shape(store: Store) -> None:
    with store.read() as rx:
        cols = {r["name"]: r for r in rx.fetchall("PRAGMA table_info(reviews)")}
        fks = {r["from"]: r["table"] for r in rx.fetchall("PRAGMA foreign_key_list(reviews)")}
        indexes = rx.fetchall("PRAGMA index_list(reviews)")
        index_cols = [[c["name"] for c in rx.fetchall(f"PRAGMA index_info({i['name']})")] for i in indexes]
    assert set(cols) == {
        "id",
        "task_id",
        "reviewer_node",
        "revision",
        "verdict",
        "summary",
        "findings",
        "created_at",
    }
    for name in ("id", "task_id", "reviewer_node", "revision", "verdict", "summary", "findings"):
        assert cols[name]["notnull"] == 1, name
    assert cols["findings"]["dflt_value"] == "'[]'"
    assert fks == {"task_id": "tasks", "reviewer_node": "nodes"}
    assert ["task_id", "revision"] in index_cols


def test_reviews_verdict_and_findings_are_constrained(store: Store) -> None:
    with store.write() as tx:
        tx.execute("INSERT INTO projects (id, name) VALUES ('p', 'p')")
        tx.execute(
            "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, status) "
            "VALUES ('t', 'p', 'k', 't', 'o', '[]', 'tier2', 'AWAITING_REVIEW')"
        )
        tx.execute("INSERT INTO nodes (id, identity, kind) VALUES ('n', 'n', 'specialist')")
        tx.execute(
            "INSERT INTO reviews (id, task_id, reviewer_node, revision, verdict, summary) "
            "VALUES ('r1', 't', 'n', 'rev1', 'approve', 's')"
        )
    with store.read() as rx:
        row = rx.fetchone("SELECT findings FROM reviews WHERE id = 'r1'")
    assert row is not None and row["findings"] == "[]"
    for verdict, findings in (("maybe", "[]"), ("approve", "not json")):
        with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
            tx.execute(
                "INSERT INTO reviews (id, task_id, reviewer_node, revision, verdict, summary, findings) "
                "VALUES ('bad', 't', 'n', 'rev1', ?, 's', ?)",
                (verdict, findings),
            )
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO reviews (id, task_id, reviewer_node, revision, verdict, summary) "
            "VALUES ('bad', 'missing-task', 'n', 'rev1', 'approve', 's')"
        )
