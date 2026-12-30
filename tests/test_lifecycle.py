"""`thub init`, `up`, `down` and `status`: layout, tokens, runner config and process control."""

import os
import re
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import psutil  # type: ignore[import-untyped]
import pytest
import yaml

from tests.conftest import TRISHUL_DIR, free_port
from tests.token_files import read_bootstrap_tokens, tokens_dir
from trishul_agent_hub import lifecycle
from trishul_agent_hub.cli import main
from trishul_agent_hub.platform import default_home, spawn_detached
from trishul_agent_hub.settings import HubSettings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HUB_PORT", str(free_port()))


def _fake_cli_dir(tmp_path: Path, names: tuple[str, ...]) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in names:
        path = directory / (f"{name}.exe" if os.name == "nt" else name)
        path.write_text("#!/bin/sh\n", encoding="utf-8")
        path.chmod(0o755)
    return directory


def _assert_owner_only(path: Path) -> None:
    if os.name == "nt":
        listing = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True).stdout
        assert "(F)" in listing and "(I)" not in listing
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_init_creates_layout_tokens_and_runner_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(_fake_cli_dir(tmp_path, ("claude", "codex"))))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nowhere"))
    monkeypatch.setenv("HUB_PORT", "18765")
    roots = tmp_path / "work"
    roots.mkdir()

    code = main(["init", "--project-dir", str(TRISHUL_DIR), "--workdir-root", str(roots)])
    out = capsys.readouterr()

    assert code == 0
    home = default_home()
    for part in ("hub", "runner", "tokens"):
        assert (home / part).is_dir()
    tokens = read_bootstrap_tokens()
    assert set(tokens) == {"owner", "controller", "runtime"}
    for path in tokens_dir().glob("*.token"):
        _assert_owner_only(path)
    assert not any(token in out.out + out.err for token in tokens.values())

    config = yaml.safe_load((home / "runner" / "runner.yaml").read_text(encoding="utf-8"))
    assert config["hub_url"] == "http://127.0.0.1:18765"
    assert config["allow_unverified"] is False
    assert Path(config["token_file"]) == tokens_dir() / "runtime.token"
    assert Path(config["data_dir"]) == home / "runner"
    assert [Path(root) for root in config["workdir_roots"]] == [roots]
    assert sorted(config["adapters"]) == ["claude_cli", "codex_cli"]
    assert Path(config["adapters"]["claude_cli"]["command"]).stem == "claude"
    assert "antigravity_assisted" in out.out and "not found" in out.out

    hub_toml = tomllib.loads((home / "hub" / "hub.toml").read_text(encoding="utf-8"))
    assert Path(hub_toml["project_dir"]) == TRISHUL_DIR


def test_init_never_overwrites_an_existing_runner_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(_fake_cli_dir(tmp_path, ())))
    assert main(["init", "--workdir-root", str(tmp_path)]) == 0
    config = default_home() / "runner" / "runner.yaml"
    config.write_text("edited: true\n", encoding="utf-8")
    first = read_bootstrap_tokens()
    capsys.readouterr()

    assert main(["init", "--workdir-root", str(tmp_path)]) == 0

    assert config.read_text(encoding="utf-8") == "edited: true\n"
    assert read_bootstrap_tokens() == first
    assert "kept" in capsys.readouterr().out


def test_up_refuses_when_already_running(capsys: pytest.CaptureFixture[str]) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.runner.mkdir(parents=True)
    lifecycle.write_pid(layout.runner_pid, os.getpid())

    assert main(["up"]) == 2

    assert "already running" in capsys.readouterr().err


def test_up_with_hub_and_runner_running_rechecks_the_client_registrations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.hub.mkdir(parents=True)
    layout.runner.mkdir(parents=True)
    lifecycle.write_pid(layout.hub_pid, os.getpid())
    lifecycle.write_pid(layout.runner_pid, os.getpid())
    monkeypatch.setattr(lifecycle, "fetch_health", lambda port: {"version": "test", "database": {}})
    seen: list[Path] = []

    def connect(settings: HubSettings) -> list[str]:
        seen.append(settings.data_dir)
        return ["claude-code: wrote token for claude-code"]

    assert lifecycle.up(layout, connect_targets=connect) == 0

    out = capsys.readouterr().out
    assert seen == [layout.hub]
    assert "claude-code: wrote token" in out and "registrations checked" in out


def test_up_with_hub_and_runner_running_but_hub_unreachable_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.hub.mkdir(parents=True)
    layout.runner.mkdir(parents=True)
    lifecycle.write_pid(layout.hub_pid, os.getpid())
    lifecycle.write_pid(layout.runner_pid, os.getpid())
    monkeypatch.setattr(lifecycle, "fetch_health", lambda port: None)
    seen: list[Path] = []

    def connect(settings: HubSettings) -> list[str]:
        seen.append(settings.data_dir)
        return []

    assert lifecycle.up(layout, connect_targets=connect) == 2

    assert seen == []
    assert "does not answer" in capsys.readouterr().err


def test_up_needs_an_initialized_home(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["up"]) == 2
    assert "thub init" in capsys.readouterr().err


def test_down_with_nothing_running_removes_stale_pid_files(capsys: pytest.CaptureFixture[str]) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.hub.mkdir(parents=True)
    layout.hub_pid.write_text('{"pid": 999999, "created": 1.0}', encoding="utf-8")

    assert main(["down"]) == 0

    assert not layout.hub_pid.exists()
    assert "not running" in capsys.readouterr().out


def _child(tmp_path: Path, ignore_stop: bool) -> tuple[int, Path]:
    marker = tmp_path / "stopped.marker"
    handler = (
        "lambda *_: None" if ignore_stop else f"lambda *_: (open({str(marker)!r}, 'w').close(), sys.exit(0))"
    )
    names = ("SIGTERM", "SIGBREAK")
    code = (
        "import signal, sys, time\n"
        f"for name in {names!r}:\n"
        "    if hasattr(signal, name):\n"
        f"        signal.signal(getattr(signal, name), {handler})\n"
        "open(sys.argv[1], 'w').close()\n"
        "while True:\n"
        "    time.sleep(0.1)\n"
    )
    ready = tmp_path / "ready.marker"
    pid = spawn_detached(
        [sys.executable, "-c", code, str(ready)], log_path=tmp_path / "child.log", cwd=tmp_path
    )
    deadline = time.monotonic() + 20
    while not ready.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready.exists()
    return pid, marker


def test_down_stops_gracefully(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.hub.mkdir(parents=True)
    pid, marker = _child(tmp_path, ignore_stop=False)
    lifecycle.write_pid(layout.hub_pid, pid)

    assert main(["down", "--timeout", "20"]) == 0

    assert marker.exists()
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    assert not layout.hub_pid.exists()


def test_down_terminates_by_pid_after_the_timeout(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.hub.mkdir(parents=True)
    pid, _ = _child(tmp_path, ignore_stop=True)
    lifecycle.write_pid(layout.hub_pid, pid)

    assert main(["down", "--timeout", "1"]) == 0

    deadline = time.monotonic() + 10
    while psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert not layout.hub_pid.exists()
    assert "terminated" in capsys.readouterr().out


def test_pid_file_of_a_reused_pid_is_not_running(tmp_path: Path) -> None:
    path = tmp_path / "x.pid"
    path.write_text(f'{{"pid": {os.getpid()}, "created": 1.0}}', encoding="utf-8")
    assert not lifecycle.is_running(path)
    lifecycle.write_pid(path, os.getpid())
    assert lifecycle.is_running(path)


def test_status_reports_processes_health_and_last_poll(capsys: pytest.CaptureFixture[str]) -> None:
    layout = lifecycle.Layout.from_home(default_home())
    layout.runner.mkdir(parents=True)
    lifecycle.write_pid(layout.runner_pid, os.getpid())
    layout.last_poll.write_text(str(time.time() - 5), encoding="utf-8")

    code = main(["status"])
    out = capsys.readouterr().out

    assert code == 1
    assert "hub: stopped" in out
    assert f"runner: running (pid {os.getpid()})" in out
    assert "health: unreachable" in out
    match = re.search(r"last poll: (\d+)s ago", out)
    assert match is not None and 5 <= int(match.group(1)) < 60


def test_init_records_the_project_and_any_later_command_finds_it_from_any_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PATH", str(_fake_cli_dir(tmp_path, ())))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "nowhere"))
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    assert main(["init", "--project-dir", str(first), "--workdir-root", str(tmp_path)]) == 0
    assert main(["init", "--project-dir", str(second), "--workdir-root", str(tmp_path)]) == 0

    text = (default_home() / "hub" / "hub.toml").read_text(encoding="utf-8")
    assert text.count("project_dir") == 1
    assert "updated project_dir" in capsys.readouterr().out
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    assert lifecycle._hub_settings(lifecycle.Layout.from_home(default_home())).project_dir == second


def test_data_home_notes_warn_when_the_home_is_not_the_default(tmp_path: Path) -> None:
    custom = tmp_path / "custom"
    environ = {"LOCALAPPDATA": str(tmp_path / "local"), "AGENT_HUB_HOME": str(custom)}

    notes = lifecycle.data_home_notes(lifecycle.Layout.from_home(custom), environ)

    assert f"data home: {custom}" in notes
    assert any(note.startswith("hub log: ") for note in notes)
    assert any(note.startswith("warning: the data home is not the default") for note in notes)


def test_data_home_notes_are_quiet_at_the_default_location(tmp_path: Path) -> None:
    environ = {"LOCALAPPDATA": str(tmp_path / "local")}
    home = default_home(env=environ)

    notes = lifecycle.data_home_notes(lifecycle.Layout.from_home(home), environ)

    assert not any(note.startswith("warning") for note in notes)


@pytest.mark.skipif(os.name != "nt", reason="MSIX package folders exist on Windows only")
def test_data_home_notes_warn_under_localappdata_when_an_msix_claude_app_is_installed(tmp_path: Path) -> None:
    local = tmp_path / "local"
    (local / "Packages" / "Claude_pzs8sxrjxfjjc").mkdir(parents=True)
    home = local / "TrishulAgentHub"

    environ = {"LOCALAPPDATA": str(local)}

    notes = lifecycle.data_home_notes(lifecycle.Layout.from_home(home), environ, msix_packages=("Claude_",))
    quiet = lifecycle.data_home_notes(lifecycle.Layout.from_home(home), environ, msix_packages=("Other_",))

    assert any("private copy" in note and "Claude_" in note for note in notes)
    assert not any("private copy" in note for note in quiet)


def test_unverified_cli_flag_requires_runner(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["up", "--allow-unverified-adapters"]) == 2
    assert "requires --runner" in capsys.readouterr().err
