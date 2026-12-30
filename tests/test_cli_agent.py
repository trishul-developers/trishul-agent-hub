"""Acceptance tests for `hubctl agent add` and `hubctl agent env` (P5)."""

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.token_files import read_bootstrap_tokens
from trishul_agent_hub.auth.tokens import hash_token
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import DB_FILENAME

TRISHUL_DIR = Path(__file__).resolve().parent.parent / "examples" / "trishul"


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


def _get_tokens(data_dir: Path) -> dict[str, str]:
    return read_bootstrap_tokens()


def _run(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = hubctl_main(args)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_agent_add_writes_0600_token_file_and_snippets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, out, err = _run(
        [
            "agent",
            "add",
            "worker-1",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 0, f"agent add failed: {err}"
    assert err == ""

    # Verify token file exists
    token_file = tokens_dir / "worker-1"
    assert token_file.is_file()

    # Permissions 0600 on POSIX
    if sys.platform != "win32":
        mode = stat.S_IMODE(token_file.stat().st_mode)
        assert mode == 0o600

    token = token_file.read_text(encoding="utf-8").strip()
    assert token.startswith("hub_")
    assert len(token) > 20

    # Never print the token to stdout or stderr
    assert token not in out
    assert token not in err

    # Snippets must contain ${AGENT_HUB_TOKEN} and file path and 127.0.0.1
    assert "${AGENT_HUB_TOKEN}" in out
    assert str(token_file) in out
    assert "127.0.0.1" in out
    assert "localhost" not in out

    # Verify node recorded in store with correct token hash
    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE identity = 'worker-1'")
        assert row is not None
        assert row["kind"] == "specialist"
        assert row["provider"] == "claude"
        assert row["role"] == "core-engineer"
        assert row["token_sha256"] == hash_token(token)


def test_agent_add_hub_token_unset(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()

    code, _out, err = _run(
        [
            "agent",
            "add",
            "worker-unset",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 2
    assert "error: set HUB_TOKEN to the owner token" in err
    assert not (tokens_dir / "worker-unset").exists()

    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE identity = 'worker-unset'")
        assert row is None


def test_agent_add_hub_token_invalid(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    monkeypatch.setenv("HUB_TOKEN", "hub_not_a_valid_token_xyz")

    code, _out, err = _run(
        [
            "agent",
            "add",
            "worker-invalid",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 2
    assert "error: HUB_TOKEN is not a valid token" in err
    assert not (tokens_dir / "worker-invalid").exists()

    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE identity = 'worker-invalid'")
        assert row is None


def test_agent_add_hub_token_forbidden(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["controller"])

    code, _out, err = _run(
        [
            "agent",
            "add",
            "worker-forbidden",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 2
    assert "error: forbidden:" in err
    assert not (tokens_dir / "worker-forbidden").exists()

    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE identity = 'worker-forbidden'")
        assert row is None


def test_agent_add_unknown_provider_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, _out, err = _run(
        [
            "agent",
            "add",
            "worker-bad-provider",
            "--provider",
            "non-existent-provider",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 2
    assert "error:" in err
    assert "provider 'non-existent-provider' is not in the project configuration" in err
    assert not (tokens_dir / "worker-bad-provider").exists()


def test_agent_add_unknown_role_rejected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, _out, err = _run(
        [
            "agent",
            "add",
            "worker-bad-role",
            "--provider",
            "claude",
            "--role",
            "non-existent-role",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 2
    assert "error:" in err
    assert "role 'non-existent-role' is not in the project configuration" in err
    assert not (tokens_dir / "worker-bad-role").exists()


def test_agent_env_shows_command_not_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, _out, _err = _run(
        [
            "agent",
            "add",
            "worker-env-test",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 0

    token_file = tokens_dir / "worker-env-test"
    token = token_file.read_text(encoding="utf-8").strip()

    # Now run agent env
    code, out, err = _run(
        [
            "agent",
            "env",
            "worker-env-test",
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 0
    assert err == ""
    # Must never print the token
    assert token not in out
    expected_command = f'export AGENT_HUB_TOKEN="$(cat {token_file})"'
    assert out.strip() == expected_command


def test_agent_env_without_hub_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    tokens_dir = tmp_path / "tokens"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, _out, _err = _run(
        [
            "agent",
            "add",
            "worker-no-env",
            "--provider",
            "claude",
            "--role",
            "core-engineer",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 0

    token_file = tokens_dir / "worker-no-env"
    assert token_file.is_file()

    # Unset HUB_TOKEN and verify agent env works without it
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    code, out, err = _run(
        [
            "agent",
            "env",
            "worker-no-env",
            "--tokens-dir",
            str(tokens_dir),
        ],
        capsys,
    )
    assert code == 0
    assert err == ""
    expected_command = f'export AGENT_HUB_TOKEN="$(cat {token_file})"'
    assert out.strip() == expected_command


def test_agent_add_default_tokens_dir_and_kind(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    home_dir = tmp_path / "home"
    monkeypatch.setenv("AGENT_HUB_HOME", str(home_dir))
    data_dir = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)

    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])

    code, _out, _err = _run(
        [
            "agent",
            "add",
            "orchestrator-1",
            "--provider",
            "claude",
            "--role",
            "controller",
            "--kind",
            "orchestrator",
            "--project-dir",
            str(TRISHUL_DIR),
            "--data-dir",
            str(data_dir),
        ],
        capsys,
    )
    assert code == 0
    default_token_file = home_dir / "tokens" / "orchestrator-1"
    assert default_token_file.is_file()

    # Verify node kind in store is orchestrator
    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE identity = 'orchestrator-1'")
        assert row is not None
        assert row["kind"] == "orchestrator"

    # Verify agent env with default tokens dir
    code, env_out, _err = _run(["agent", "env", "orchestrator-1"], capsys)
    assert code == 0
    assert env_out.strip() == f'export AGENT_HUB_TOKEN="$(cat {default_token_file})"'


def test_agent_bind_gives_the_controller_node_an_agent_row(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)
    tokens = _get_tokens(data_dir)
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])
    args = ["agent", "bind", "controller", "--profile", "claude-sonnet-5.5-medium", "--mode", "interactive"]

    code, out, err = _run([*args, "--role", "controller", "--data-dir", str(data_dir)], capsys)

    assert code == 0, err
    assert "bound controller" in out and tokens["owner"] not in out
    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone(
            "SELECT a.profile, a.mode, a.status, n.provider, n.role FROM agents a "
            "JOIN nodes n ON n.id = a.node_id WHERE n.identity = 'controller'"
        )
    assert row is not None
    assert tuple(row) == ("claude-sonnet-5.5-medium", "interactive", "active", "claude", "controller")

    again, _out, again_err = _run([*args, "--data-dir", str(data_dir)], capsys)
    assert again != 0 and again_err


def test_agent_bind_refuses_a_profile_outside_the_roles_pool_and_needs_the_owner_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    hub_server(data_dir)
    tokens = _get_tokens(data_dir)
    base = ["agent", "bind", "controller", "--mode", "interactive", "--data-dir", str(data_dir)]

    monkeypatch.setenv("HUB_TOKEN", tokens["controller"])
    forbidden, _o, forbidden_err = _run(
        [*base, "--profile", "claude-sonnet-5.5-medium", "--role", "controller"], capsys
    )
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])
    wrong_pool, _o2, wrong_err = _run(
        [*base, "--profile", "claude-haiku-5.5-low", "--role", "controller"], capsys
    )

    assert forbidden != 0 and "forbidden" in forbidden_err.lower()
    assert wrong_pool != 0 and wrong_err
    with Store(data_dir / DB_FILENAME) as store, store.read() as rx:
        assert rx.fetchone("SELECT 1 FROM agents") is None
