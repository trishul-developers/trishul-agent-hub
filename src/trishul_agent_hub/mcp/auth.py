"""Bearer authentication for the ``/mcp`` endpoint (PLAN 3.1).

The middleware resolves the token with the H2.01 lookup and answers HTTP 401 before any MCP
handling when it is missing, unknown or revoked. The authenticated node is placed in a
``ContextVar`` that the tools read; tools never take an identity argument (hard rule 7).
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from starlette.types import ASGIApp, Receive, Scope, Send

from trishul_agent_hub.auth.permissions import Actor
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.errors import Unauthenticated

_ACTOR: ContextVar[Actor | None] = ContextVar("trishul_agent_hub_mcp_actor", default=None)


def current_actor() -> Actor:
    """The node that owns the bearer token of the request being served."""
    actor = _ACTOR.get()
    if actor is None:
        raise Unauthenticated("no authenticated node for this call")
    return actor


@contextmanager
def acting_as(actor: Actor) -> Iterator[None]:
    """Make ``actor`` the current node for the duration of the block."""
    token = _ACTOR.set(actor)
    try:
        yield
    finally:
        _ACTOR.reset(token)


def _bearer_token(scope: Scope) -> str | None:
    for name, value in scope["headers"]:
        if name == b"authorization":
            scheme, _, credentials = bytes(value).decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and credentials.strip():
                return credentials.strip()
            return None
    return None


class BearerAuthMiddleware:
    """ASGI middleware: authenticate the bearer token, then run ``app`` as that node."""

    def __init__(self, app: ASGIApp, tokens: TokenService) -> None:
        self._app = app
        self._tokens = tokens

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        token = _bearer_token(scope)
        try:
            if token is None:
                raise Unauthenticated("a bearer token is required")
            actor = self._tokens.authenticate(token)
        except Unauthenticated as exc:
            await self._reject(send, exc)
            return
        with acting_as(actor):
            await self._app(scope, receive, send)

    @staticmethod
    async def _reject(send: Send, exc: Unauthenticated) -> None:
        body = json.dumps({"error": exc.code, "message": exc.message, "details": {}}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", b"Bearer"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
