"""Migration 0004 (PLAN_V2 section 4.2; ruling R-P6a-7): catalog_versions and the escalations rebuild."""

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


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 10, 26, tzinfo=UTC))


def _migrations_up_to(tmp_path: Path, last: int) -> Path:
    """A migrations directory holding the real files 0001 to ``last`` only."""
    directory = tmp_path / f"upto_{last:04d}"
    directory.mkdir()
    for path in sorted(REAL_MIGRATIONS.glob("*.sql")):
        if int(path.name[:4]) <= last:
            shutil.copy(path, directory / path.name)
    return directory


def _scalar(store: Store, sql: str, params: tuple[object, ...] = ()) -> object:
    with store.read() as rx:
        row = rx.fetchone(sql, params)
    assert row is not None
    return row[0]


def test_0004_keeps_existing_escalations_and_makes_task_optional(tmp_path: Path, clock: FakeClock) -> None:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock, migrations_dir=_migrations_up_to(tmp_path, 3))
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))
    project = ids.new()
    task = ids.new()
    escalation = ids.new()
    with store.write() as tx:
        tx.execute(
            "INSERT INTO projects (id, name, created_at) VALUES (?, 'p', '2026-10-26T10:00:00.000Z')",
            (project,),
        )
        tx.execute(
            "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, owner_node, "
            "status, created_at, updated_at) VALUES (?, ?, 'implement', 't', 'o', '[]', 'tier1', ?, "
            "'CREATED', '2026-10-26T10:00:00.000Z', '2026-10-26T10:00:00.000Z')",
            (task, project, owner),
        )
        tx.execute(
            "INSERT INTO escalations (id, task_id, raised_by, audience, cause, question, options, state, "
            "version, created_at) VALUES (?, ?, ?, 'controller', 'explicit', 'why?', '[]', 'open', 1, "
            "'2026-10-26T10:00:00.000Z')",
            (escalation, task, owner),
        )

    report = migrate(store, ids, clock)

    assert report.schema_version == 9  # 0004 applied, then 0005, 0006 (P6b), 0007 (M1), 0008 and 0009
    with store.read() as rx:
        row = rx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation,))
    assert row is not None
    assert (row["task_id"], row["cause"], row["question"], row["state"]) == (task, "explicit", "why?", "open")


def test_0004_accepts_task_less_catalog_escalations_and_the_new_causes(
    tmp_path: Path, clock: FakeClock
) -> None:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))

    with store.write() as tx:
        for cause in ("catalog_change", "provider_limit", "agent_stalled"):
            tx.execute(
                "INSERT INTO escalations (id, task_id, raised_by, audience, cause, question, options, state, "
                "version, created_at) VALUES (?, NULL, ?, 'owner', ?, 'q', '[]', 'open', 1, "
                "'2026-10-26T10:00:00.000Z')",
                (ids.new(), owner, cause),
            )

    assert _scalar(store, "SELECT COUNT(*) FROM escalations WHERE task_id IS NULL") == 3
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO escalations (id, task_id, raised_by, audience, cause, question, options, state, "
            "version, created_at) VALUES (?, NULL, ?, 'owner', 'made_up', 'q', '[]', 'open', 1, "
            "'2026-10-26T10:00:00.000Z')",
            (ids.new(), owner),
        )


def test_0004_creates_catalog_versions_with_a_unique_version(tmp_path: Path, clock: FakeClock) -> None:
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    owner = str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))
    with store.write() as tx:
        tx.execute(
            "INSERT INTO catalog_versions (version, sha256, body, applied_by, note, at) "
            "VALUES (1, 'abc', '{}', ?, '', '2026-10-26T10:00:00.000Z')",
            (owner,),
        )
    with pytest.raises(sqlite3.IntegrityError), store.write() as tx:
        tx.execute(
            "INSERT INTO catalog_versions (version, sha256, body, applied_by, note, at) "
            "VALUES (1, 'def', '{}', ?, '', '2026-10-26T10:00:00.000Z')",
            (owner,),
        )
