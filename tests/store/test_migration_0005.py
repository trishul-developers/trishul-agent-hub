"""Migrations 0005 and 0006 (PLAN_V2 sections 5.1, 5.2 and 7; R-P6a-7) on a populated v4 database."""

import shutil
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import trishul_agent_hub.store as store_package
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

REAL_MIGRATIONS = Path(store_package.__file__).parent / "migrations"
STAMP = "2026-10-26T10:00:00.000Z"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 10, 26, tzinfo=UTC))


def _up_to_4(tmp_path: Path) -> Path:
    directory = tmp_path / "upto_0004"
    directory.mkdir()
    for path in sorted(REAL_MIGRATIONS.glob("*.sql")):
        if int(path.name[:4]) <= 4:
            shutil.copy(path, directory / path.name)
    return directory


def _scalar(store: Store, sql: str, params: tuple[object, ...] = ()) -> object:
    with store.read() as rx:
        row = rx.fetchone(sql, params)
    assert row is not None
    return row[0]


def _populated_v4(tmp_path: Path, clock: FakeClock) -> tuple[Store, IdFactory, dict[str, str]]:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock, migrations_dir=_up_to_4(tmp_path))
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))
    gateway, project, task, message, delivery, escalation = (ids.new() for _ in range(6))
    with store.write() as tx:
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, status, created_at, token_sha256, token_issued_at) "
            "VALUES (?, 'gateway.unity', 'gateway', 'active', ?, 'abc', ?)",
            (gateway, STAMP, STAMP),
        )
        tx.execute("INSERT INTO projects (id, name, created_at) VALUES (?, 'p', ?)", (project, STAMP))
        tx.execute(
            "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, owner_node, "
            "status, created_at, updated_at) VALUES (?, ?, 'implement', 't', 'o', '[]', 'tier1', ?, "
            "'CREATED', ?, ?)",
            (task, project, owner, STAMP, STAMP),
        )
        tx.execute(
            "INSERT INTO messages (id, sender_node, type, task_id, correlation_id, expected_response, body, "
            "created_at) VALUES (?, ?, 'status_notice', ?, 'c1', 'none', '{\"k\": 1}', ?)",
            (message, owner, task, STAMP),
        )
        tx.execute(
            "INSERT INTO deliveries (id, message_id, recipient_node, state, visible_after, attempts) "
            "VALUES (?, ?, ?, 'PENDING', ?, 2)",
            (delivery, message, owner, STAMP),
        )
        tx.execute(
            "INSERT INTO escalations (id, task_id, raised_by, audience, cause, question, options, "
            "source_message_id, state, version, created_at) VALUES (?, ?, ?, 'owner', 'explicit', 'q', '[]', "
            "?, 'open', 1, ?)",
            (escalation, task, owner, message, STAMP),
        )
    return (
        store,
        ids,
        {"message": message, "delivery": delivery, "escalation": escalation, "gateway": gateway},
    )


def test_0005_keeps_messages_and_every_reference_to_them(tmp_path: Path, clock: FakeClock) -> None:
    store, ids, rows = _populated_v4(tmp_path, clock)

    report = migrate(store, ids, clock)

    assert report.schema_version == 9
    with store.read() as rx:
        message = rx.fetchone("SELECT * FROM messages WHERE id = ?", (rows["message"],))
        delivery = rx.fetchone("SELECT * FROM deliveries WHERE id = ?", (rows["delivery"],))
        escalation = rx.fetchone("SELECT * FROM escalations WHERE id = ?", (rows["escalation"],))
        violations = rx.fetchall("PRAGMA foreign_key_check")
    assert message is not None and message["body"] == '{"k": 1}' and message["correlation_id"] == "c1"
    assert delivery is not None and delivery["message_id"] == rows["message"] and delivery["attempts"] == 2
    assert delivery["claimed_by_run"] is None
    assert escalation is not None and escalation["source_message_id"] == rows["message"]
    assert violations == []


def test_0005_makes_messages_task_optional(tmp_path: Path, clock: FakeClock) -> None:
    store, ids, _ = _populated_v4(tmp_path, clock)
    migrate(store, ids, clock)
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))

    with store.write() as tx:
        tx.execute(
            "INSERT INTO messages (id, sender_node, type, task_id, correlation_id, expected_response, body, "
            "created_at) VALUES (?, ?, 'escalation', NULL, 'c2', 'none', '{}', ?)",
            (ids.new(), owner, STAMP),
        )

    assert _scalar(store, "SELECT COUNT(*) FROM messages WHERE task_id IS NULL") == 1


def test_0005_retires_an_unused_gateway_node(tmp_path: Path, clock: FakeClock) -> None:
    store, ids, rows = _populated_v4(tmp_path, clock)

    migrate(store, ids, clock)

    with store.read() as rx:
        node = rx.fetchone("SELECT * FROM nodes WHERE id = ?", (rows["gateway"],))
    assert node is not None
    assert node["status"] == "retired" and node["token_sha256"] is None and node["revoked_at"] == STAMP


def test_0005_leaves_a_gateway_that_has_acted_untouched(tmp_path: Path, clock: FakeClock) -> None:
    store, ids, rows = _populated_v4(tmp_path, clock)
    with store.write() as tx:
        tx.execute(
            "INSERT INTO events (id, entity, entity_id, type, actor_node, details, at) "
            "VALUES (?, 'task', 'x', 'task.created', ?, '{}', ?)",
            (ids.new(), rows["gateway"], STAMP),
        )

    migrate(store, ids, clock)

    with store.read() as rx:
        node = rx.fetchone("SELECT * FROM nodes WHERE id = ?", (rows["gateway"],))
    assert node is not None and node["status"] == "active" and node["token_sha256"] == "abc"


def test_0006_constraints_hold_one_active_run_per_agent_and_unique_token(
    tmp_path: Path, clock: FakeClock
) -> None:
    store, ids, _ = _populated_v4(tmp_path, clock)
    migrate(store, ids, clock)
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))
    agent, session, runtime = ids.new(), ids.new(), ids.new()
    with store.write() as tx:
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, status, created_at) "
            "VALUES (?, 'runner.x', 'runtime', 'active', ?)",
            (runtime, STAMP),
        )
        tx.execute(
            "INSERT INTO nodes (id, identity, kind, provider, role, status, created_at) "
            "VALUES (?, 'agent.x', 'specialist', 'codex', 'core-engineer', 'active', ?)",
            (agent, STAMP),
        )
        tx.execute(
            "INSERT INTO runners (node_id, path_flavor, workdir_roots, last_seen_at, version) "
            "VALUES (?, 'posix', '[\"/w\"]', ?, 1)",
            (runtime, STAMP),
        )
        tx.execute(
            "INSERT INTO agents (node_id, profile, mode, runner_node, workdir, workdir_key, status, version, "
            "created_by, created_at, updated_at) VALUES (?, 'p', 'headless', ?, '/w/x', '/w/x', 'active', 1, "
            "?, ?, ?)",
            (agent, runtime, owner, STAMP, STAMP),
        )
        tx.execute(
            "INSERT INTO sessions (id, agent_node, state, run_count, version, created_at) "
            "VALUES (?, ?, 'idle', 0, 1, ?)",
            (session, agent, STAMP),
        )

    def insert_run(state: str, digest: str) -> None:
        with store.write() as tx:
            tx.execute(
                "INSERT INTO runs (id, agent_node, session_id, runner_node, provider, profile, state, "
                "token_sha256, expires_at, started_at, detail) "
                "VALUES (?, ?, ?, ?, 'codex', 'p', ?, ?, ?, ?, '{}')",
                (ids.new(), agent, session, runtime, state, digest, STAMP, STAMP),
            )

    insert_run("starting", "d1")
    with pytest.raises(sqlite3.IntegrityError):
        insert_run("running", "d2")
    insert_run("succeeded", "d3")
    with pytest.raises(sqlite3.IntegrityError):
        insert_run("succeeded", "d3")
    with pytest.raises(sqlite3.IntegrityError):
        insert_run("bogus", "d4")
