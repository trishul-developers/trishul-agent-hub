"""Migration 0007 (the messenger schema, messenger.md section 12) on a populated P6g-era database."""

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import trishul_agent_hub.store as store_package
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.platform import normalise_path
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

REAL_MIGRATIONS = Path(store_package.__file__).parent / "migrations"
STAMP = "2026-10-26T10:00:00.000Z"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 11, 3, tzinfo=UTC))


def _up_to_6(tmp_path: Path) -> Path:
    directory = tmp_path / "upto_0006"
    directory.mkdir()
    for path in sorted(REAL_MIGRATIONS.glob("*.sql")):
        if int(path.name[:4]) <= 6:
            shutil.copy(path, directory / path.name)
    return directory


def _populated_v6(tmp_path: Path, clock: FakeClock) -> tuple[Store, IdFactory, dict[str, str]]:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock, migrations_dir=_up_to_6(tmp_path))
    repo = tmp_path / "Repo"
    repo.mkdir()
    project, engineer, message, delivery = (ids.new() for _ in range(4))
    with store.write() as tx:
        tx.execute(
            "INSERT INTO projects (id, name, repo_path, created_at) VALUES (?, 'old-project', ?, ?)",
            (project, str(repo), STAMP),
        )
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, provider, role, status, created_at) "
            "VALUES (?, 'agent.core-engineer.1', 'specialist', 'codex', 'core-engineer', 'active', ?)",
            (engineer, STAMP),
        )
        owner = tx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
        assert owner is not None
        tx.execute(
            "INSERT INTO messages (id, sender_node, type, task_id, correlation_id, expected_response, body, "
            "created_at) VALUES (?, ?, 'status_notice', NULL, 'c1', 'none', '{}', ?)",
            (message, owner["id"], STAMP),
        )
        tx.execute(
            "INSERT INTO deliveries (id, message_id, recipient_node, state, visible_after, attempts) "
            "VALUES (?, ?, ?, 'PENDING', ?, 0)",
            (delivery, message, engineer, STAMP),
        )
    return store, ids, {"project": project, "engineer": engineer, "message": message, "repo": str(repo)}


def _columns(store: Store, table: str) -> set[str]:
    with store.read() as rx:
        return {r["name"] for r in rx.fetchall(f"PRAGMA table_info({table})")}


def test_0007_upgrades_a_p6g_database_and_backfills_roots_and_nodes(tmp_path: Path, clock: FakeClock) -> None:
    store, ids, rows = _populated_v6(tmp_path, clock)
    before = {"messages": _columns(store, "messages"), "nodes": _columns(store, "nodes")}
    assert "reply_to" not in before["messages"] and "project_id" not in before["nodes"]

    report = migrate(store, ids, clock, backup_dir=tmp_path / "backups")

    assert report.schema_version == 9
    assert len(list((tmp_path / "backups").iterdir())) == 1  # D17: the pre-upgrade backup
    with store.read() as rx:
        project = rx.fetchone("SELECT * FROM projects WHERE id = ?", (rows["project"],))
        engineer = rx.fetchone("SELECT * FROM nodes WHERE id = ?", (rows["engineer"],))
        builtins = rx.fetchall(
            "SELECT identity, project_id, name FROM nodes WHERE kind IN ('owner', 'policy')"
        )
        delivery = rx.fetchone("SELECT state FROM deliveries WHERE message_id = ?", (rows["message"],))
        tables = {r["name"] for r in rx.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert project["root"] == normalise_path(rows["repo"])
    assert engineer["project_id"] == rows["project"] and engineer["name"] == "agent.core-engineer.1"
    assert builtins and all(b["project_id"] is None and b["name"] is None for b in builtins)
    assert delivery["state"] == "PENDING"  # nothing in flight is lost
    assert {"roles", "app_credentials", "session_bindings"} <= tables
    assert "reply_to" in _columns(store, "messages")
    assert {"approval", "max_turn_minutes", "session_policy"} <= _columns(store, "agents")
    # the (project, name) pair is unique
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, status, created_at, project_id, name) "
            "VALUES (?, 'dup', 'specialist', 'active', ?, ?, 'agent.core-engineer.1')",
            (ids.new(), STAMP, rows["project"]),
        )
    store.close()


def test_0007_on_a_database_without_projects_changes_no_node(tmp_path: Path, clock: FakeClock) -> None:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock, migrations_dir=_up_to_6(tmp_path))
    with store.write() as tx:
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, status, created_at) "
            "VALUES (?, 'agent.x', 'specialist', 'active', ?)",
            (ids.new(), STAMP),
        )

    migrate(store, ids, clock)

    with store.read() as rx:
        node = rx.fetchone("SELECT project_id, name FROM nodes WHERE identity = 'agent.x'")
    assert node is not None and node["project_id"] is None and node["name"] is None
    store.close()


def test_two_projects_with_the_same_repo_path_get_one_root(tmp_path: Path, clock: FakeClock) -> None:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock, migrations_dir=_up_to_6(tmp_path))
    (tmp_path / "r").mkdir()
    with store.write() as tx:
        for name in ("p1", "p2"):
            tx.execute(
                "INSERT INTO projects (id, name, repo_path, created_at) VALUES (?, ?, ?, ?)",
                (ids.new(), name, str(tmp_path / "r"), STAMP),
            )

    migrate(store, ids, clock)

    with store.read() as rx:
        roots = [r["root"] for r in rx.fetchall("SELECT root FROM projects ORDER BY name")]
    assert roots == [normalise_path(str(tmp_path / "r")), None]
    store.close()
