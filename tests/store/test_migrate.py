"""Tests for the migration runner, 0001_core.sql and built-in node seeding (H1.02)."""

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from trishul_agent_hub.clock import FakeClock, format_ts
from trishul_agent_hub.errors import (
    MigrationDiscoveryError,
    MigrationFailedError,
    MigrationIntegrityError,
    SchemaTooNewError,
)
from trishul_agent_hub.store import migrate as migrate_mod
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import discover_migrations, migrate, schema_status

START = datetime(2026, 10, 26, 10, 0, tzinfo=UTC)


class SeqIds:
    """Deterministic IdFactory stand-in: id-1, id-2, ..."""

    def __init__(self) -> None:
        self.n = 0

    def new(self) -> str:
        self.n += 1
        return f"id-{self.n}"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START, timedelta(seconds=1))


@pytest.fixture
def ids() -> Any:
    return SeqIds()


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "hub.db")
    yield s  # type: ignore[misc]
    s.close()


@pytest.fixture
def migrated(store: Store, ids: Any, clock: FakeClock) -> Store:
    migrate(store, ids, clock)
    return store


def _real_sql_bytes() -> bytes:
    return resources.files("trishul_agent_hub.store").joinpath("migrations", "0001_core.sql").read_bytes()


def _write_set(directory: Path, files: dict[str, str]) -> Path:
    directory.mkdir(exist_ok=True)
    for name, text in files.items():
        (directory / name).write_bytes(text.encode("utf-8"))
    return directory


def _only_0001(tmp_path: Path) -> Path:
    """A migrations directory holding just the real 0001 file (0002 is tested on its own)."""
    return _write_set(tmp_path / "real0001", {"0001_core.sql": _real_sql_bytes().decode("utf-8")})


def _count(store: Store, table: str) -> int:
    with store.read() as rx:
        row = rx.fetchone(f"SELECT COUNT(*) FROM {table}")
    assert row is not None
    return int(row[0])


def _tables(store: Store) -> set[str]:
    with store.read() as rx:
        rows = rx.fetchall("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    return {r["name"] for r in rows}


# (name, type, notnull, default, pk position)
Col = tuple[str, str, int, str | None, int]

EXPECTED: dict[str, list[Col]] = {
    "schema_migrations": [
        ("version", "INTEGER", 0, None, 1),
        ("name", "TEXT", 1, None, 0),
        ("sha256", "TEXT", 1, None, 0),
        ("applied_at", "TEXT", 1, None, 0),
    ],
    "projects": [
        ("id", "TEXT", 1, None, 1),
        ("name", "TEXT", 1, None, 0),
        ("repo_path", "TEXT", 0, None, 0),
        ("base_branch", "TEXT", 0, None, 0),
        ("config_hash", "TEXT", 0, None, 0),
        ("active", "INTEGER", 1, "1", 0),
        ("created_at", "TEXT", 0, None, 0),
    ],
    "nodes": [
        ("id", "TEXT", 1, None, 1),
        ("identity", "TEXT", 1, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("provider", "TEXT", 0, None, 0),
        ("role", "TEXT", 0, None, 0),
        ("status", "TEXT", 1, "'active'", 0),
        ("created_at", "TEXT", 0, None, 0),
    ],
    "tasks": [
        ("id", "TEXT", 1, None, 1),
        ("project_id", "TEXT", 1, None, 0),
        ("parent_id", "TEXT", 0, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("title", "TEXT", 1, None, 0),
        ("objective", "TEXT", 1, None, 0),
        ("acceptance", "TEXT", 1, None, 0),
        ("risk_tier", "TEXT", 1, None, 0),
        ("owner_node", "TEXT", 0, None, 0),
        ("owner_provider", "TEXT", 0, None, 0),
        ("status", "TEXT", 1, None, 0),
        ("blocked_from", "TEXT", 0, None, 0),
        ("status_reason", "TEXT", 0, None, 0),
        ("priority", "INTEGER", 1, "100", 0),
        ("base_revision", "TEXT", 0, None, 0),
        ("branch", "TEXT", 0, None, 0),
        ("worktree", "TEXT", 0, None, 0),
        ("portable", "INTEGER", 1, "0", 0),
        ("attempt_limit", "INTEGER", 1, "2", 0),
        ("participants", "TEXT", 1, "'[]'", 0),
        ("version", "INTEGER", 1, "1", 0),
        ("created_at", "TEXT", 0, None, 0),
        ("updated_at", "TEXT", 0, None, 0),
    ],
    "task_dependencies": [
        ("task_id", "TEXT", 1, None, 1),
        ("prerequisite_id", "TEXT", 1, None, 2),
    ],
    "task_attempts": [
        ("id", "TEXT", 1, None, 1),
        ("task_id", "TEXT", 1, None, 0),
        ("n", "INTEGER", 1, None, 0),
        ("session_id", "TEXT", 0, None, 0),
        ("candidate_revision", "TEXT", 0, None, 0),
        ("outcome", "TEXT", 0, None, 0),
        ("failure_reason", "TEXT", 0, None, 0),
        ("started_at", "TEXT", 0, None, 0),
        ("ended_at", "TEXT", 0, None, 0),
    ],
    "gates": [
        ("id", "TEXT", 1, None, 1),
        ("task_id", "TEXT", 1, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("spec", "TEXT", 1, None, 0),
        ("state", "TEXT", 1, "'pending'", 0),
        ("bound_revision", "TEXT", 0, None, 0),
        ("version", "INTEGER", 1, "1", 0),
    ],
    "artifacts": [
        ("id", "TEXT", 1, None, 1),
        ("task_id", "TEXT", 0, None, 0),
        ("attempt_id", "TEXT", 0, None, 0),
        ("kind", "TEXT", 1, None, 0),
        ("sha256", "TEXT", 1, None, 0),
        ("size", "INTEGER", 1, None, 0),
        ("revision", "TEXT", 0, None, 0),
        ("meta", "TEXT", 1, "'{}'", 0),
        ("created_by", "TEXT", 1, None, 0),
        ("created_at", "TEXT", 0, None, 0),
    ],
    "events": [
        ("seq", "INTEGER", 0, None, 1),
        ("id", "TEXT", 0, None, 0),
        ("entity", "TEXT", 0, None, 0),
        ("entity_id", "TEXT", 0, None, 0),
        ("type", "TEXT", 0, None, 0),
        ("actor_node", "TEXT", 1, None, 0),
        ("at", "TEXT", 0, None, 0),
        ("details", "TEXT", 0, None, 0),
    ],
    "idempotency_records": [
        ("caller_node", "TEXT", 1, None, 1),
        ("operation", "TEXT", 1, None, 2),
        ("key", "TEXT", 1, None, 3),
        ("request_sha256", "TEXT", 1, None, 0),
        ("result", "TEXT", 1, None, 0),
        ("at", "TEXT", 0, None, 0),
    ],
}

# table -> list of (columns, unique) for explicitly created/auto indexes we care about
EXPECTED_FKS: dict[str, set[tuple[str, str]]] = {
    "tasks": {("project_id", "projects"), ("parent_id", "tasks"), ("owner_node", "nodes")},
    "task_dependencies": {("task_id", "tasks"), ("prerequisite_id", "tasks")},
    "task_attempts": {("task_id", "tasks")},
    "gates": {("task_id", "tasks")},
    "artifacts": {("task_id", "tasks"), ("attempt_id", "task_attempts"), ("created_by", "nodes")},
    "events": {("actor_node", "nodes")},
    "idempotency_records": {("caller_node", "nodes")},
}


def test_fresh_db_applies_0001(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    report = migrate(store, ids, clock, migrations_dir=_only_0001(tmp_path))
    assert report.applied == (1,)
    assert report.already_applied == ()
    assert report.schema_version == 1

    assert _tables(store) == set(EXPECTED)
    with store.read() as rx:
        for table, expected in EXPECTED.items():
            info = rx.fetchall(f"PRAGMA table_info({table})")
            actual = [(r["name"], r["type"], r["notnull"], r["dflt_value"], r["pk"]) for r in info]
            assert actual == expected, table
        for table, fks in EXPECTED_FKS.items():
            actual_fks = {(r["from"], r["table"]) for r in rx.fetchall(f"PRAGMA foreign_key_list({table})")}
            assert actual_fks == fks, table
        assert {r["name"] for r in rx.fetchall("PRAGMA index_list(artifacts)") if r["origin"] == "c"} == {
            "idx_artifacts_sha256"
        }
        art_idx = rx.fetchall("PRAGMA index_info(idx_artifacts_sha256)")
        assert [r["name"] for r in art_idx] == ["sha256"]
        ev_idx = rx.fetchall("PRAGMA index_info(idx_events_entity)")
        assert [r["name"] for r in ev_idx] == ["entity", "entity_id", "seq"]
        seqs = rx.fetchone("SELECT sql FROM sqlite_master WHERE name='events'")
        assert seqs is not None and "AUTOINCREMENT" in seqs["sql"]
        rows = rx.fetchall("SELECT * FROM schema_migrations")
    assert len(rows) == 1
    row = rows[0]
    assert row["version"] == 1
    assert row["name"] == "core"
    assert row["sha256"] == hashlib.sha256(_real_sql_bytes()).hexdigest()
    assert row["applied_at"] == format_ts(START)


def _insert_node(tx: Any, node_id: str, identity: str, kind: str = "specialist") -> None:
    tx.execute("INSERT INTO nodes (id, identity, kind) VALUES (?, ?, ?)", (node_id, identity, kind))


def _insert_project(tx: Any, project_id: str = "p1", name: str = "proj") -> None:
    tx.execute("INSERT INTO projects (id, name) VALUES (?, ?)", (project_id, name))


def _insert_task(tx: Any, task_id: str, project_id: str = "p1", acceptance: str = "[]") -> None:
    tx.execute(
        "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, status) "
        "VALUES (?, ?, 'k', 't', 'o', ?, 'low', 'draft')",
        (task_id, project_id, acceptance),
    )


def _expect_integrity(store: Store, fn: Any) -> None:
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        fn(tx)


def test_check_constraints(migrated: Store) -> None:
    with migrated.write() as tx:
        _insert_project(tx)
        _insert_task(tx, "t1")
        _insert_task(tx, "t2")
        tx.execute("INSERT INTO task_attempts (id, task_id, n) VALUES ('a1', 't1', 1)")

    _expect_integrity(migrated, lambda tx: _insert_node(tx, "n9", "x", kind="bogus"))
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO task_attempts (id, task_id, n, outcome) VALUES ('a2', 't1', 2, 'bogus')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute("INSERT INTO task_dependencies (task_id, prerequisite_id) VALUES ('t1', 't1')"),
    )
    _expect_integrity(migrated, lambda tx: _insert_task(tx, "t3", acceptance="{not json"))
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, status, "
            "participants) VALUES ('t4', 'p1', 'k', 't', 'o', '[]', 'low', 'draft', 'nope')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute("INSERT INTO gates (id, task_id, kind, spec) VALUES ('g1', 't1', 'k', 'nope')"),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO artifacts (id, kind, sha256, size, meta, created_by) "
            "VALUES ('x1', 'k', 's', 1, 'nope', (SELECT id FROM nodes WHERE identity='owner'))"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO events (id, actor_node, details) "
            "VALUES ('e1', (SELECT id FROM nodes WHERE identity='owner'), 'nope')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO idempotency_records (caller_node, operation, key, request_sha256, result) "
            "VALUES ((SELECT id FROM nodes WHERE identity='owner'), 'op', 'k', 's', 'nope')"
        ),
    )
    # valid values still pass
    with migrated.write() as tx:
        tx.execute("INSERT INTO task_attempts (id, task_id, n, outcome) VALUES ('a3', 't1', 3, 'failed')")
        tx.execute("INSERT INTO task_dependencies (task_id, prerequisite_id) VALUES ('t1', 't2')")


def test_foreign_keys_and_uniques(migrated: Store) -> None:
    owner_sql = "(SELECT id FROM nodes WHERE identity='owner')"
    with migrated.write() as tx:
        _insert_project(tx)
        _insert_task(tx, "t1")
        tx.execute("INSERT INTO task_attempts (id, task_id, n) VALUES ('a1', 't1', 1)")
        tx.execute(f"INSERT INTO events (id, actor_node) VALUES ('e1', {owner_sql})")

    # foreign keys, one per referencing column
    _expect_integrity(migrated, lambda tx: _insert_task(tx, "t9", project_id="missing"))
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO tasks (id, project_id, parent_id, kind, title, objective, acceptance, risk_tier, "
            "status) VALUES ('t9', 'p1', 'missing', 'k', 't', 'o', '[]', 'low', 'draft')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO tasks (id, project_id, owner_node, kind, title, objective, acceptance, risk_tier, "
            "status) VALUES ('t9', 'p1', 'missing', 'k', 't', 'o', '[]', 'low', 'draft')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO task_dependencies (task_id, prerequisite_id) VALUES ('t1', 'missing')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute("INSERT INTO task_attempts (id, task_id, n) VALUES ('a9', 'missing', 1)"),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO gates (id, task_id, kind, spec) VALUES ('g9', 'missing', 'k', '{}')"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            f"INSERT INTO artifacts (id, attempt_id, kind, sha256, size, created_by) "
            f"VALUES ('x9', 'missing', 'k', 's', 1, {owner_sql})"
        ),
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO artifacts (id, kind, sha256, size, created_by) VALUES ('x9', 'k', 's', 1, 'missing')"
        ),
    )
    _expect_integrity(
        migrated, lambda tx: tx.execute("INSERT INTO events (id, actor_node) VALUES ('e9', 'missing')")
    )
    _expect_integrity(
        migrated,
        lambda tx: tx.execute(
            "INSERT INTO idempotency_records (caller_node, operation, key, request_sha256, result) "
            "VALUES ('missing', 'op', 'k', 's', '{}')"
        ),
    )

    # uniqueness
    _expect_integrity(migrated, lambda tx: _insert_project(tx, "p2", "proj"))
    _expect_integrity(migrated, lambda tx: _insert_node(tx, "n9", "owner", kind="specialist"))
    _expect_integrity(
        migrated, lambda tx: tx.execute("INSERT INTO task_attempts (id, task_id, n) VALUES ('a2', 't1', 1)")
    )
    _expect_integrity(
        migrated, lambda tx: tx.execute(f"INSERT INTO events (id, actor_node) VALUES ('e1', {owner_sql})")
    )
    # events.seq is an autoincrement cursor
    with migrated.write() as tx:
        tx.execute(f"INSERT INTO events (id, actor_node) VALUES ('e2', {owner_sql})")
        seqs = [r["seq"] for r in tx.fetchall("SELECT seq FROM events ORDER BY seq")]
    assert seqs == [1, 2]


def test_migrate_is_idempotent(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _only_0001(tmp_path)
    migrate(store, ids, clock, migrations_dir=directory)
    with store.read() as rx:
        before = [tuple(r) for r in rx.fetchall("SELECT * FROM schema_migrations")]
        nodes_before = [tuple(r) for r in rx.fetchall("SELECT * FROM nodes ORDER BY identity")]
    report = migrate(store, ids, clock, migrations_dir=directory)
    assert report.applied == ()
    assert report.already_applied == (1,)
    assert report.schema_version == 1
    with store.read() as rx:
        assert [tuple(r) for r in rx.fetchall("SELECT * FROM schema_migrations")] == before
        assert [tuple(r) for r in rx.fetchall("SELECT * FROM nodes ORDER BY identity")] == nodes_before


def test_seed_builtin_nodes(store: Store, ids: Any, clock: FakeClock) -> None:
    migrate(store, ids, clock)
    with store.read() as rx:
        rows = {r["identity"]: r for r in rx.fetchall("SELECT * FROM nodes")}
    assert set(rows) == {"owner", "policy"}
    assert rows["owner"]["kind"] == "owner"
    assert rows["policy"]["kind"] == "policy"
    assert rows["owner"]["status"] == "active"
    assert {rows["owner"]["id"], rows["policy"]["id"]} == {"id-1", "id-2"}
    # created_at comes from the injected clock (never earlier than START, formatted per spec)
    for row in rows.values():
        assert row["created_at"].startswith("2026-10-26T10:00:") and row["created_at"].endswith("Z")
    first = {k: (v["id"], v["created_at"]) for k, v in rows.items()}

    migrate(store, ids, clock)
    with store.read() as rx:
        again = {r["identity"]: (r["id"], r["created_at"]) for r in rx.fetchall("SELECT * FROM nodes")}
    assert again == first

    with store.write() as tx:
        tx.execute("DELETE FROM nodes WHERE identity='policy'")
    migrate(store, ids, clock)
    with store.read() as rx:
        after = {r["identity"]: r["id"] for r in rx.fetchall("SELECT * FROM nodes")}
    assert set(after) == {"owner", "policy"}
    assert after["owner"] == first["owner"][0]
    assert after["policy"] not in {first["owner"][0], first["policy"][0]}
    # seeding emits no event (deliberate; events arrive with H1.07)
    assert _count(store, "events") == 0


def test_applied_file_altered_refuses(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _write_set(tmp_path / "m", {"0001_a.sql": "CREATE TABLE a (x INTEGER);"})
    migrate(store, ids, clock, migrations_dir=directory)
    _write_set(
        directory,
        {"0001_a.sql": "CREATE TABLE a (x INTEGER); -- altered", "0002_b.sql": "CREATE TABLE b (y);"},
    )
    with pytest.raises(MigrationIntegrityError):
        migrate(store, ids, clock, migrations_dir=directory)
    assert "b" not in _tables(store)
    assert _count(store, "schema_migrations") == 1


def test_higher_db_version_refuses(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _only_0001(tmp_path)
    migrate(store, ids, clock, migrations_dir=directory)
    with store.write() as tx:
        tx.execute(
            "INSERT INTO schema_migrations (version, name, sha256, applied_at) VALUES (2, 'future', 'x', 'y')"
        )
    with pytest.raises(SchemaTooNewError):
        migrate(store, ids, clock, migrations_dir=directory)
    assert _count(store, "schema_migrations") == 2
    assert _count(store, "nodes") == 2

    # also: an applied version the code has no file for, below the highest known version
    other = Store(tmp_path / "other.db")
    try:
        directory = _write_set(
            tmp_path / "m2", {"0001_a.sql": "CREATE TABLE a (x);", "0002_b.sql": "CREATE TABLE b (y);"}
        )
        migrate(other, ids, clock, migrations_dir=directory)
        with other.write() as tx:
            tx.execute("DELETE FROM schema_migrations WHERE version=1")
            tx.execute(
                "INSERT INTO schema_migrations (version, name, sha256, applied_at) VALUES (7, 'z', 'x', 'y')"
            )
        with pytest.raises(SchemaTooNewError):
            migrate(other, ids, clock, migrations_dir=directory)
    finally:
        other.close()


def test_failed_migration_rolls_back(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _write_set(
        tmp_path / "m",
        {
            "0001_a.sql": "CREATE TABLE a (x INTEGER);",
            "0002_b.sql": (
                "CREATE TABLE partial (x INTEGER);\n"
                "INSERT INTO a (x) VALUES (1);\n"
                "INSERT INTO no_such_table VALUES (1);\n"
                "CREATE TABLE never (x INTEGER);\n"
            ),
        },
    )
    with pytest.raises(MigrationFailedError):
        migrate(store, ids, clock, migrations_dir=directory)
    tables = _tables(store)
    assert "a" in tables
    assert "partial" not in tables and "never" not in tables
    assert _count(store, "a") == 0
    with store.read() as rx:
        versions = [r["version"] for r in rx.fetchall("SELECT version FROM schema_migrations")]
    assert versions == [1]
    assert not store.in_write_transaction


def test_each_migration_in_own_transaction(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _write_set(
        tmp_path / "m",
        {
            "0001_a.sql": "CREATE TABLE a (x INTEGER);",
            "0002_b.sql": "CREATE TABLE b (x INTEGER);",
            "0003_c.sql": "CREATE TABLE c (x INTEGER); SELECT * FROM missing_table;",
        },
    )
    with pytest.raises(MigrationFailedError):
        migrate(store, ids, clock, migrations_dir=directory)
    tables = _tables(store)
    assert {"a", "b"} <= tables
    assert "c" not in tables
    with store.read() as rx:
        assert [
            r["version"] for r in rx.fetchall("SELECT version FROM schema_migrations ORDER BY version")
        ] == [1, 2]


def test_trigger_statement_with_inner_semicolons(
    store: Store, ids: Any, clock: FakeClock, tmp_path: Path
) -> None:
    directory = _write_set(
        tmp_path / "m",
        {
            "0001_a.sql": (
                "-- leading comment; with semicolon\n"
                "CREATE TABLE a (x INTEGER);\n"
                "CREATE TABLE log (x INTEGER);\n"
                "CREATE TRIGGER t AFTER INSERT ON a BEGIN INSERT INTO log VALUES (new.x); END;\n"
                "-- trailing comment\n"
            )
        },
    )
    migrate(store, ids, clock, migrations_dir=directory)
    with store.write() as tx:
        tx.execute("INSERT INTO a VALUES (5)")
        assert tx.fetchone("SELECT x FROM log")[0] == 5


def test_discovery_rejects_bad_names_and_gaps(tmp_path: Path) -> None:
    bad_name = _write_set(tmp_path / "bad", {"0001_a.sql": "", "01_b.sql": ""})
    with pytest.raises(MigrationDiscoveryError, match=r"01_b\.sql"):
        discover_migrations(bad_name)

    bad_name2 = _write_set(tmp_path / "bad2", {"0001_a.sql": "", "0002.sql": ""})
    with pytest.raises(MigrationDiscoveryError, match=r"0002\.sql"):
        discover_migrations(bad_name2)

    dup = _write_set(tmp_path / "dup", {"0001_a.sql": "", "0001_b.sql": ""})
    with pytest.raises(MigrationDiscoveryError, match="duplicate"):
        discover_migrations(dup)

    gap = _write_set(tmp_path / "gap", {"0001_a.sql": "", "0003_c.sql": ""})
    with pytest.raises(MigrationDiscoveryError, match="gap"):
        discover_migrations(gap)

    not_from_one = _write_set(tmp_path / "nf", {"0002_b.sql": ""})
    with pytest.raises(MigrationDiscoveryError, match="gap"):
        discover_migrations(not_from_one)

    ok = _write_set(tmp_path / "ok", {"0001_a.sql": "x", "0002_b_c.sql": "y", "README.txt": "ignored"})
    found = discover_migrations(ok)
    assert [(m.version, m.name) for m in found] == [(1, "a"), (2, "b_c")]


def test_packaged_sql_found_via_importlib() -> None:
    found = discover_migrations()
    assert found, "no packaged migrations found"
    first = found[0]
    assert (first.version, first.name) == (1, "core")
    assert first.sha256 == hashlib.sha256(_real_sql_bytes()).hexdigest()
    assert first.sql == _real_sql_bytes().decode("utf-8")


def test_migrate_no_tx_open_during_file_io(
    store: Store, ids: Any, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    original = migrate_mod._read_migration_bytes

    def spy(entry: Any) -> bytes:
        seen.append(store.in_write_transaction)
        return original(entry)

    monkeypatch.setattr(migrate_mod, "_read_migration_bytes", spy)
    migrate(store, ids, clock)
    migrate(store, ids, clock)
    schema_status(store)
    assert seen, "file reader was never called"
    assert not any(seen)


def test_schema_status(store: Store, ids: Any, clock: FakeClock, tmp_path: Path) -> None:
    directory = _only_0001(tmp_path)
    empty = schema_status(store, directory)
    assert empty.version == 0
    assert empty.applied == ()
    assert [p.version for p in empty.pending] == [1]
    assert empty.integrity_ok

    migrate(store, ids, clock, migrations_dir=directory)
    status = schema_status(store, directory)
    assert status.version == 1
    assert [(a.version, a.name) for a in status.applied] == [(1, "core")]
    assert status.applied[0].sha256_prefix == hashlib.sha256(_real_sql_bytes()).hexdigest()[:12]
    assert status.applied[0].applied_at == format_ts(START)
    assert status.pending == ()
    assert status.integrity_ok and status.problems == ()

    directory = _write_set(tmp_path / "m", {"0001_other.sql": "CREATE TABLE z (x);"})
    bad = schema_status(store, migrations_dir=directory)
    assert not bad.integrity_ok
    assert bad.problems
