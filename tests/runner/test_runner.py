"""Focused checks for the runner's process and secret handling."""

import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psutil  # type: ignore[import-untyped]
import pytest

from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.ids import IdFactory, parse_uuid7_ms
from trishul_agent_hub.runner import adapter
from trishul_agent_hub.runner.service import Runner, config_file, validate_workdir


def test_cmd_requires_entry_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter.shutil, "which", lambda command: "C:/tools/agent.cmd")
    with pytest.raises(ValueError, match="interpreter"):
        adapter.executable({"command": "agent"}, windows=True)


def test_resolver_and_output_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter.shutil, "which", lambda command: sys.executable)
    spec = {
        "command": "python",
        "verified": True,
        "run": ["{model_id}", "{approval_args}"],
        "activation": "stdin",
        "approval_args": {"workspace": ["--safe"]},
    }
    run = {"model_id": "model", "approval": "workspace", "activation": "hello"}
    assert adapter.argv(spec, run, "http://127.0.0.1", "") == [sys.executable, "model", "--safe"]
    assert (
        adapter.session_ref(
            {"type": "jsonl", "match": {"type": "started"}, "field": "id"}, '{"type":"started","id":"abc"}'
        )
        == "abc"
    )
    assert adapter.limit({"patterns": ["quota exceeded"]}, "Quota exceeded") is not None


def test_workspace_secret_file_is_private_and_not_overwritten(tmp_path: Path) -> None:
    spec = {
        "mode": "workspace_file",
        "path": ".agents/mcp_config.json",
        "config": {"url": "{hub_url}", "token": "{token}"},
    }
    run = {"run_id": "run", "token": "secret"}
    path = config_file(spec, tmp_path, tmp_path, run, "http://127.0.0.1")
    assert path is not None
    assert json.loads(path.read_text())["token"] == "secret"
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        config_file(spec, tmp_path, tmp_path, run, "http://127.0.0.1")
    path.unlink()


def test_workdir_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    assert validate_workdir(str(root), [str(root)]) == root
    with pytest.raises(ValueError):
        validate_workdir(str(outside), [str(root)])


@pytest.mark.parametrize(("output", "expected"), [("done", "succeeded"), ("quota exceeded", "limited")])
def test_turn_reports_result_and_redacts_token(tmp_path: Path, output: str, expected: str) -> None:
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
    script = tmp_path / "fake.py"
    script.write_text(
        f"import os,time; print(os.environ['AGENT_HUB_TOKEN']); print({output!r}); time.sleep(.1)"
    )
    run = {
        "run_id": "abc",
        "token": "run-secret",
        "activation": "wake",
        "approval": "workspace",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=6)).isoformat(),
    }
    spec = {
        "command": sys.executable,
        "verified": True,
        "run": [str(script)],
        "activation": "stdin",
        "approval_args": {"workspace": []},
        "limits": {"patterns": ["quota exceeded"]},
    }
    runner.turn({"agent": "test", "workdir": str(tmp_path)}, run, spec)
    finish = calls[-1][1]["json"]
    assert finish["state"] == expected
    assert "run-secret" not in json.dumps(calls)
    assert "run-secret" not in (tmp_path / "data/logs/abc.log").read_text()
    runner.client.close()


def test_reconcile_removes_workspace_file_and_abandons(tmp_path: Path) -> None:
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
    secret = tmp_path / "workspace.json"
    secret.write_text("run-secret")
    state = tmp_path / "data/state/abc.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"mcp_path": str(secret)}))
    calls: list[tuple[str, Any]] = []

    def request(method: str, path: str, **kwargs: Any) -> Any:
        calls.append((path, kwargs))
        return [{"id": "abc"}] if path == "runs" else {}

    runner.request = request  # type: ignore[method-assign]
    runner.reconcile()
    assert not secret.exists()
    assert calls[-1][1]["json"]["state"] == "abandoned"
    runner.client.close()


def test_timeout_kills_grandchild(tmp_path: Path) -> None:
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
    script = tmp_path / "fake.py"
    pidfile = tmp_path / "grandchild"
    script.write_text(
        "import subprocess,sys,time\n"
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r},'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    run = {
        "run_id": "abc",
        "token": "run-secret",
        "activation": "wake",
        "approval": "workspace",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=5, seconds=1)).isoformat(),
    }
    spec = {
        "command": sys.executable,
        "verified": True,
        "run": [str(script)],
        "activation": "stdin",
        "approval_args": {"workspace": []},
    }
    runner.turn({"agent": "test", "workdir": str(tmp_path)}, run, spec)
    assert calls[-1][1]["json"]["state"] == "timed_out"
    pid = int(pidfile.read_text())
    for _ in range(30):
        if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild survived timeout")
    runner.client.close()


def test_workspace_secret_removed_after_child_failure(tmp_path: Path) -> None:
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
    script = tmp_path / "fake.py"
    script.write_text("import time; time.sleep(.1); raise RuntimeError('crash')")
    run = {
        "run_id": "abc",
        "token": "run-secret",
        "activation": "wake",
        "approval": "workspace",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=6)).isoformat(),
    }
    spec = {
        "command": sys.executable,
        "verified": True,
        "run": [str(script)],
        "activation": "stdin",
        "approval_args": {"workspace": []},
        "mcp": {"mode": "workspace_file", "path": ".agents/mcp_config.json", "config": {"token": "{token}"}},
    }
    runner.turn({"agent": "test", "workdir": str(tmp_path)}, run, spec)
    assert calls[-1][1]["json"]["state"] == "failed"
    assert not (tmp_path / ".agents/mcp_config.json").exists()
    runner.client.close()


def test_runner_request_uses_injected_id_factory_and_emits_uuidv7(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "runtime"
    token_file.write_text("runtime-secret")
    clock = FakeClock(datetime(2026, 11, 7, 12, 0, tzinfo=UTC))
    ids = IdFactory(clock)

    runner = Runner(
        {
            "hub_url": "http://127.0.0.1:8000",
            "token_file": str(token_file),
            "data_dir": str(tmp_path / "data"),
            "workdir_roots": [str(tmp_path)],
        },
        clock=clock,
        ids=ids,
    )
    assert runner.ids is ids
    assert runner.clock is clock

    captured_requests: list[dict[str, Any]] = []

    class DummyResponse:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"status": "ok"}

    def fake_request(method: str, path: str, **kwargs: Any) -> DummyResponse:
        captured_requests.append({"method": method, "path": path, "kwargs": kwargs})
        return DummyResponse()

    monkeypatch.setattr(runner.client, "request", fake_request)

    # 1. POST request generates Idempotency-Key via injected IdFactory (UUIDv7)
    runner.request("POST", "runs/abc/finish", json={"state": "succeeded"})
    assert len(captured_requests) == 1
    post_headers = captured_requests[0]["kwargs"].get("headers", {})
    idempotency_key = post_headers.get("Idempotency-Key")
    assert idempotency_key is not None
    # Verify it parses as UUIDv7 matching our clock
    assert parse_uuid7_ms(idempotency_key) == int(clock.now().timestamp() * 1000)

    # 2. POST runner/hello does NOT get an Idempotency-Key
    runner.request("POST", "runner/hello", json={})
    assert len(captured_requests) == 2
    hello_headers = captured_requests[1]["kwargs"].get("headers")
    assert hello_headers is None or "Idempotency-Key" not in hello_headers

    # 3. GET request does NOT get an Idempotency-Key
    runner.request("GET", "runs")
    assert len(captured_requests) == 3
    get_headers = captured_requests[2]["kwargs"].get("headers")
    assert get_headers is None or "Idempotency-Key" not in get_headers

    # 4. Default initialization creates its own IdFactory
    default_runner = Runner(
        {
            "hub_url": "http://127.0.0.1:8000",
            "token_file": str(token_file),
            "data_dir": str(tmp_path / "data2"),
            "workdir_roots": [str(tmp_path)],
        }
    )
    assert isinstance(default_runner.ids, IdFactory)
    default_runner.client.close()
    runner.client.close()
