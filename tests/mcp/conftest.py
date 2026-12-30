"""Fixtures for MCP tests: the real app under uvicorn on 127.0.0.1 and an SDK client."""

import asyncio
import json
import secrets
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from uvicorn import Config, Server

from tests.api.conftest import ApiEnv, api_env

__all__ = ["ENGINEER", "REVIEWER", "ApiEnv", "LiveServer", "McpClient", "api_env", "client_for", "live"]

ENGINEER = "agent.core-engineer.1"
REVIEWER = "agent.cross-reviewer.1"


class LiveServer:
    """Run an ASGI app under a real uvicorn server bound to a free 127.0.0.1 port."""

    def __init__(self, app: FastAPI) -> None:
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port: int = self._sock.getsockname()[1]
        self._server = Server(Config(app, log_level="warning", lifespan="on"))
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._sock]}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> LiveServer:
        self._thread.start()
        deadline = time.monotonic() + 10
        while not self._server.started:
            assert time.monotonic() < deadline, "server did not start"
            time.sleep(0.01)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
        self._sock.close()


@dataclass
class ToolReply:
    is_error: bool
    text: str
    data: Any


async def _call(url: str, token: str, name: str, args: dict[str, Any]) -> ToolReply:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    async with http, Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
        result = await client.call_tool(name, args)
    text = "".join(c.text for c in result.content if getattr(c, "type", "") == "text")
    return ToolReply(bool(result.is_error), text, json.loads(text))


async def _list_tools(url: str, token: str) -> list[str]:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    async with http, Client(streamable_http_client(f"{url}/mcp", http_client=http)) as client:
        return [t.name for t in (await client.list_tools()).tools]


class McpClient:
    """A tool caller bound to one bearer token."""

    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self.token = token
        self.delivery_versions: dict[str, int] = {}

    def call(self, name: str, /, **args: Any) -> ToolReply:
        if name == "inbox_receive":
            args.setdefault("idempotency_key", secrets.token_hex(16))
        if name in {"message_ack", "message_extend"}:
            args.setdefault("idempotency_key", secrets.token_hex(16))
            args.setdefault("expected_version", self.delivery_versions.get(args["delivery_id"], 0))
        reply = asyncio.run(_call(self.url, self.token, name, args))
        if name == "inbox_receive" and not reply.is_error:
            for delivery in reply.data["deliveries"]:
                self.delivery_versions[delivery["delivery_id"]] = delivery["version"]
        return reply

    def ok(self, name: str, /, **args: Any) -> Any:
        reply = self.call(name, **args)
        assert not reply.is_error, reply.text
        return reply.data

    def tool_names(self) -> list[str]:
        return asyncio.run(_list_tools(self.url, self.token))


@pytest.fixture
def live(api_env: ApiEnv) -> Iterator[LiveServer]:
    server = LiveServer(api_env.app).start()
    yield server
    server.stop()


def client_for(live: LiveServer, token: str) -> McpClient:
    return McpClient(live.url, token)
