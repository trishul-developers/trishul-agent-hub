"""Build the MCP server and its authenticated ASGI endpoint (PLAN 3.1)."""

from dataclasses import dataclass

from mcp.server.mcpserver import MCPServer
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.types import ASGIApp

import trishul_agent_hub
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.clock import Clock
from trishul_agent_hub.domain.catalog import CatalogProvider
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.mcp.auth import BearerAuthMiddleware
from trishul_agent_hub.mcp.tools import Services, tool_functions
from trishul_agent_hub.messaging.inbox_wait import InboxSignal
from trishul_agent_hub.settings import HubSettings
from trishul_agent_hub.store.db import Store

MCP_PATH = "/mcp"


@dataclass(frozen=True)
class McpSurface:
    """The authenticated ``/mcp`` ASGI app and the session manager the lifespan must run."""

    app: ASGIApp
    session_manager: StreamableHTTPSessionManager


def build_mcp(
    store: Store,
    clock: Clock,
    ids: IdFactory,
    settings: HubSettings,
    provider: CatalogProvider,
    claim_key: bytes,
) -> McpSurface:
    """Create the MCP server (stateless HTTP, JSON responses) behind the bearer middleware."""
    server = MCPServer("Trishul Agent Hub", version=trishul_agent_hub.__version__)
    inbox = InboxSignal()
    store.add_commit_listener(inbox.notify)
    for name, fn in tool_functions(
        lambda: Services.build(store, clock, ids, settings, provider, claim_key, inbox)
    ).items():
        server.add_tool(fn, name=name)
    inner = server.streamable_http_app(
        streamable_http_path=MCP_PATH, json_response=True, stateless_http=True, host=settings.host
    )
    return McpSurface(
        app=BearerAuthMiddleware(inner, TokenService(store, clock, ids)),
        session_manager=server.session_manager,
    )
