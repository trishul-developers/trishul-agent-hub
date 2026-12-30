"""Regression coverage for adapter approval settings in the example runner config."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from trishul_agent_hub.runner import adapter

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("approval", "expected"),
    [
        ("read_only", ["--mode", "plan"]),
        ("workspace", ["--mode", "plan"]),
        ("full", ["--dangerously-skip-permissions"]),
    ],
)
@pytest.mark.parametrize("resume", [False, True])
def test_antigravity_argv_honors_approval_for_run_and_resume(
    monkeypatch: pytest.MonkeyPatch, approval: str, expected: list[str], resume: bool
) -> None:
    """Every session start path includes only the selected approval mode's arguments."""
    config: dict[str, Any] = yaml.safe_load((ROOT / "examples" / "runner" / "runner.yaml").read_text())
    spec = config["adapters"]["antigravity_assisted"]
    spec["allow_unverified"] = True  # explicit opt-in for this argument-rendering test
    monkeypatch.setattr(adapter, "executable", lambda _spec: ["agy"])
    run = {
        "model_id": "model-id",
        "effort": "medium",
        "approval": approval,
        "activation": "activation text",
        "session_ref": "conversation-id" if resume else None,
    }

    argv = adapter.argv(spec, run, config["hub_url"], "")

    assert any(argv[i : i + len(expected)] == expected for i in range(len(argv)))
    assert argv.count("--mode") == expected.count("--mode")
    assert ("--dangerously-skip-permissions" in argv) is (approval == "full")


@pytest.mark.parametrize("resume", [False, True])
def test_codex_argv_preapproves_hub_tools_for_run_and_resume(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """With approval_policy=never, Codex refuses MCP calls unless the hub server's tools are pre-approved."""
    config: dict[str, Any] = yaml.safe_load((ROOT / "examples" / "runner" / "runner.yaml").read_text())
    spec = config["adapters"]["codex_cli"]
    spec["allow_unverified"] = True  # explicit opt-in for this argument-rendering test
    monkeypatch.setattr(adapter, "executable", lambda _spec: ["codex"])
    run = {
        "model_id": "model-id",
        "effort": "medium",
        "approval": "workspace",
        "activation": "activation text",
        "session_ref": "thread-id" if resume else None,
    }

    argv = adapter.argv(spec, run, config["hub_url"], "")

    settings = [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == "-c"]
    assert "approval_policy=never" in settings
    assert "mcp_servers.hub.default_tools_approval_mode=approve" in settings


@pytest.mark.parametrize("resume", [False, True])
def test_claude_argv_passes_the_catalog_effort_for_run_and_resume(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    """The Claude CLI ignores the catalog effort unless --effort is passed; every session start sends it."""
    config: dict[str, Any] = yaml.safe_load((ROOT / "examples" / "runner" / "runner.yaml").read_text())
    spec = config["adapters"]["claude_cli"]
    spec["allow_unverified"] = True  # explicit opt-in for this argument-rendering test
    monkeypatch.setattr(adapter, "executable", lambda _spec: ["claude"])
    run = {
        "model_id": "model-id",
        "effort": "high",
        "approval": "workspace",
        "activation": "activation text",
        "session_ref": "session-id" if resume else None,
    }

    argv = adapter.argv(spec, run, config["hub_url"], "")

    assert any(argv[i : i + 2] == ["--effort", "high"] for i in range(len(argv)))


@pytest.mark.parametrize("name", ["claude_cli", "codex_cli", "antigravity_assisted"])
def test_unverified_template_is_denied_by_default(name: str) -> None:
    config: dict[str, Any] = yaml.safe_load((ROOT / "examples" / "runner" / "runner.yaml").read_text())
    assert config["allow_unverified"] is False
    spec = {**config["adapters"][name], "allow_unverified": config["allow_unverified"]}
    with pytest.raises(ValueError, match="adapter is unverified"):
        adapter.argv(spec, {"approval": "read_only"}, config["hub_url"], "")
