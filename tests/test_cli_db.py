"""Tests for `hubctl db migrate` / `hubctl db status` (H1.02)."""

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from trishul_agent_hub import cli
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.settings import HubSettings, load_settings
from trishul_agent_hub.store.migrate import DB_FILENAME


def _run(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = hubctl_main(args)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)  # no stray hub.toml
    monkeypatch.delenv("HUB_DATA_DIR", raising=False)


def test_cli_db_migrate_and_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    code, out, err = _run(["db", "migrate", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        "applied 0001 core",
        "applied 0002 messaging_auth",
        "applied 0003 reviews",
        "applied 0004 catalog",
        "applied 0005 agents",
        "applied 0006 runs",
        "applied 0007 messenger",
        "applied 0008 project_lifecycle",
        "applied 0009 direct_target",
    ]
    assert (data / DB_FILENAME).is_file()

    code, out, err = _run(["db", "migrate", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert out.splitlines() == ["up to date (version 9)"]

    code, out, err = _run(["db", "status", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert "version 9" in out
    assert "0001 core" in out
    assert "0002 messaging_auth" in out
    assert "0003 reviews" in out
    assert "pending: none" in out


def test_cli_db_status_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    code, out, err = _run(["db", "status", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert "version 0" in out
    assert "0001 core" in out  # pending
    assert not (data / DB_FILENAME).exists()
    assert not data.exists()

    data.mkdir()
    code, out, err = _run(["db", "status", "--data-dir", str(data)], capsys)
    assert code == 0 and "version 0" in out
    assert not (data / DB_FILENAME).exists()


def test_cli_db_errors_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    assert _run(["db", "migrate", "--data-dir", str(data)], capsys)[0] == 0
    db = data / DB_FILENAME

    # too-new database
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO schema_migrations VALUES (10, 'future', 'x', 'y')")
    conn.commit()
    conn.close()
    for sub in ("migrate", "status"):
        code, _out, err = _run(["db", sub, "--data-dir", str(data)], capsys)
        assert code == 2, sub
        assert err.startswith("error: "), sub

    # tampered database
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM schema_migrations WHERE version=10")
    conn.execute("UPDATE schema_migrations SET sha256='deadbeef' WHERE version=1")
    conn.commit()
    conn.close()
    for sub in ("migrate", "status"):
        code, _out, err = _run(["db", sub, "--data-dir", str(data)], capsys)
        assert code == 2, sub
        assert err.startswith("error: "), sub

    # invalid settings (port out of range via env)
    monkeypatch.setenv("HUB_PORT", "not-a-port")
    for sub in ("migrate", "status"):
        code, _out, err = _run(["db", sub, "--data-dir", str(tmp_path / "d2")], capsys)
        assert code == 2, sub
        assert err.startswith("error: "), sub
    assert not (tmp_path / "d2").exists()


def test_cli_data_dir_precedence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    env_dir = tmp_path / "from-env"
    flag_dir = tmp_path / "from-flag"
    monkeypatch.setenv("HUB_DATA_DIR", str(env_dir))

    assert _run(["db", "migrate", "--data-dir", str(flag_dir)], capsys)[0] == 0
    assert (flag_dir / DB_FILENAME).is_file()
    assert not env_dir.exists()

    assert _run(["db", "migrate"], capsys)[0] == 0
    assert (env_dir / DB_FILENAME).is_file()


def test_cli_unset_flag_reaches_load_settings_as_none(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> HubSettings:
        seen.append(kwargs.get("cli"))
        return load_settings(cli={"data_dir": tmp_path / "spy"})

    monkeypatch.setattr(cli, "load_settings", spy)
    assert _run(["db", "migrate"], capsys)[0] == 0
    assert seen == [{"data_dir": None}]
