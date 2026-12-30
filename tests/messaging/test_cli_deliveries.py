"""`hubctl deliveries status` (H2.06) and the messaging settings."""

from pathlib import Path

import pytest

from tests.delivery_helpers import receive
from tests.messaging.conftest import MsgEnv
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.errors import SettingsError
from trishul_agent_hub.settings import load_settings


def test_deliveries_status_prints_counts_per_recipient_and_state(
    msg_env: MsgEnv, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    env = msg_env
    env.send(env.engineer, "agent.cross-reviewer.1", correlation_id="a")
    env.send(env.engineer, "agent.cross-reviewer.1", correlation_id="b")
    receive(env.deliveries, env.reviewer, max=1)
    code = hubctl_main(["deliveries", "status", "--data-dir", str(tmp_path)])
    out = capsys.readouterr()
    assert code == 0 and out.err == ""
    assert out.out.splitlines() == [
        "agent.cross-reviewer.1 CLAIMED 1",
        "agent.cross-reviewer.1 PENDING 1",
    ]


def test_deliveries_status_without_a_database_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    code = hubctl_main(["deliveries", "status", "--data-dir", str(tmp_path / "missing")])
    out = capsys.readouterr()
    assert code == 2 and "error:" in out.err


def test_messaging_settings_defaults_and_overrides(tmp_path: Path) -> None:
    s = load_settings(env={}, cwd=tmp_path, home=tmp_path)
    assert (s.max_delivery_attempts, s.exchange_limit) == (5, 3)
    s = load_settings(
        env={"HUB_MAX_DELIVERY_ATTEMPTS": "2", "HUB_EXCHANGE_LIMIT": "1"}, cwd=tmp_path, home=tmp_path
    )
    assert (s.max_delivery_attempts, s.exchange_limit) == (2, 1)
    for name in ("HUB_MAX_DELIVERY_ATTEMPTS", "HUB_EXCHANGE_LIMIT"):
        with pytest.raises(SettingsError):
            load_settings(env={name: "0"}, cwd=tmp_path, home=tmp_path)
