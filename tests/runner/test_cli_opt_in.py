"""Legacy runner configuration alone cannot opt into unverified execution."""

from typing import Any

import pytest

from trishul_agent_hub.runner import cli


@pytest.mark.parametrize("explicit", [False, True])
def test_unverified_override_requires_a_process_flag(monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    seen: list[bool] = []

    class FakeRunner:
        def __init__(self, config: dict[str, Any]) -> None:
            seen.append(config["allow_unverified"])

        def run(self) -> None:
            pass

    monkeypatch.setattr(cli, "load_config", lambda _path: {"allow_unverified": True})
    monkeypatch.setattr(cli, "Runner", FakeRunner)
    monkeypatch.setattr(cli.signal, "signal", lambda *_args: None)
    args = ["run", "--allow-unverified-adapters"] if explicit else ["run"]
    assert cli.runner_main(args) == 0
    assert seen == [explicit]
