"""hubctl management writes go through REST with a retained pending issuance; init is exclusive."""

import json
import os
import socket
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import trishul_agent_hub.cli as cli
from tests.conftest import TRISHUL_DIR
from tests.token_files import read_bootstrap_tokens
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.cli import HubRequestError, _process_lock, hubctl_main
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.errors import Unauthenticated
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import DB_FILENAME


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


def _init(data: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
    tokens = read_bootstrap_tokens()
    monkeypatch.setenv("HUB_TOKEN", tokens["owner"])
    capsys.readouterr()


def _add(data: Path, tokens: Path, name: str = "worker-1") -> list[str]:
    args = ["agent", "add", name, "--provider", "claude", "--role", "core-engineer"]
    return [*args, "--project-dir", str(TRISHUL_DIR), "--data-dir", str(data), "--tokens-dir", str(tokens)]


def _pending_files(data: Path) -> list[Path]:
    directory = data / "pending"
    return sorted(directory.glob("*.json")) if directory.exists() else []


def _authenticate(data: Path, token: str) -> str:
    with Store(data / DB_FILENAME) as store:
        return TokenService(store, SystemClock(), IdFactory()).authenticate(token).identity


def _events(data: Path, event_type: str) -> int:
    with Store(data / DB_FILENAME) as store, store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS c FROM events WHERE type = ?", (event_type,))
    assert row is not None
    return int(row["c"])


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_unreachable_hub_keeps_a_private_pending_issuance_that_a_retry_completes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data, tokens = tmp_path / "data", tmp_path / "tokens"
    _init(data, monkeypatch, capsys)
    monkeypatch.setenv("HUB_PORT", str(_free_port()))
    assert hubctl_main(_add(data, tokens)) == 2
    assert "cannot reach the hub" in capsys.readouterr().err
    (pending,) = _pending_files(data)
    record = json.loads(pending.read_text())
    assert record["token"].startswith("hub_") and record["key"]
    if os.name == "posix":
        assert stat.S_IMODE(pending.stat().st_mode) == 0o600
        assert stat.S_IMODE(pending.parent.stat().st_mode) == 0o700
    assert not (tokens / "worker-1").exists()

    hub_server(data)
    assert hubctl_main(_add(data, tokens)) == 0
    out = capsys.readouterr()
    assert (tokens / "worker-1").read_text() == record["token"] + "\n"
    assert record["token"] not in out.out + out.err
    assert _authenticate(data, record["token"]) == "worker-1"
    assert _pending_files(data) == []
    assert not list((data / "pending").glob(".*"))


def test_a_lost_response_is_retried_with_the_same_key_and_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data, tokens = tmp_path / "data", tmp_path / "tokens"
    _init(data, monkeypatch, capsys)
    hub_server(data)
    real = cli._request

    def lose_issue_response(port: int, token: str, method: str, path: str, *rest: Any, **kw: Any) -> Any:
        result = real(port, token, method, path, *rest, **kw)
        if method == "POST" and path.endswith("/token"):
            raise HubRequestError(0, "response lost")
        return result

    monkeypatch.setattr(cli, "_request", lose_issue_response)
    assert hubctl_main(_add(data, tokens)) == 2
    capsys.readouterr()
    (pending,) = _pending_files(data)
    token = json.loads(pending.read_text())["token"]
    assert not (tokens / "worker-1").exists()
    assert _authenticate(data, token) == "worker-1"  # the hub did apply it

    monkeypatch.setattr(cli, "_request", real)
    assert hubctl_main(_add(data, tokens)) == 0
    capsys.readouterr()
    assert (tokens / "worker-1").read_text() == token + "\n"
    assert _authenticate(data, token) == "worker-1"
    assert _pending_files(data) == []
    with Store(data / DB_FILENAME) as store, store.read() as rx:
        rows = rx.fetchall(
            "SELECT 1 FROM events e JOIN nodes n ON n.id = e.entity_id "
            "WHERE e.type IN ('node.created', 'token.issued') AND n.identity = 'worker-1'"
        )
    assert len(rows) == 2  # one creation and one issuance: the retry was a replay


def test_a_replay_after_rotation_does_not_write_a_dead_token(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data, tokens = tmp_path / "data", tmp_path / "tokens"
    _init(data, monkeypatch, capsys)
    hub_server(data)
    real = cli._request

    def lose_issue_response(port: int, token: str, method: str, path: str, *rest: Any, **kw: Any) -> Any:
        result = real(port, token, method, path, *rest, **kw)
        if method == "POST" and path.endswith("/token"):
            raise HubRequestError(0, "response lost")
        return result

    monkeypatch.setattr(cli, "_request", lose_issue_response)
    assert hubctl_main(_add(data, tokens)) == 2
    monkeypatch.setattr(cli, "_request", real)
    (pending,) = _pending_files(data)
    stale = json.loads(pending.read_text())["token"]
    capsys.readouterr()

    assert hubctl_main(["token", "issue", "--identity", "worker-1", "--data-dir", str(data)]) == 0
    fresh = (data / "tokens" / "worker-1.token").read_text().strip()
    capsys.readouterr()
    assert hubctl_main(_add(data, tokens)) == 2
    assert "no longer valid" in capsys.readouterr().err
    assert not (tokens / "worker-1").exists()
    assert _pending_files(data) == []
    with pytest.raises(Unauthenticated):
        _authenticate(data, stale)
    assert _authenticate(data, fresh) == "worker-1"


def test_requests_never_carry_the_new_token_and_a_rejection_discards_the_pending_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data, tokens = tmp_path / "data", tmp_path / "tokens"
    _init(data, monkeypatch, capsys)
    hub_server(data)
    real = cli._request
    seen: list[str] = []

    def spy(port: int, token: str, method: str, path: str, *rest: Any, **kw: Any) -> Any:
        seen.append(repr((method, path, rest, kw)))
        return real(port, token, method, path, *rest, **kw)

    monkeypatch.setattr(cli, "_request", spy)
    bad = _add(data, tokens, "worker-bad")
    bad[bad.index("claude")] = "no-such-provider"
    assert hubctl_main(bad) == 2
    assert "no-such-provider" in capsys.readouterr().err
    assert _pending_files(data) == []  # a definitive rejection leaves nothing to retry

    seen.clear()
    assert hubctl_main(_add(data, tokens)) == 0
    token = (tokens / "worker-1").read_text().strip()
    capsys.readouterr()
    assert seen and all(token not in entry for entry in seen)
    # The verifier is sent, never the plaintext; the key is not derived from the token.
    assert any("verifier" in entry for entry in seen)


def test_a_forbidden_call_keeps_the_pending_file_for_the_right_credential(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data, tokens = tmp_path / "data", tmp_path / "tokens"
    _init(data, monkeypatch, capsys)
    hub_server(data)
    owner = os.environ["HUB_TOKEN"]
    controller = read_bootstrap_tokens()["controller"]
    monkeypatch.setenv("HUB_TOKEN", controller)
    assert hubctl_main(_add(data, tokens)) == 2
    assert "forbidden" in capsys.readouterr().err
    (pending,) = _pending_files(data)
    assert not (tokens / "worker-1").exists()

    monkeypatch.setenv("HUB_TOKEN", owner)
    assert hubctl_main(_add(data, tokens)) == 0
    assert not pending.exists() and (tokens / "worker-1").is_file()


def test_init_is_exclusive_with_a_running_hub(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
    capsys.readouterr()
    with _process_lock(data):
        assert hubctl_main(["init", "--data-dir", str(data)]) == 2
        assert "is using" in capsys.readouterr().err
    assert hubctl_main(["init", "--data-dir", str(data)]) == 0
