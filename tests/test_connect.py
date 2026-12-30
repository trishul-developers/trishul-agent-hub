"""M2 `thub connect`: the planned config writes, idempotency, no token in any written file, and the bridge."""

import json
import os
import tomllib
from pathlib import Path

import pytest

from trishul_agent_hub import cli as hub_cli
from trishul_agent_hub import lifecycle
from trishul_agent_hub.auth.tokens import generate_token
from trishul_agent_hub.bridge import client_timeout_seconds
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.connect import (
    ConnectError,
    Target,
    apply_change,
    bridge_command,
    helper_command,
    load_targets,
    mcp_url,
    owner_token_file,
    plan_change,
    token_file,
)
from trishul_agent_hub.settings import HubSettings


@pytest.fixture(autouse=True)
def _hub_registers_every_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """No hub runs in these tests: each token file counts as still registered unless a test says otherwise."""
    monkeypatch.setattr(hub_cli, "_token_is_registered", lambda port, token, app: True)


def _targets_file(tmp_path: Path) -> Path:
    targets = tmp_path / "targets.yaml"
    targets.write_text(
        "targets:\n"
        f"  claude-code:\n    file: {(tmp_path / 'claude.json').as_posix()}\n"
        "    writer: json-headers-helper\n    provider: claude\n"
        f"  codex:\n    file: {(tmp_path / 'codex' / 'config.toml').as_posix()}\n"
        "    writer: toml-headers-helper\n    provider: codex\n"
        f"  antigravity:\n    file: {(tmp_path / 'mcp_config.json').as_posix()}\n"
        "    writer: json-stdio\n    provider: antigravity\n",
        encoding="utf-8",
    )
    return targets


def _data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "home" / "hub"
    data.mkdir(parents=True, exist_ok=True)
    return data


def _connect(tmp_path: Path, app: str, *extra: str) -> int:
    return hubctl_main(
        [
            "connect",
            app,
            "--targets",
            str(_targets_file(tmp_path)),
            "--data-dir",
            str(_data_dir(tmp_path)),
            *extra,
        ]
    )


def test_dry_run_writes_nothing_and_contacts_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _connect(tmp_path, "claude-code", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "would create" in out and "would issue the credential of claude-code" in out
    assert not (tmp_path / "claude.json").exists()
    assert not token_file(_data_dir(tmp_path), "claude-code").exists()


def test_the_owner_token_comes_from_the_env_override_or_the_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data_dir(tmp_path)
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    assert hub_cli._owner_token(data) == ""
    owner_token_file(data).parent.mkdir(parents=True)
    owner_token_file(data).write_text("from-file\n", encoding="utf-8")
    assert hub_cli._owner_token(data) == "from-file"
    monkeypatch.setenv("HUB_TOKEN", "from-env")
    assert hub_cli._owner_token(data) == "from-env"


def test_connect_without_any_owner_token_says_how_to_get_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("HUB_TOKEN", raising=False)

    assert _connect(tmp_path, "claude-code") == 2

    err = capsys.readouterr().err
    assert "no owner token" in err and "thub init" in err
    assert not (tmp_path / "claude.json").exists()


def test_json_headers_helper_is_idempotent_and_holds_no_token(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token = generate_token()
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(token + "\n", encoding="utf-8")
    existing = {"numStartupCount": 3, "mcpServers": {"other": {"type": "stdio", "command": "x"}}}
    (tmp_path / "claude.json").write_text(json.dumps(existing), encoding="utf-8")

    assert _connect(tmp_path, "claude-code") == 0
    written = (tmp_path / "claude.json").read_text(encoding="utf-8")
    document = json.loads(written)
    assert document["numStartupCount"] == 3
    assert document["mcpServers"]["other"] == {"type": "stdio", "command": "x"}
    hub = document["mcpServers"]["hub"]
    assert hub["type"] == "http" and hub["url"].startswith("http://127.0.0.1:")
    assert hub["url"].endswith("/mcp")
    assert "app-header claude-code" in hub["headersHelper"]
    assert token not in written
    assert (tmp_path / "claude.json.hub-backup").exists()

    assert _connect(tmp_path, "claude-code") == 0
    assert (tmp_path / "claude.json").read_text(encoding="utf-8") == written
    assert (tmp_path / "claude.json.hub-backup").exists()


def test_toml_table_is_replaced_in_place_and_stays_valid(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "codex").parent.mkdir(parents=True)
    token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        'model = "gpt-x"\n\n[mcp_servers.hub]\nurl = "http://old"\n\n[mcp_servers.other]\ncommand = "y"\n',
        encoding="utf-8",
    )

    assert _connect(tmp_path, "codex") == 0
    text = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt-x"
    assert parsed["mcp_servers"]["other"] == {"command": "y"}
    assert parsed["mcp_servers"]["hub"]["url"].endswith("/mcp")
    assert "app-header codex" in parsed["mcp_servers"]["hub"]["http_headers_helper"]
    assert text.count("[mcp_servers.hub]") == 1


def test_a_stale_bearer_key_is_removed_and_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "codex").parent.mkdir(parents=True)
    token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[mcp_servers.hub]\nurl = "http://old"\nbearer_token_env_var = "OLD_HUB_TOKEN"\n'
        "startup_timeout_sec = 20\n",
        encoding="utf-8",
    )

    assert _connect(tmp_path, "codex") == 0

    hub = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["hub"]
    assert "bearer_token_env_var" not in hub
    assert hub["startup_timeout_sec"] == 20
    assert "app-header codex" in hub["http_headers_helper"]
    assert "removes bearer_token_env_var from the hub entry" in capsys.readouterr().out


def test_an_authorization_header_in_the_hub_entry_is_refused_and_left_alone(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "codex").parent.mkdir(parents=True)
    token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    original = (
        '[mcp_servers.hub]\nurl = "http://old"\n\n'
        '[mcp_servers.hub.env_http_headers]\nauthorization = "HUB_AUTH"\n'
    )
    config.write_text(original, encoding="utf-8")

    assert _connect(tmp_path, "codex") == 2
    assert config.read_text(encoding="utf-8") == original


def test_stdio_config_points_at_the_bridge_and_holds_no_token(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token = generate_token()
    token_file(data, "antigravity").parent.mkdir(parents=True)
    token_file(data, "antigravity").write_text(token + "\n", encoding="utf-8")

    assert _connect(tmp_path, "antigravity") == 0
    text = (tmp_path / "mcp_config.json").read_text(encoding="utf-8")
    entry = json.loads(text)["mcpServers"]["hub"]
    assert "bridge" in entry["args"] and "antigravity" in entry["args"]
    assert entry["args"][-2:] == ["--data-dir", str(data)]
    assert token not in text


def test_an_unparseable_existing_file_is_refused_and_left_alone(tmp_path: Path) -> None:
    targets = load_targets(_targets_file(tmp_path))
    (tmp_path / "claude.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ConnectError, match="not valid JSON"):
        plan_change(targets["claude-code"], mcp_url(8000), client_timeout_seconds(900))
    assert (tmp_path / "claude.json").read_text(encoding="utf-8") == "{not json"


def test_load_targets_refuses_an_unknown_writer(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("targets:\n  x:\n    file: a\n    writer: nope\n    provider: p\n", encoding="utf-8")
    with pytest.raises(ConnectError, match="unknown writer"):
        load_targets(bad)


def test_apply_change_keeps_one_backup_and_skips_unchanged(tmp_path: Path) -> None:
    targets = load_targets(_targets_file(tmp_path))
    target = targets["antigravity"]
    apply_change(plan_change(target, mcp_url(8000), client_timeout_seconds(900)))
    first = target.path.read_text(encoding="utf-8")
    again = plan_change(target, mcp_url(8000), client_timeout_seconds(900))
    assert again.action == "unchanged"
    apply_change(again)
    assert target.path.read_text(encoding="utf-8") == first


def _connect_codex(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    if not token_file(data, "codex").exists():
        token_file(data, "codex").parent.mkdir(parents=True, exist_ok=True)
        token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    targets = _targets_file(tmp_path)
    assert hubctl_main(["connect", "codex", "--targets", str(targets), "--data-dir", str(data)]) == 0


def test_toml_edit_keeps_multiline_values_and_lookalike_lines(tmp_path: Path) -> None:
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    original = (
        'model = "gpt-x"\n'
        'developer_instructions = """\n'
        "[mcp_servers.hub]\n"
        "a line inside a string, not a table\n"
        '"""\n'
        "\n"
        "[mcp_servers.other]\n"
        "args = [\n"
        '  "--flag",\n'
        '  "[not a header]",\n'
        "]\n"
        "\n"
        "[mcp_servers.hub]\n"
        'url = "http://old"\n'
        "startup_timeout_sec = 20\n"
        "\n"
        "[profiles.fast]\n"
        'model = "small"\n'
    )
    config.write_text(original, encoding="utf-8")

    _connect_codex(tmp_path)

    text = config.read_text(encoding="utf-8")
    parsed, before = tomllib.loads(text), tomllib.loads(original)
    assert parsed["developer_instructions"] == before["developer_instructions"]
    assert parsed["mcp_servers"]["other"] == before["mcp_servers"]["other"]
    assert parsed["profiles"] == before["profiles"]
    hub = parsed["mcp_servers"]["hub"]
    assert hub["startup_timeout_sec"] == 20
    assert hub["url"].endswith("/mcp") and "app-header codex" in hub["http_headers_helper"]
    # Two lines read exactly "[mcp_servers.hub]": the one inside the string (kept) and the real table.
    assert text.count("\n[mcp_servers.hub]\n") == 2


def test_nested_hub_env_table_survives_and_old_transport_keys_are_dropped(tmp_path: Path) -> None:
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(
        '[mcp_servers.hub]\ncommand = "old"\nargs = ["x"]\nenabled = true\n\n'
        '[mcp_servers.hub.env]\nurl = "keep-me"\nHUB_NOTE = "x"\n',
        encoding="utf-8",
    )

    _connect_codex(tmp_path)

    hub = tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["hub"]
    assert hub["env"] == {"url": "keep-me", "HUB_NOTE": "x"}
    assert hub["enabled"] is True
    assert "command" not in hub and "args" not in hub
    assert hub["url"].endswith("/mcp") and hub["tool_timeout_sec"] == client_timeout_seconds(900)


@pytest.mark.parametrize(
    "text",
    [
        'mcp_servers = { hub = { url = "http://old" } }\n',
        '[[mcp_servers.hub]]\nurl = "http://old"\n',
    ],
)
def test_a_hub_entry_written_another_way_is_refused_and_left_alone(tmp_path: Path, text: str) -> None:
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(text, encoding="utf-8")
    targets = load_targets(_targets_file(tmp_path))

    with pytest.raises(ConnectError):
        plan_change(targets["codex"], mcp_url(8000), client_timeout_seconds(900))
    assert config.read_text(encoding="utf-8") == text


def test_the_backup_keeps_the_first_version_and_user_edits_survive_a_rerun(tmp_path: Path) -> None:
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    original = 'model = "gpt-x"\n\n[mcp_servers.other]\ncommand = "y"\n'
    config.write_text(original, encoding="utf-8")
    backup = config.with_name(config.name + ".hub-backup")

    _connect_codex(tmp_path)
    assert backup.read_text(encoding="utf-8") == original
    config.write_text('approval_policy = "never"\n' + config.read_text(encoding="utf-8"), encoding="utf-8")
    _connect_codex(tmp_path)

    assert backup.read_text(encoding="utf-8") == original
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["approval_policy"] == "never"
    assert parsed["mcp_servers"]["other"] == {"command": "y"}
    assert "http_headers_helper" in parsed["mcp_servers"]["hub"]


def test_the_codex_entry_carries_the_tool_timeout_of_the_wait_cap(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "codex").parent.mkdir(parents=True, exist_ok=True)
    token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    settings = HubSettings(data_dir=data, port=8000, inbox_wait_max_seconds=20)

    hub_cli._connect_app(settings, load_targets(_targets_file(tmp_path))["codex"], dry_run=False)

    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["hub"]["tool_timeout_sec"] == 80


def test_the_codex_entry_defaults_to_the_owner_wait_cap_plus_a_minute(tmp_path: Path) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "codex").parent.mkdir(parents=True, exist_ok=True)
    token_file(data, "codex").write_text(generate_token() + "\n", encoding="utf-8")
    config = tmp_path / "codex" / "config.toml"
    config.parent.mkdir(parents=True)
    target = load_targets(_targets_file(tmp_path))["codex"]

    hub_cli._connect_app(HubSettings(data_dir=data, port=8000), target, dry_run=False)

    assert tomllib.loads(config.read_text(encoding="utf-8"))["mcp_servers"]["hub"]["tool_timeout_sec"] == 960


def test_bridge_and_app_header_read_the_data_home_from_any_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    data = home / "hub"
    data.mkdir(parents=True)
    (data / "hub.toml").write_text("port = 8123\ninbox_wait_max_seconds = 20\n", encoding="utf-8")
    token = generate_token()
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(token + "\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_HUB_HOME", str(home))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    relayed: list[tuple[str, str, int]] = []
    monkeypatch.setattr(
        hub_cli, "relay", lambda stdin, stdout, url, bearer, timeout: relayed.append((url, bearer, timeout))
    )

    assert hubctl_main(["app-header", "claude-code"]) == 0
    assert json.loads(capsys.readouterr().out) == {"Authorization": f"Bearer {token}"}
    assert hubctl_main(["bridge", "claude-code"]) == 0
    assert relayed == [(mcp_url(8123), token, 80)]


def test_repeated_up_reconnects_after_the_registration_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(generate_token() + "\n", encoding="utf-8")
    registered = {"now": True}
    monkeypatch.setattr(hub_cli, "_token_is_registered", lambda port, token, app: registered["now"])
    monkeypatch.setattr(lifecycle, "fetch_health", lambda port: {"status": "ok"})
    issued: list[str] = []

    def fake_issue(port: int, data_dir: Path, app: str, provider: str, token_path: Path) -> None:
        issued.append(app)
        token_path.write_text(generate_token() + "\n", encoding="utf-8")

    monkeypatch.setattr(hub_cli, "_issue_app_token", fake_issue)
    target = Target("claude-code", tmp_path / "claude.json", "json-headers-helper", "claude")
    layout = lifecycle.Layout.from_home(data.parent)
    layout.runner.mkdir(parents=True)
    lifecycle.write_pid(layout.hub_pid, os.getpid())
    lifecycle.write_pid(layout.runner_pid, os.getpid())

    def connect(settings: HubSettings) -> list[str]:
        return hub_cli._connect_targets(settings, {"claude-code": target})

    assert lifecycle.up(layout, connect_targets=connect) == 0
    assert issued == []
    registered["now"] = False
    assert lifecycle.up(layout, connect_targets=connect) == 0
    assert issued == ["claude-code"]
    assert "claude-code: wrote token" in capsys.readouterr().out
    registered["now"] = True
    assert lifecycle.up(layout, connect_targets=connect) == 0
    assert issued == ["claude-code"]


def test_a_token_the_hub_no_longer_registers_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _data_dir(tmp_path)
    stale = generate_token()
    fresh = generate_token()
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(stale + "\n", encoding="utf-8")
    checked: list[str] = []

    def not_registered(port: int, token: str, app: str) -> bool:
        checked.append(token)
        return False

    issued: list[tuple[str, str]] = []

    def fake_issue(port: int, data_dir: Path, app: str, provider: str, token_path: Path) -> None:
        issued.append((app, provider))
        token_path.write_text(fresh + "\n", encoding="utf-8")

    monkeypatch.setattr(hub_cli, "_token_is_registered", not_registered)
    monkeypatch.setattr(hub_cli, "_issue_app_token", fake_issue)

    assert _connect(tmp_path, "claude-code") == 0
    assert checked == [stale]
    assert issued == [("claude-code", "claude")]
    assert token_file(data, "claude-code").read_text(encoding="utf-8").strip() == fresh
    assert stale not in (tmp_path / "claude.json").read_text(encoding="utf-8")


def test_a_registered_token_is_reused_without_issuing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(generate_token() + "\n", encoding="utf-8")

    def must_not_issue(*args: object) -> None:
        raise AssertionError("a registered token must not be issued again")

    monkeypatch.setattr(hub_cli, "_issue_app_token", must_not_issue)
    assert _connect(tmp_path, "claude-code") == 0
    assert "is registered; reusing" in capsys.readouterr().out


def test_an_unreachable_hub_leaves_the_client_config_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _data_dir(tmp_path)
    token_file(data, "claude-code").parent.mkdir(parents=True)
    token_file(data, "claude-code").write_text(generate_token() + "\n", encoding="utf-8")

    def unreachable(port: int, token: str, app: str) -> bool:
        raise hub_cli.HubRequestError(0, "cannot reach the hub at 127.0.0.1:1")

    monkeypatch.setattr(hub_cli, "_token_is_registered", unreachable)
    assert _connect(tmp_path, "claude-code") == 2
    assert "cannot reach the hub" in capsys.readouterr().err
    assert not (tmp_path / "claude.json").exists()


def test_connect_targets_reports_each_failing_app_and_connects_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    data = _data_dir(tmp_path)
    token_file(data, "antigravity").parent.mkdir(parents=True)
    token_file(data, "antigravity").write_text(generate_token() + "\n", encoding="utf-8")
    settings = HubSettings(data_dir=data, port=8000)

    lines = hub_cli._connect_targets(settings, load_targets(_targets_file(tmp_path)))

    assert any(
        line.startswith("warning: claude-code is not connected") and "HUB_TOKEN" in line for line in lines
    )
    assert any(line.startswith("warning: codex is not connected") for line in lines)
    assert not (tmp_path / "claude.json").exists()
    assert "warning" not in " ".join(line for line in lines if line.startswith("antigravity"))
    assert json.loads((tmp_path / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["hub"]


def test_the_packaged_targets_name_the_claude_desktop_package() -> None:
    assert hub_cli._packaged_msix_packages() == ["Claude_"]


def test_helper_command_and_bridge_command_propagate_data_dir(tmp_path: Path) -> None:
    # Omitted / None
    cmd_none = helper_command("test-app")
    assert "--data-dir" not in cmd_none
    bridge_none = bridge_command("test-app")
    assert "--data-dir" not in bridge_none
    assert bridge_none[-2:] == ["bridge", "test-app"]

    # Explicit Path
    custom_dir = tmp_path / "custom_data"
    cmd_path = helper_command("test-app", data_dir=custom_dir)
    assert "--data-dir" in cmd_path and str(custom_dir) in cmd_path
    bridge_path = bridge_command("test-app", data_dir=custom_dir)
    assert bridge_path[-2:] == ["--data-dir", str(custom_dir)]

    # Explicit str
    cmd_str = helper_command("test-app", data_dir=str(custom_dir))
    assert "--data-dir" in cmd_str and str(custom_dir) in cmd_str
    bridge_str = bridge_command("test-app", data_dir=str(custom_dir))
    assert bridge_str[-2:] == ["--data-dir", str(custom_dir)]


def test_plan_change_propagates_data_dir(tmp_path: Path) -> None:
    targets = load_targets(_targets_file(tmp_path))
    custom_dir = tmp_path / "custom_dir"

    # With data_dir None
    change_json_helper_none = plan_change(
        targets["claude-code"], mcp_url(8000), client_timeout_seconds(900), data_dir=None
    )
    assert "--data-dir" not in change_json_helper_none.text

    change_stdio_none = plan_change(
        targets["antigravity"], mcp_url(8000), client_timeout_seconds(900), data_dir=None
    )
    stdio_doc_none = json.loads(change_stdio_none.text)
    assert "--data-dir" not in stdio_doc_none["mcpServers"]["hub"]["args"]

    change_toml_none = plan_change(
        targets["codex"], mcp_url(8000), client_timeout_seconds(900), data_dir=None
    )
    assert "--data-dir" not in change_toml_none.text

    # With explicit data_dir
    change_json_helper = plan_change(
        targets["claude-code"], mcp_url(8000), client_timeout_seconds(900), data_dir=custom_dir
    )
    json_doc = json.loads(change_json_helper.text)
    helper = json_doc["mcpServers"]["hub"]["headersHelper"]
    assert "--data-dir" in helper
    assert str(custom_dir) in helper

    change_stdio = plan_change(
        targets["antigravity"], mcp_url(8000), client_timeout_seconds(900), data_dir=custom_dir
    )
    stdio_doc = json.loads(change_stdio.text)
    args = stdio_doc["mcpServers"]["hub"]["args"]
    assert args[-2:] == ["--data-dir", str(custom_dir)]

    change_toml = plan_change(
        targets["codex"], mcp_url(8000), client_timeout_seconds(900), data_dir=custom_dir
    )
    toml_doc = tomllib.loads(change_toml.text)
    toml_helper = toml_doc["mcp_servers"]["hub"]["http_headers_helper"]
    assert "--data-dir" in toml_helper
    assert str(custom_dir) in toml_helper
