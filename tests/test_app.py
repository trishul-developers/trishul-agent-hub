"""Acceptance check A0.6: FastAPI application and /health endpoint."""

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import trishul_agent_hub
from trishul_agent_hub.app import create_app
from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.settings import HubSettings

TRISHUL_DIR = Path(__file__).resolve().parent.parent / "examples" / "trishul"


@pytest.fixture(autouse=True)
def isolate_env_and_cwd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate working directory and clear ambient HUB_* env vars before each test."""
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ.keys()):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


def test_health_endpoint() -> None:
    config = load_project(TRISHUL_DIR)
    settings = HubSettings(project_dir=TRISHUL_DIR)
    app = create_app(settings, config)
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 200

    data = response.json()
    assert set(data.keys()) == {"status", "version", "project", "config_hash", "database"}
    assert data["status"] == "ok"
    assert data["version"] == trishul_agent_hub.__version__
    assert data["project"] == config.project.name
    assert data["config_hash"] == compute_config_hash(config)
    assert data["database"] is None


def test_no_extra_routes_exposed() -> None:
    from starlette.routing import Route

    config = load_project(TRISHUL_DIR)
    settings = HubSettings(project_dir=TRISHUL_DIR)
    app = create_app(settings, config)

    docs_routes = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
    non_docs_routes = {
        route.path for route in app.routes if isinstance(route, Route) and route.path not in docs_routes
    }
    assert non_docs_routes == {"/health"}


def test_config_hash_computed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify compute_config_hash is evaluated at app creation time, not per request."""
    config = load_project(TRISHUL_DIR)
    settings = HubSettings(project_dir=TRISHUL_DIR)
    app = create_app(settings, config)
    client = TestClient(app)

    calls = 0
    import trishul_agent_hub.app

    original_hash = compute_config_hash(config)

    def fail_if_called(*args: object, **kwargs: object) -> str:
        nonlocal calls
        calls += 1
        return "unexpected_hash"

    monkeypatch.setattr(trishul_agent_hub.app, "compute_config_hash", fail_if_called)

    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["config_hash"] == original_hash
    assert calls == 0
