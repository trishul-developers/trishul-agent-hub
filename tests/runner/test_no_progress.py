"""No-progress runs delay retries without consuming pending work."""

from pathlib import Path
from threading import Event, Thread
from typing import Any

import pytest

from trishul_agent_hub.runner.service import Runner


def test_no_progress_backoff_and_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = tmp_path / "token"
    token.write_text("runtime")
    config = {
        "hub_url": "http://127.0.0.1:8000",
        "token_file": str(token),
        "data_dir": str(tmp_path),
        "adapters": {},
    }
    runner = Runner(config)
    now = [100.0]
    monkeypatch.setattr("trishul_agent_hub.runner.service.time.monotonic", lambda: now[0])
    mutations = [0]
    starts: list[str] = []

    def request(method: str, path: str, **kwargs: Any) -> Any:
        if path.endswith("/finish"):
            return {"hub_mutations": mutations[0]}
        if path == "catalog":
            return {"files": {"providers.yaml": "providers: {}"}}
        if path == "runner/work":
            return {"agents": [{"agent": "a"}]}
        if path == "runs":
            starts.append(kwargs["json"]["agent"])
            return {"provider": "test"}
        raise AssertionError(path)

    class FakeThread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            return None

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr("trishul_agent_hub.runner.service.threading.Thread", FakeThread)
    runner.request = request  # type: ignore[method-assign]
    for delay in (60, 120, 240, 480, 960, 1800, 1800):
        runner.finish_turn("a", "run", "succeeded")
        runner.poll()
        assert not starts
        now[0] += delay
        runner.poll()
        assert starts.pop() == "a"

    runner.finish_turn("a", "run", "succeeded")
    mutations[0] = 1
    runner.finish_turn("a", "run", "succeeded")
    assert "a" not in runner.backoff
    runner.finish_turn("a", "run", "failed")
    assert runner.backoff["a"][1] == now[0] + 60
    runner.client.close()

    restarted = Runner(config)
    restarted.request = request  # type: ignore[method-assign]
    restarted.poll()
    assert starts == ["a"]
    restarted.client.close()


def test_stalled_finish_does_not_block_other_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token = tmp_path / "token"
    token.write_text("runtime")
    runner = Runner(
        {
            "hub_url": "http://127.0.0.1:8000",
            "token_file": str(token),
            "data_dir": str(tmp_path),
            "adapters": {},
        }
    )
    entered = Event()
    release = Event()
    other_done = Event()
    starts: list[str] = []

    def request(method: str, path: str, **kwargs: Any) -> Any:
        if path == "runs/slow/finish":
            entered.set()
            if not release.wait(5):
                raise AssertionError("test did not release stalled request")
        if path == "catalog":
            return {"files": {"providers.yaml": "providers: {}"}}
        if path == "runner/work":
            return {"agents": [{"agent": "a"}, {"agent": "b"}]}
        if path == "runs":
            starts.append(kwargs["json"]["agent"])
            return {"provider": "test"}
        return {"hub_mutations": 0}

    runner.request = request  # type: ignore[method-assign]
    slow = Thread(target=runner.finish_turn, args=("a", "slow", "succeeded"))

    class FakeThread:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def start(self) -> None:
            return None

        def is_alive(self) -> bool:
            return False

    def poll_other() -> None:
        runner.poll()
        other_done.set()

    fast = Thread(target=poll_other)
    monkeypatch.setattr("trishul_agent_hub.runner.service.threading.Thread", FakeThread)
    slow.start()
    try:
        assert entered.wait(2)
        fast.start()
        assert other_done.wait(2)
        assert starts == ["b"]
    finally:
        release.set()
        slow.join()
        if fast.ident is not None:
            fast.join()
        runner.client.close()
