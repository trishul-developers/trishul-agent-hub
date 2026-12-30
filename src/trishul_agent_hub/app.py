"""FastAPI application factory and health check endpoint."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from starlette.routing import Route

import trishul_agent_hub
from trishul_agent_hub.api.agents import router as agents_router
from trishul_agent_hub.api.artifacts import router as artifacts_router
from trishul_agent_hub.api.catalog import router as catalog_router
from trishul_agent_hub.api.dependencies import current_actor
from trishul_agent_hub.api.errors import register_error_handlers
from trishul_agent_hub.api.escalations import router as escalations_router
from trishul_agent_hub.api.events import router as events_router
from trishul_agent_hub.api.messages import router as messages_router
from trishul_agent_hub.api.messenger import identity_router
from trishul_agent_hub.api.messenger import router as messenger_router
from trishul_agent_hub.api.nodes import router as nodes_router
from trishul_agent_hub.api.reviews import router as reviews_router
from trishul_agent_hub.api.runs import router as runs_router
from trishul_agent_hub.api.tasks import router as tasks_router
from trishul_agent_hub.auth.claim_key import load_or_create_claim_key
from trishul_agent_hub.clock import Clock, SystemClock
from trishul_agent_hub.config.loader import compute_config_hash
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain.catalog import CatalogProvider, ensure_catalog
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.mcp.server import MCP_PATH, McpSurface, build_mcp
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.settings import HubSettings
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import schema_status


def create_app(
    settings: HubSettings,
    config: ProjectConfig,
    *,
    store: Store | None = None,
    clock: Clock | None = None,
    ids: IdFactory | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application for the hub service."""
    effective_clock = clock if clock is not None else SystemClock()
    effective_ids = ids if ids is not None else IdFactory(effective_clock)

    mcp_surface: McpSurface | None = None
    claim_key: bytes | None = None
    provider: CatalogProvider | None = None
    if store is not None:
        # The hub's catalog lives in the store; a configuration passed in is imported only when
        # the store holds no catalog yet (the same path as serve --project-dir, R-P6a-7).
        ensure_catalog(store, effective_clock, effective_ids, config)
        provider = CatalogProvider(store)
        # Loaded once here (created on first start; a damaged key refuses startup) and only ever
        # handed to the delivery services; it is not in the database, logs or events.
        claim_key = load_or_create_claim_key(settings.data_dir)
        DeliveryService(store, effective_clock, effective_ids, claim_key=claim_key).reconcile_claim_tokens()
        mcp_surface = build_mcp(store, effective_clock, effective_ids, settings, provider, claim_key)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if mcp_surface is None:
            yield
            return
        async with mcp_surface.session_manager.run():
            yield

    app = FastAPI(title="Trishul Agent Hub", version=trishul_agent_hub.__version__, lifespan=lifespan)

    register_error_handlers(app)

    app.state.settings = settings
    app.state.catalog = provider
    app.state.clock = effective_clock
    app.state.ids = effective_ids
    app.state.store = store
    app.state.claim_key = claim_key

    startup_config_hash = compute_config_hash(config)

    @app.get("/health")
    def health() -> dict[str, Any]:
        db_info: dict[str, Any] | None = None
        if provider is not None:
            live = provider.current()
            project_name, config_hash = live.config.project.name, live.sha256
        else:
            project_name, config_hash = config.project.name, startup_config_hash
        if store is not None:
            status = schema_status(store)
            with store.read() as rx:
                row = rx.fetchone("PRAGMA journal_mode")
                is_wal = bool(row and row[0].lower() == "wal")
            db_info = {
                "schema_version": status.version,
                "wal": is_wal,
            }

        return {
            "status": "ok",
            "version": trishul_agent_hub.__version__,
            "project": project_name,
            "config_hash": config_hash,
            "database": db_info,
        }

    if store is not None:
        # Every /v1 route authenticates first (H2.01); only /health is open.
        guard = [Depends(current_actor)]
        app.include_router(tasks_router, prefix="/v1", dependencies=guard)
        app.include_router(reviews_router, prefix="/v1", dependencies=guard)
        app.include_router(events_router, prefix="/v1", dependencies=guard)
        app.include_router(artifacts_router, prefix="/v1", dependencies=guard)
        app.include_router(nodes_router, prefix="/v1", dependencies=guard)
        app.include_router(messages_router, prefix="/v1", dependencies=guard)
        app.include_router(messenger_router, prefix="/v1", dependencies=guard)
        app.include_router(identity_router, prefix="/v1")
        app.include_router(escalations_router, prefix="/v1", dependencies=guard)
        app.include_router(catalog_router, prefix="/v1", dependencies=guard)
        app.include_router(agents_router, prefix="/v1", dependencies=guard)
        app.include_router(runs_router, prefix="/v1", dependencies=guard)
        # The MCP endpoint authenticates in its own ASGI middleware (PLAN 3.1).
        assert mcp_surface is not None
        app.router.routes.append(Route(MCP_PATH, endpoint=mcp_surface.app))

    return app
