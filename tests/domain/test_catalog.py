"""Catalog domain: bootstrap import (R-P6a-7) and the atomicity of one apply (version row and event)."""

import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.catalog import CatalogProvider, CatalogService, bootstrap_catalog
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store, Tx
from trishul_agent_hub.store.migrate import migrate

TRISHUL_DIR = Path(__file__).resolve().parents[2] / "examples" / "trishul"


@pytest.fixture
def hub(tmp_path: Path) -> tuple[Store, FakeClock, IdFactory]:
    clock = FakeClock(datetime(2026, 10, 26, 10, tzinfo=UTC))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    return store, clock, ids


def _scalar(store: Store, sql: str) -> Any:
    with store.read() as rx:
        row = rx.fetchone(sql)
    assert row is not None
    return row[0]


def _owner(store: Store) -> str:
    return str(_scalar(store, "SELECT id FROM nodes WHERE identity = 'owner'"))


def _versions(store: Store) -> int:
    return int(_scalar(store, "SELECT COUNT(*) FROM catalog_versions"))


def _applied_events(store: Store) -> int:
    return int(_scalar(store, "SELECT COUNT(*) FROM events WHERE type = 'catalog.applied'"))


def _copy_with_daily_runs(tmp_path: Path, name: str, daily_runs: int) -> Path:
    directory = tmp_path / name
    shutil.copytree(TRISHUL_DIR, directory)
    data = yaml.safe_load((directory / "providers.yaml").read_text(encoding="utf-8"))
    data["providers"]["claude"]["daily_runs"] = daily_runs
    (directory / "providers.yaml").write_text(yaml.safe_dump(data, sort_keys=True), encoding="utf-8")
    return directory


def test_bootstrap_imports_the_directory_as_version_one(hub: tuple[Store, FakeClock, IdFactory]) -> None:
    store, clock, ids = hub

    assert bootstrap_catalog(store, clock, ids, TRISHUL_DIR) is True

    with store.read() as rx:
        version = rx.fetchone("SELECT version, note, applied_by FROM catalog_versions")
        project = rx.fetchone("SELECT name, config_hash FROM projects")
    assert version is not None and project is not None
    assert (version["version"], version["note"], version["applied_by"]) == (1, "bootstrap", _owner(store))
    assert project["name"] == "example-engineering-project"
    assert project["config_hash"] == compute_config_hash(load_project(TRISHUL_DIR))
    assert _applied_events(store) == 1


def test_later_starts_ignore_the_directory(hub: tuple[Store, FakeClock, IdFactory], tmp_path: Path) -> None:
    store, clock, ids = hub
    bootstrap_catalog(store, clock, ids, TRISHUL_DIR)
    live_hash = CatalogProvider(store).current().sha256

    changed = _copy_with_daily_runs(tmp_path, "changed", 99)

    assert bootstrap_catalog(store, clock, ids, changed) is False
    assert _versions(store) == 1
    assert CatalogProvider(store).current().sha256 == live_hash


def test_a_different_project_name_is_logged_and_changes_nothing(
    hub: tuple[Store, FakeClock, IdFactory], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store, clock, ids = hub
    bootstrap_catalog(store, clock, ids, TRISHUL_DIR)
    renamed = tmp_path / "renamed"
    shutil.copytree(TRISHUL_DIR, renamed)
    project = yaml.safe_load((renamed / "project.yaml").read_text(encoding="utf-8"))
    project["name"] = "other-hub"
    (renamed / "project.yaml").write_text(yaml.safe_dump(project, sort_keys=True), encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="trishul_agent_hub.catalog"):
        assert bootstrap_catalog(store, clock, ids, renamed) is False

    assert "is ignored" in caplog.text
    assert _versions(store) == 1
    assert _scalar(store, "SELECT name FROM projects") == "example-engineering-project"


def test_a_failure_after_the_version_insert_leaves_neither_version_nor_event(
    hub: tuple[Store, FakeClock, IdFactory], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, clock, ids = hub
    bootstrap_catalog(store, clock, ids, TRISHUL_DIR)
    service = CatalogService(store, clock, ids, CatalogProvider(store))
    live = CatalogProvider(store).current()
    data = yaml.safe_load(service.export_files()["providers.yaml"])
    data["providers"]["claude"]["daily_runs"] = 77
    files = {"providers.yaml": yaml.safe_dump(data, sort_keys=True)}
    original_emit = EventLog.emit

    def fail_on_apply(
        self: EventLog, tx: Tx, entity: str, entity_id: str, type: str, actor: str, details: dict[str, Any]
    ) -> str:
        if type == ev.CATALOG_APPLIED:
            raise RuntimeError("injected fault after the version insert")
        return original_emit(self, tx, entity, entity_id, type, actor, details)

    monkeypatch.setattr(EventLog, "emit", fail_on_apply)
    with pytest.raises(RuntimeError, match="injected fault"):
        service.apply(_owner(store), files, live.sha256, "fault", idempotency_key=uuid4().hex)

    assert _versions(store) == 1
    assert _applied_events(store) == 1
    assert CatalogProvider(store).current().sha256 == live.sha256

    monkeypatch.undo()
    applied = service.apply(_owner(store), files, live.sha256, "retry", idempotency_key=uuid4().hex)
    assert applied["changed"] is True
    assert _versions(store) == 2
