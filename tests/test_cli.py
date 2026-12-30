"""Acceptance check A0.7: CLI entry points thub and thub serve."""

import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi import FastAPI

from trishul_agent_hub.cli import hubctl_main, serve_main
from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.store.migrate import DB_FILENAME

TRISHUL_DIR = Path(__file__).resolve().parent.parent / "examples" / "trishul"


@pytest.fixture(autouse=True)
def clean_hub_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Clear all ambient HUB_* environment variables and isolate cwd before each test."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ.keys()):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


class MockRunner:
    """Injected runner recording server startup parameters."""

    def __init__(self) -> None:
        self.call_count: int = 0
        self.called_app: object = None
        self.call_kwargs: dict[str, Any] = {}

    def __call__(self, app: object, *, host: str, port: int, log_level: str) -> None:
        self.call_count += 1
        self.called_app = app
        self.call_kwargs = {"host": host, "port": port, "log_level": log_level}


# ---------------------------------------------------------------------------
# thub validate tests
# ---------------------------------------------------------------------------


def test_hubctl_validate_examples_trishul(capsys: pytest.CaptureFixture[str]) -> None:
    config = load_project(TRISHUL_DIR)
    expected_hash = compute_config_hash(config)

    code = hubctl_main(["validate", str(TRISHUL_DIR)])
    assert code == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out == f"valid {config.project.name} {expected_hash}\n"


def test_hubctl_validate_broken_copy(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    broken_dir = tmp_path / "broken_trishul"
    shutil.copytree(TRISHUL_DIR, broken_dir)

    # Break 1: profiles.yaml names a provider that providers.yaml does not define
    profiles_path = broken_dir / "profiles.yaml"
    profiles_data = yaml.safe_load(profiles_path.read_text(encoding="utf-8"))
    profiles_data["profiles"]["claude-opus-5.5-high"]["provider"] = "nonexistent-provider"
    profiles_path.write_text(yaml.safe_dump(profiles_data), encoding="utf-8")

    # Break 2: roles.yaml references an unknown resource lease
    roles_path = broken_dir / "roles.yaml"
    roles_data = yaml.safe_load(roles_path.read_text(encoding="utf-8"))
    first_role = next(iter(roles_data["roles"].values()))
    first_role["leases"] = ["nonexistent-lease-res"]
    roles_path.write_text(yaml.safe_dump(roles_data), encoding="utf-8")

    code = hubctl_main(["validate", str(broken_dir)])
    assert code == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    err_lines = [line.strip() for line in captured.err.strip().splitlines() if line.strip()]
    assert len(err_lines) == 2
    assert any("profiles.yaml:" in line for line in err_lines)
    assert any("roles.yaml:" in line for line in err_lines)
    for line in err_lines:
        assert line.count(":") >= 2


def test_hubctl_validate_nonexistent_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    nonexistent = tmp_path / "does_not_exist"
    code = hubctl_main(["validate", str(nonexistent)])
    assert code == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err
    assert "error" in captured.err.lower() or "not found" in captured.err.lower()


def test_hubctl_validate_path_is_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    file_path = tmp_path / "plain_file.txt"
    file_path.write_text("hello", encoding="utf-8")

    code = hubctl_main(["validate", str(file_path)])
    assert code == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" not in captured.err
    assert "error" in captured.err.lower() or "not a directory" in captured.err.lower()


def test_hubctl_invalid_subcommand_or_args(capsys: pytest.CaptureFixture[str]) -> None:
    assert hubctl_main([]) == 2
    assert hubctl_main(["unknown_cmd"]) == 2
    assert hubctl_main(["validate"]) == 2


# ---------------------------------------------------------------------------
# serve_main tests
# ---------------------------------------------------------------------------


def test_serve_without_project_dir_serves_the_packaged_default(tmp_path: Path) -> None:
    """No --project-dir and no HUB_PROJECT_DIR: the hub starts on the built-in default configuration."""
    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(["--data-dir", str(data_dir)], runner=runner)

    assert code == 0
    assert runner.call_count == 1
    with closing(sqlite3.connect(data_dir / DB_FILENAME)) as database:
        names = [row[0] for row in database.execute("SELECT name FROM projects")]
    assert names == ["minimal-project"]


def test_serve_project_dir_override_wins_over_the_packaged_default(tmp_path: Path) -> None:
    """An explicit --project-dir still selects the catalog (the first consumer's example)."""
    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner)

    assert code == 0
    with closing(sqlite3.connect(data_dir / DB_FILENAME)) as database:
        names = [row[0] for row in database.execute("SELECT name FROM projects")]
    assert names == ["example-engineering-project"]


def test_serve_non_loopback_without_flag_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """(b) --host 0.0.0.0 without --allow-non-loopback -> returns 2, runner not called."""
    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(
        ["--host", "0.0.0.0", "--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
        runner=runner,
    )
    assert code == 2
    assert runner.call_count == 0
    assert not data_dir.exists()

    captured = capsys.readouterr()
    assert "is not a loopback address" in captured.err


def _migrate_data_dir(data_dir: Path) -> None:
    code = hubctl_main(["db", "migrate", "--data-dir", str(data_dir)])
    assert code == 0


def test_serve_non_loopback_with_legacy_flag_refused(tmp_path: Path) -> None:
    """A legacy opt-in flag must not turn this local-only service into a network service."""
    data_dir = tmp_path / "data"
    runner = MockRunner()
    code = serve_main(
        [
            "--host",
            "0.0.0.0",
            "--allow-non-loopback",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
        ],
        runner=runner,
    )
    assert code == 2
    assert runner.call_count == 0
    assert not data_dir.exists()


def test_serve_broken_project_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """(d) broken project dir -> returns 2, runner not called, data_dir not created."""
    broken_dir = tmp_path / "broken_trishul"
    shutil.copytree(TRISHUL_DIR, broken_dir)
    # Break project.yaml by adding an illegal field or breaking syntax
    (broken_dir / "project.yaml").write_text("invalid: yaml: [", encoding="utf-8")

    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(["--project-dir", str(broken_dir), "--data-dir", str(data_dir)], runner=runner)
    assert code == 2
    assert runner.call_count == 0
    assert not data_dir.exists()

    captured = capsys.readouterr()
    assert captured.err != ""


def test_serve_happy_path(tmp_path: Path) -> None:
    """(e) happy path -> returns 0, runner called once with app object, host, port, log_level='info';

    data_dir is created with mode 0o700.
    """
    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    runner = MockRunner()

    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner)
    assert code == 0
    assert runner.call_count == 1
    assert isinstance(runner.called_app, FastAPI)
    assert getattr(runner.called_app.state, "store", None) is not None
    assert runner.call_kwargs["host"] == "127.0.0.1"
    assert runner.call_kwargs["port"] == 8765
    assert runner.call_kwargs["log_level"] == "info"
    assert data_dir.exists()
    if sys.platform != "win32":
        assert (data_dir.stat().st_mode & 0o777) == 0o700


def test_serve_cli_overrides_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(f) CLI flags override HUB_* env vars."""
    monkeypatch.setenv("HUB_HOST", "127.0.0.2")
    monkeypatch.setenv("HUB_PORT", "9999")
    monkeypatch.setenv("HUB_PROJECT_DIR", str(TRISHUL_DIR))

    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    runner = MockRunner()

    # CLI specifies --port 8888, host is taken from HUB_HOST, project_dir from HUB_PROJECT_DIR
    code = serve_main(["--port", "8888", "--data-dir", str(data_dir)], runner=runner)
    assert code == 0
    assert runner.call_count == 1
    assert runner.call_kwargs["host"] == "127.0.0.2"
    assert runner.call_kwargs["port"] == 8888


def test_serve_settings_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """(g) SettingsError (e.g. invalid port --port 0 or negative) -> returns 2."""
    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(
        ["--port", "0", "--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner
    )
    assert code == 2
    assert runner.call_count == 0
    assert not data_dir.exists()

    captured = capsys.readouterr()
    assert "greater than or equal to 1" in captured.err


def test_serve_with_subcommand_prefix(tmp_path: Path) -> None:
    """Accepts 'thub serve ...' invocation seamlessly."""
    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    runner = MockRunner()

    code = serve_main(
        ["serve", "--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner
    )
    assert code == 0
    assert runner.call_count == 1


def test_serve_runner_type_error_propagates(tmp_path: Path) -> None:
    """TypeError raised inside runner propagates out and runner is called only once."""
    calls = 0

    def failing_runner(app: object, *, host: str, port: int, log_level: str) -> None:
        nonlocal calls
        calls += 1
        raise TypeError("simulated runner failure")

    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    with pytest.raises(TypeError, match="simulated runner failure"):
        serve_main(
            ["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
            runner=failing_runner,
        )

    assert calls == 1


def test_serve_non_loopback_refused_despite_legacy_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A previous environment opt-in does not bypass the local trust boundary."""
    monkeypatch.setenv("HUB_ALLOW_NON_LOOPBACK", "true")
    data_dir = tmp_path / "data"
    runner = MockRunner()
    code = serve_main(
        ["--host", "0.0.0.0", "--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
        runner=runner,
    )
    assert code == 2
    assert runner.call_count == 0
    assert not data_dir.exists()


def test_serve_flag_absent_allows_env_override_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag not given reaches load_settings as None: HUB_PORT is respected."""
    monkeypatch.setenv("HUB_PORT", "9000")
    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    runner = MockRunner()

    code = serve_main(
        ["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)],
        runner=runner,
    )
    assert code == 0
    assert runner.call_count == 1
    assert runner.call_kwargs["port"] == 9000


def test_serve_data_dir_file_conflict(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Existing file as data_dir returns 2, prints error to stderr, runner not called."""
    bad_dir = tmp_path / "as_file"
    bad_dir.write_text("x", encoding="utf-8")
    runner = MockRunner()

    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(bad_dir)], runner=runner)
    assert code == 2
    assert runner.call_count == 0
    captured = capsys.readouterr()
    assert "error: cannot prepare data directory:" in captured.err


def test_serve_applies_pending_migrations_to_a_new_database(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    runner = MockRunner()

    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner)

    assert code == 0
    assert runner.call_count == 1
    assert (data_dir / DB_FILENAME).exists()
    assert not (data_dir / "backups").exists()


def test_serve_refuses_tampered_migration(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    capsys.readouterr()

    db_path = data_dir / DB_FILENAME
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE schema_migrations SET sha256='deadbeef' WHERE version=1")
    conn.commit()
    conn.close()

    runner = MockRunner()
    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner)
    assert code == 2
    assert runner.call_count == 0

    captured = capsys.readouterr()
    assert "was altered" in captured.err


def test_serve_refuses_schema_too_new(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "data"
    _migrate_data_dir(data_dir)
    capsys.readouterr()

    db_path = data_dir / DB_FILENAME
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO schema_migrations VALUES (999, 'future', 'sha', '2026-10-26T10:00:00.000Z')")
    conn.commit()
    conn.close()

    runner = MockRunner()
    code = serve_main(["--project-dir", str(TRISHUL_DIR), "--data-dir", str(data_dir)], runner=runner)
    assert code == 2
    assert runner.call_count == 0

    captured = capsys.readouterr()
    assert "which this code does not know" in captured.err and "newer version" in captured.err


def test_hubctl_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    """thub --version and -V output the package version and exit 0."""
    from trishul_agent_hub import __version__

    assert hubctl_main(["--version"]) == 0
    captured = capsys.readouterr()
    assert f"thub {__version__}" in captured.out

    assert hubctl_main(["-V"]) == 0
    captured = capsys.readouterr()
    assert f"thub {__version__}" in captured.out


def test_cli_admin_auto_owner_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    hub_server: Callable[[Path], int],
) -> None:
    """CLI admin commands automatically use tokens/owner.token when HUB_TOKEN is unset."""
    from trishul_agent_hub.lifecycle import Layout

    home = tmp_path / "hub_home"
    layout = Layout.from_home(home)
    data_dir = layout.hub

    # Init creates layout.hub and layout.tokens / "owner.token"
    assert hubctl_main(["init", "--data-dir", str(data_dir), "--tokens-dir", str(layout.tokens)]) == 0
    capsys.readouterr()

    # Start the test server on data_dir
    hub_server(data_dir)

    common = ["--data-dir", str(data_dir)]

    # 1. session list succeeds with auto owner token
    assert hubctl_main(["session", "list", *common]) == 0
    capsys.readouterr()

    # 2. project list succeeds with auto owner token
    assert hubctl_main(["project", "list", *common]) == 0
    capsys.readouterr()

    # 3. node create succeeds with auto owner token
    assert (
        hubctl_main(
            [
                "node",
                "create",
                *common,
                "--project-dir",
                str(TRISHUL_DIR),
                "--identity",
                "agent.auto-admin.1",
                "--kind",
                "specialist",
                "--provider",
                "codex",
                "--role",
                "core-engineer",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "created node agent.auto-admin.1" in captured.out

    # 4. token issue succeeds with auto owner token
    assert hubctl_main(["token", "issue", *common, "--identity", "agent.auto-admin.1"]) == 0
    capsys.readouterr()

    # 5. token revoke succeeds with auto owner token
    assert hubctl_main(["token", "revoke", *common, "--identity", "agent.auto-admin.1"]) == 0
    capsys.readouterr()

    # 6. catalog export succeeds with auto owner token
    export_dir = tmp_path / "exported_catalog"
    export_dir.mkdir()
    assert hubctl_main(["catalog", "export", str(export_dir), *common]) == 0
    capsys.readouterr()


def test_cli_admin_missing_token_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI admin commands print a helpful error when both HUB_TOKEN and owner.token are missing."""
    data_dir = tmp_path / "isolated" / "data"
    data_dir.mkdir(parents=True)
    common = ["--data-dir", str(data_dir)]

    assert hubctl_main(["session", "list", *common]) == 2
    captured = capsys.readouterr()
    assert "error: set HUB_TOKEN to the owner token, or run `thub init`" in captured.err

    assert hubctl_main(["project", "list", *common]) == 2
    captured = capsys.readouterr()
    assert "error: set HUB_TOKEN to the owner token, or run `thub init`" in captured.err

    assert hubctl_main(["participants", "--project", "testproj", *common]) == 2
    captured = capsys.readouterr()
    assert "error: set HUB_TOKEN to the owner token, or run `thub init`" in captured.err
