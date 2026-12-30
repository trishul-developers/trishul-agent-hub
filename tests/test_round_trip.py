"""Clean-profile round trip without WSL: init, up, doctor, one fake-agent receive and ack, down."""

import os
import secrets
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests.conftest import TRISHUL_DIR, free_port
from tests.token_files import read_bootstrap_tokens
from trishul_agent_hub import lifecycle
from trishul_agent_hub.cli import main
from trishul_agent_hub.platform import default_home
from trishul_agent_hub.store.migrate import DB_FILENAME

FAKE_AGENT = (
    "import httpx,os,secrets,sys\n"
    "auth={'Authorization':'Bearer '+os.environ['AGENT_HUB_TOKEN']}\n"
    "client=httpx.Client(base_url=sys.argv[1],headers=auth)\n"
    "def key(): return {'Idempotency-Key':secrets.token_hex(16)}\n"
    "r=client.post('/v1/inbox/receive',json={'claim_seed':secrets.token_hex(32)},headers=key())\n"
    "r.raise_for_status()\n"
    "d=r.json()['deliveries'][0]\n"
    "r=client.post('/v1/deliveries/'+d['delivery_id']+'/ack',"
    "json={'claim_token':d['claim_token'],'expected_version':d['version']},headers=key())\n"
    "r.raise_for_status()\n"
)


def _post(client: httpx.Client, url: str, body: dict[str, Any]) -> Any:
    response = client.post(url, json=body, headers={"Idempotency-Key": secrets.token_hex(16)})
    assert response.status_code in (200, 201), response.text
    return response.json()


def _query(layout: lifecycle.Layout, sql: str) -> list[str]:
    with closing(sqlite3.connect(layout.hub / DB_FILENAME)) as database:
        return [row[0] for row in database.execute(sql)]


def _run_states(layout: lifecycle.Layout) -> list[str]:
    return _query(layout, "SELECT state FROM runs")


def _delivery_states(layout: lifecycle.Layout) -> list[str]:
    return _query(layout, "SELECT state FROM deliveries")


def _wait(condition: Any, seconds: float, what: str) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.2)


@pytest.mark.slow
def test_clean_profile_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    monkeypatch.setenv("HUB_PORT", str(port))
    monkeypatch.chdir(tmp_path)
    # `thub up` connects the client apps under the user's home: keep that in a scratch folder.
    user_home = tmp_path / "userhome"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    work = tmp_path / "work"
    agent_dir = work / "agent"
    agent_dir.mkdir(parents=True)

    assert main(["init", "--project-dir", str(TRISHUL_DIR), "--workdir-root", str(work)]) == 0
    layout = lifecycle.Layout.from_home(default_home())
    script = tmp_path / "fake.py"
    script.write_text(FAKE_AGENT, encoding="utf-8")
    config = yaml.safe_load(layout.runner_config.read_text(encoding="utf-8"))
    config["poll_seconds"] = 1
    config["adapters"] = {
        "codex_cli": {
            "command": sys.executable,
            "run": [str(script), "{hub_url}"],
            "activation": "stdin",
            "approval_args": {"workspace": []},
            "verified": True,
        }
    }
    layout.runner_config.write_text(yaml.safe_dump(config), encoding="utf-8")

    try:
        assert main(["up", "--runner"]) == 0
        hub_pid, runner_pid = lifecycle.read_pid(layout.hub_pid), lifecycle.read_pid(layout.runner_pid)
        # Both are running: nothing restarts and no implicit client registration takes place.
        assert main(["up", "--runner"]) == 0
        assert lifecycle.read_pid(layout.hub_pid) == hub_pid
        assert lifecycle.read_pid(layout.runner_pid) == runner_pid
        assert main(["doctor", "--runner"]) == 0
        assert main(["status"]) == 0
        owner = read_bootstrap_tokens()["owner"]
        with httpx.Client(
            base_url=f"http://127.0.0.1:{port}", headers={"Authorization": f"Bearer {owner}"}
        ) as client:
            _wait(layout.last_poll.exists, 30, "the first runner poll")
            name = "agent.core-engineer.1"
            _post(
                client,
                "/v1/agents",
                {
                    "identity": name,
                    "role": "core-engineer",
                    "profile": "codex-sol-6.1-high",
                    "mode": "headless",
                    "runner": "runtime",
                    "workdir": str(agent_dir),
                },
            )
            task = _post(
                client,
                "/v1/tasks",
                {
                    "kind": "implement",
                    "title": "T",
                    "objective": "O",
                    "acceptance": ["a"],
                    "risk_tier": "tier2",
                },
            )
            agent_node = client.get(f"/v1/agents/{name}").json()["node_id"]
            task = _post(
                client,
                f"/v1/tasks/{task['id']}/transition",
                {"to": "READY", "expected_version": task["version"]},
            )
            task = _post(
                client,
                f"/v1/tasks/{task['id']}/assign",
                {"owner_node": agent_node, "owner_provider": "codex", "expected_version": task["version"]},
            )
            _post(
                client,
                "/v1/messages",
                {
                    "recipient_identity": name,
                    "type": "clarification_request",
                    "task_id": task["id"],
                    "correlation_id": secrets.token_hex(4),
                    "body": {"question": "q"},
                    "expected_response": "answer",
                },
            )
            _wait(lambda: _run_states(layout) == ["succeeded"], 60, "the fake agent's run to succeed")
            assert _delivery_states(layout) == ["ACKNOWLEDGED"]
    finally:
        capsys.readouterr()
        assert main(["down"]) == 0

    assert not layout.hub_pid.exists() and not layout.runner_pid.exists()
    assert lifecycle.fetch_health(port) is None
    assert os.path.exists(layout.hub_log) and os.path.exists(layout.runner_log)


@pytest.mark.slow
def test_fresh_home_round_trip_needs_no_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A fresh home from any folder: init and up with no project dir; the hub serves the built-in default."""
    # No ambient HUB_* variable (a developer's HUB_PROJECT_DIR, for one) may pick a project.
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)
    port = free_port()
    monkeypatch.setenv("HUB_PORT", str(port))
    monkeypatch.chdir(tmp_path)
    user_home = tmp_path / "userhome"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    work = tmp_path / "work"
    work.mkdir()

    assert main(["init", "--workdir-root", str(work)]) == 0
    layout = lifecycle.Layout.from_home(default_home())
    assert not layout.hub_config.exists(), "no project directory is recorded without --project-dir"

    try:
        assert main(["up"]) == 0
        out = capsys.readouterr().out
        assert "client registrations unchanged" in out
        assert "runner: not started" in out
        assert not layout.runner_pid.exists()
        for app in ("claude-code", "codex", "antigravity"):
            assert not (layout.tokens / f"app-{app}.token").exists(), app
        for config in (".claude.json", ".codex/config.toml", ".gemini/config/mcp_config.json"):
            assert not (user_home / config).exists(), config
        assert main(["doctor"]) == 0
        assert main(["status"]) == 0
        assert main(["status", "--runner"]) == 1
        # Separate, explicit opt-in on the already running hub, with isolated user paths.
        assert main(["up", "--connect-apps"]) == 0
        assert not layout.runner_pid.exists()
        for app in ("claude-code", "codex", "antigravity"):
            assert (layout.tokens / f"app-{app}.token").is_file(), app
        for config in (".claude.json", ".codex/config.toml", ".gemini/config/mcp_config.json"):
            assert (user_home / config).is_file(), config
        assert lifecycle.fetch_health(port) is not None
        assert _query(layout, "SELECT name FROM projects") == ["minimal-project"]
    finally:
        capsys.readouterr()
        assert main(["down"]) == 0

    assert lifecycle.fetch_health(port) is None
