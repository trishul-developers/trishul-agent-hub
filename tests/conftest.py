"""Shared fixtures: a real hub under uvicorn for tests of the `thub` REST client."""

import socket
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from trishul_agent_hub.app import create_app
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.settings import load_settings
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import DB_FILENAME


def free_port() -> int:
    """A loopback port nothing listens on right now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Point the data folder at a per-test directory so no test writes into the real profile."""
    home = tmp_path_factory.mktemp("agent-hub-home")
    monkeypatch.setenv("AGENT_HUB_HOME", str(home))
    return home


TRISHUL_DIR = Path(__file__).resolve().parent.parent / "examples" / "trishul"


@pytest.fixture
def hub_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Path], int]]:
    """Return ``start(data_dir)``: serve the initialized ``data_dir`` and point `thub` at it.

    ``thub init`` must already have run. The call sets ``HUB_PORT`` for the test and returns
    the port; servers and stores are stopped at teardown.
    """
    from tests.mcp.conftest import LiveServer

    running: list[tuple[LiveServer, Store]] = []

    def start(data_dir: Path) -> int:
        settings = load_settings(cli={"data_dir": data_dir, "project_dir": TRISHUL_DIR}, env={})
        store = Store(data_dir / DB_FILENAME)
        server = LiveServer(create_app(settings, load_project(TRISHUL_DIR), store=store)).start()
        running.append((server, store))
        monkeypatch.setenv("HUB_PORT", str(server.port))
        return server.port

    yield start
    for server, store in running:
        server.stop()
        store.close()
