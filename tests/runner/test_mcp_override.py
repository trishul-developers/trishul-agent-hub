"""A run's own hub registration must win over a permanent user-level ``hub`` entry (M3, S18 prerequisite).

``thub connect`` (M2) leaves a user-level ``hub`` server in each provider's own configuration. A headless run
registers its own ``hub`` with the run token; these tests pin the example runner configuration that makes
the run's registration the only one that counts. What the providers really do with a collision is checked
in a separate live provider-client validation, not these synthetic argument tests.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

from trishul_agent_hub.runner import adapter

ROOT = Path(__file__).resolve().parents[2]
RUN = {
    "model_id": "model-id",
    "effort": "medium",
    "approval": "workspace",
    "activation": "activation text",
}


def _spec(name: str) -> dict[str, Any]:
    config: dict[str, Any] = yaml.safe_load((ROOT / "examples" / "runner" / "runner.yaml").read_text())
    spec: dict[str, Any] = config["adapters"][name]
    spec["allow_unverified"] = True  # explicit opt-in for this argument-rendering test
    spec["hub_url"] = config["hub_url"]
    return spec


def _argv(monkeypatch: pytest.MonkeyPatch, name: str, resume: bool, mcp_path: str = "") -> list[str]:
    spec = _spec(name)
    monkeypatch.setattr(adapter, "executable", lambda _spec: [spec["command"]])
    run = {**RUN, "session_ref": "ref-1" if resume else None}
    return adapter.argv(spec, run, spec["hub_url"], mcp_path)


@pytest.mark.parametrize("resume", [False, True])
def test_claude_uses_only_the_runs_mcp_config(monkeypatch: pytest.MonkeyPatch, resume: bool) -> None:
    argv = _argv(monkeypatch, "claude_cli", resume, mcp_path="run-mcp.json")

    assert argv[argv.index("--mcp-config") + 1] == "run-mcp.json"
    assert (
        "--strict-mcp-config" in argv
    )  # user and project level servers, including a permanent hub, are ignored


@pytest.mark.parametrize("resume", [False, True])
def test_codex_overrides_the_hub_server_url_and_reads_the_token_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    argv = _argv(monkeypatch, "codex_cli", resume)

    settings = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-c"]
    assert "mcp_servers.hub.url=http://127.0.0.1:8765/mcp" in settings
    assert "mcp_servers.hub.bearer_token_env_var=AGENT_HUB_TOKEN" in settings
    assert not any("token" in item and "=" in item and "env_var" not in item for item in settings)


@pytest.mark.parametrize("name", ["claude_cli", "codex_cli", "antigravity_assisted"])
@pytest.mark.parametrize("resume", [False, True])
def test_the_run_token_never_appears_in_an_argument_list(
    monkeypatch: pytest.MonkeyPatch, name: str, resume: bool
) -> None:
    spec = _spec(name)
    monkeypatch.setattr(adapter, "executable", lambda _spec: [spec["command"]])
    run = {**RUN, "token": "hubrun_secret-token", "session_ref": "ref-1" if resume else None}

    argv = adapter.argv(spec, run, spec["hub_url"], "run-mcp.json")

    assert not any("hubrun_secret-token" in item for item in argv)


def test_antigravity_registers_the_run_in_the_workspace_file_with_the_run_token() -> None:
    spec = _spec("antigravity_assisted")

    assert spec["mcp"]["mode"] == "workspace_file" and spec["mcp"]["path"] == ".agents/mcp_config.json"
    hub = spec["mcp"]["config"]["mcpServers"]["hub"]
    assert hub["serverUrl"] == "{hub_url}/mcp" and hub["headers"]["Authorization"] == "Bearer {token}"
