"""D17: a backup before any pending migration, and a refusal for a database newer than the code."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import pytest

from tests.conftest import TRISHUL_DIR
from trishul_agent_hub.cli import hubctl_main, serve_main
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.backup import backup_database
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import DB_FILENAME, migrate

START = datetime(2026, 11, 3, 10, 30, 15, tzinfo=UTC)


def _first_migration_only(tmp_path: Path) -> Path:
    directory = tmp_path / "only0001"
    directory.mkdir()
    sql = resources.files("trishul_agent_hub.store").joinpath("migrations", "0001_core.sql").read_bytes()
    (directory / "0001_core.sql").write_bytes(sql)
    return directory


def _old_database(data_dir: Path, tmp_path: Path) -> Path:
    """A database that has only migration 0001 applied, as an older release would leave it."""
    data_dir.mkdir()
    db_path = data_dir / DB_FILENAME
    with Store(db_path) as store:
        migrate(store, IdFactory(), FakeClock(START), migrations_dir=_first_migration_only(tmp_path))
    return db_path


def _versions(db_path: Path) -> list[int]:
    with closing(sqlite3.connect(db_path)) as database:
        return [row[0] for row in database.execute("SELECT version FROM schema_migrations ORDER BY version")]


def test_migration_of_an_existing_database_leaves_a_backup(tmp_path: Path) -> None:
    db_path = _old_database(tmp_path / "data", tmp_path)
    backups = tmp_path / "data" / "backups"

    with Store(db_path) as store:
        report = migrate(store, IdFactory(), FakeClock(START), backup_dir=backups)

    assert report.applied and report.applied[0] == 2
    (backup,) = backups.glob("*.db")
    assert backup.name == "20261103T103015Z-v1.db"
    assert _versions(backup) == [1]
    assert _versions(db_path)[-1] == report.schema_version


def test_a_new_or_current_database_leaves_no_backup(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    with Store(tmp_path / DB_FILENAME) as store:
        migrate(store, IdFactory(), FakeClock(START), backup_dir=backups)
        migrate(store, IdFactory(), FakeClock(START), backup_dir=backups)
    assert not backups.exists()


def test_two_backups_in_one_second_do_not_overwrite_each_other(tmp_path: Path) -> None:
    db_path = _old_database(tmp_path / "data", tmp_path)
    clock = FakeClock(START)
    first = backup_database(db_path, tmp_path / "backups", clock, 1)
    second = backup_database(db_path, tmp_path / "backups", clock, 1)
    assert first != second and first.exists() and second.exists()


def test_serve_migrates_after_backing_up(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = _old_database(data_dir, tmp_path)
    started: list[object] = []

    code = serve_main(
        ["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
        runner=lambda app, **_: started.append(app),
    )

    assert code == 0 and len(started) == 1
    (backup,) = (data_dir / "backups").glob("*-v1.db")
    assert _versions(backup) == [1]
    assert _versions(db_path)[-1] > 1


def test_db_migrate_backs_up_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    _old_database(data_dir, tmp_path)
    assert hubctl_main(["db", "migrate", "--data-dir", str(data_dir)]) == 0
    assert len(list((data_dir / "backups").glob("*-v1.db"))) == 1


@pytest.mark.parametrize("command", ["serve", "db migrate", "init"])
def test_a_newer_database_refuses_to_start_and_is_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    data_dir = tmp_path / "data"
    db_path = _old_database(data_dir, tmp_path)
    with closing(sqlite3.connect(db_path)) as database:
        database.execute(
            "INSERT INTO schema_migrations VALUES (999, 'future', 'sha', '2026-11-03T10:00:00.000Z')"
        )
        database.commit()
    before = _versions(db_path)

    if command == "serve":
        started: list[object] = []
        code = serve_main(
            ["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
            runner=lambda app, **_: started.append(app),
        )
        assert not started
    else:
        code = hubctl_main([*command.split(), "--data-dir", str(data_dir)])

    assert code == 2
    assert "newer version" in capsys.readouterr().err
    assert _versions(db_path) == before
    assert not (data_dir / "backups").exists()
