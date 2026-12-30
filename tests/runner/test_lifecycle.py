"""Regressions for restart, shutdown and Windows process containment."""

import json
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest

from trishul_agent_hub.runner import service
from trishul_agent_hub.runner.service import Runner


def setup_runner(tmp_path: Path) -> tuple[Runner, dict[str, Any], dict[str, Any], list[tuple[str, Any]]]:
    token_file = tmp_path / "runtime"
    token_file.write_text("runtime-secret")
    runner = Runner(
        {
            "hub_url": "http://127.0.0.1:8000",
            "token_file": str(token_file),
            "data_dir": str(tmp_path / "data"),
            "workdir_roots": [str(tmp_path)],
        }
    )
    calls: list[tuple[str, Any]] = []
    runner.request = lambda method, path, **kwargs: calls.append((path, kwargs))  # type: ignore[method-assign]
    run = {
        "run_id": "abc",
        "token": "run-secret",
        "activation": "wake",
        "approval": "workspace",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
    }
    spec = {
        "command": sys.executable,
        "verified": True,
        "run": ["-c", "import time; time.sleep(60)"],
        "activation": "stdin",
        "approval_args": {"workspace": []},
    }
    return runner, run, spec, calls


def test_reconcile_cleans_local_lost_run(tmp_path: Path) -> None:
    runner, _, _, calls = setup_runner(tmp_path)
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        secret = tmp_path / "workspace.json"
        secret.write_text("run-secret")
        state = tmp_path / "data/state/abc.json"
        state.parent.mkdir()
        state.write_text(
            json.dumps(
                {
                    "pid": process.pid,
                    "created": psutil.Process(process.pid).create_time(),
                    "mcp_path": str(secret),
                }
            )
        )
        temp = tmp_path / "data/mcp/abc.json"
        temp.parent.mkdir()
        temp.write_text("run-secret")

        def request(method: str, path: str, **kwargs: Any) -> Any:
            calls.append((path, kwargs))
            return [] if path == "runs" else {}

        runner.request = request  # type: ignore[method-assign]
        runner.reconcile()
        assert process.poll() is not None
        assert not secret.exists() and not temp.exists() and not state.exists()
        assert not any(path.endswith("/finish") for path, _ in calls)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        runner.client.close()


def test_interrupted_state_update_preserves_workspace_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, _, _, calls = setup_runner(tmp_path)
    secret = tmp_path / "workspace.json"
    secret.write_text("run-secret")
    state_path = tmp_path / "data/state/abc.json"
    state_path.parent.mkdir()
    service.write_state(state_path, {"mcp_path": str(secret)})

    def interrupted(source: Any, destination: Any) -> None:
        raise OSError("interrupted before replace")

    with monkeypatch.context() as patch:
        patch.setattr(service.os, "replace", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            service.write_state(state_path, {"pid": 123, "created": 1.0, "mcp_path": str(secret)})

    assert json.loads(state_path.read_text())["mcp_path"] == str(secret)

    def request(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((path, kwargs))
        return [{"id": "abc"}] if path == "runs" else {}

    runner.request = request  # type: ignore[method-assign]
    runner.reconcile()
    assert not secret.exists() and not state_path.exists()
    assert calls[-1][1]["json"]["state"] == "abandoned"
    runner.client.close()


@pytest.mark.parametrize("bad_state", ['{"mcp_path":', "[]", '{"pid": "invalid"}'])
def test_reconcile_skips_corrupt_state_and_continues(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad_state: str
) -> None:
    runner, _, _, calls = setup_runner(tmp_path)
    state_dir = tmp_path / "data/state"
    state_dir.mkdir()
    bad = state_dir / "bad.json"
    bad.write_text(bad_state)
    unknown = tmp_path / "unknown.json"
    unknown.write_text("do not remove")
    secret = tmp_path / "workspace.json"
    secret.write_text("run-secret")
    service.write_state(state_dir / "good.json", {"mcp_path": str(secret)})

    def request(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((path, kwargs))
        return [{"id": "bad"}] if path == "runs" else {}

    runner.request = request  # type: ignore[method-assign]
    runner.reconcile()
    assert bad.exists() and unknown.exists() and not secret.exists()
    assert "invalid recovery state for run bad" in caplog.text
    assert calls[-1][1]["json"]["state"] == "abandoned"
    runner.client.close()


def test_shutdown_waits_for_spawn_registration_and_kills_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, run, spec, calls = setup_runner(tmp_path)
    entered, release, shutdown_started = threading.Event(), threading.Event(), threading.Event()
    real_popen = subprocess.Popen

    def delayed_popen(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(5)
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(service.subprocess, "Popen", delayed_popen)
    worker = threading.Thread(
        target=runner.turn, args=({"agent": "test", "workdir": str(tmp_path)}, run, spec)
    )
    runner.threads.append(worker)
    worker.start()
    assert entered.wait(5)

    def shutdown_runner() -> None:
        shutdown_started.set()
        runner.shutdown()

    shutdown = threading.Thread(target=shutdown_runner)
    shutdown.start()
    assert shutdown_started.wait(5)
    release.set()
    shutdown.join(timeout=10)
    assert not shutdown.is_alive() and not worker.is_alive()
    assert calls[-1][1]["json"]["state"] == "abandoned"


@pytest.mark.parametrize("assignment_fails", [False, True])
def test_windows_suspends_before_job_and_never_passes_token_in_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, assignment_fails: bool
) -> None:
    runner, run, spec, calls = setup_runner(tmp_path)
    events: list[str] = []

    class Process:
        pid = 123
        returncode = 0

        def communicate(self, **kwargs: Any) -> tuple[bytes, bytes]:
            return b"ok", b""

    def spawn(args: list[str], **kwargs: Any) -> Process:
        assert kwargs["creationflags"] == 4
        assert all(run["token"] not in arg for arg in args)
        assert kwargs["env"]["AGENT_HUB_TOKEN"] == run["token"]
        events.append("spawn_suspended")
        return Process()

    class FakeJob:
        def __init__(self, process: Process) -> None:
            events.append("assign")
            if assignment_fails:
                raise OSError("assignment failed")

        def close(self) -> None:
            events.append("close")

    class FakePsutilProcess:
        def __init__(self, pid: int) -> None:
            pass

        def create_time(self) -> float:
            return 1.0

    monkeypatch.setattr(service, "_WINDOWS", True)
    monkeypatch.setattr(service.subprocess, "Popen", spawn)
    monkeypatch.setattr(service, "Job", FakeJob)
    monkeypatch.setattr(service, "resume_windows", lambda process: events.append("resume"))
    monkeypatch.setattr(service, "kill_tree", lambda pid: events.append("kill"))
    monkeypatch.setattr(service.psutil, "Process", FakePsutilProcess)
    runner.turn({"agent": "test", "workdir": str(tmp_path)}, run, spec)
    assert events[:2] == ["spawn_suspended", "assign"]
    if assignment_fails:
        assert events[2:] == ["kill"]
        assert calls[-1][1]["json"]["state"] == "spawn_failed"
    else:
        assert events[2] == "resume"
        assert calls[-1][1]["json"]["state"] == "succeeded"
    runner.client.close()


def test_last_poll_timestamp_comes_from_the_injected_clock(tmp_path: Path) -> None:
    from trishul_agent_hub.clock import FakeClock

    fixed = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    target = tmp_path / "last-poll"
    service.write_last_poll(target, FakeClock(fixed))
    assert float(target.read_text(encoding="utf-8")) == fixed.timestamp()
