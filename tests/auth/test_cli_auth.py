"""A2.10 and H2.02 CLI: hubctl init, node create, token issue and revoke."""

import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.token_files import read_bootstrap_tokens, tokens_dir
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.errors import Unauthenticated
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import DB_FILENAME

TRISHUL_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "trishul"
IDENTITIES = {"owner", "controller", "runtime"}  # no gateway node since PLAN_V2 section 5.8


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


def authenticate(data_dir: Path, token: str) -> str:
    with Store(data_dir / DB_FILENAME) as store:
        return TokenService(store, SystemClock(), IdFactory()).authenticate(token).identity


def test_init_is_idempotent_and_never_prints_tokens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
    first = capsys.readouterr()
    assert str(tokens_dir()) in first.out
    tokens = read_bootstrap_tokens()
    assert set(tokens) == IDENTITIES
    for identity, token in tokens.items():
        assert token.startswith("hub_")
        assert token not in first.out and token not in first.err
        assert authenticate(data, token) == identity
    if os.name == "posix":
        for path in tokens_dir().glob("*.token"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600

    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
    second = capsys.readouterr()
    assert read_bootstrap_tokens() == tokens
    assert not any(t in second.out + second.err for t in tokens.values())
    for identity, token in tokens.items():
        assert authenticate(data, token) == identity


def test_node_create_and_token_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
    tokens = read_bootstrap_tokens()
    capsys.readouterr()
    hub_server(data)
    common = ["--data-dir", str(data)]

    assert (
        hubctl_main(
            [
                "node",
                "create",
                *common,
                "--project-dir",
                str(TRISHUL_DIR),
                "--identity",
                "agent.core-engineer.1",
                "--kind",
                "specialist",
                "--provider",
                "codex",
                "--role",
                "core-engineer",
            ]
        )
        == 2
    )
    assert "HUB_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("HUB_TOKEN", tokens["controller"])
    assert (
        hubctl_main(
            [
                "node",
                "create",
                *common,
                "--project-dir",
                str(TRISHUL_DIR),
                "--identity",
                "agent.core-engineer.1",
                "--kind",
                "specialist",
                "--provider",
                "codex",
                "--role",
                "core-engineer",
            ]
        )
        == 2
    )
    assert "forbidden" in capsys.readouterr().err

    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])
    assert (
        hubctl_main(
            [
                "node",
                "create",
                *common,
                "--project-dir",
                str(TRISHUL_DIR),
                "--identity",
                "agent.core-engineer.1",
                "--kind",
                "specialist",
                "--provider",
                "nope",
                "--role",
                "core-engineer",
            ]
        )
        == 2
    )
    assert "nope" in capsys.readouterr().err
    assert (
        hubctl_main(
            [
                "node",
                "create",
                *common,
                "--project-dir",
                str(TRISHUL_DIR),
                "--identity",
                "agent.core-engineer.1",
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
    capsys.readouterr()

    assert hubctl_main(["token", "issue", *common, "--identity", "agent.core-engineer.1"]) == 0
    out = capsys.readouterr()
    token_path = data / "tokens" / "agent.core-engineer.1.token"
    token = token_path.read_text().strip()
    assert token.startswith("hub_") and str(token_path) in out.out
    assert token not in out.out and token not in out.err
    if os.name == "posix":
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert authenticate(data, token) == "agent.core-engineer.1"

    assert hubctl_main(["token", "revoke", *common, "--identity", "agent.core-engineer.1"]) == 0
    capsys.readouterr()
    with pytest.raises(Unauthenticated):
        authenticate(data, token)
    assert hubctl_main(["token", "issue", *common, "--identity", "missing.node"]) == 2
    assert "missing.node" in capsys.readouterr().err
