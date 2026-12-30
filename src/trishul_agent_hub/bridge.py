"""The stdio bridge: a client that only speaks stdio MCP relays its messages to the hub (`thub bridge`).

It reads one JSON-RPC message per line from stdin, posts it to the hub's ``/mcp`` endpoint with the
app's bearer token (read from the owner-only token file, never from the client's config) and writes
each reply as one line to stdout. Messages without an id are notifications and get no reply. A
failed call becomes a JSON-RPC error that carries the request's id, so the client never waits forever.
"""

import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import IO, Any

# A reply can take as long as the hub's inbox_wait cap plus the round trip; apps and the bridge
# both allow the cap plus this margin (messenger.md section 8, owner decision 2026-11-04).
REPLY_MARGIN_SECONDS = 60
_JSON_RPC_INTERNAL_ERROR = -32603


def client_timeout_seconds(inbox_wait_seconds: int) -> int:
    """The tool-call timeout for a client app and for the bridge: the inbox_wait cap plus the margin."""
    return inbox_wait_seconds + REPLY_MARGIN_SECONDS


def _error_reply(request_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": _JSON_RPC_INTERNAL_ERROR, "message": message},
    }


def _post(url: str, token: str, message: dict[str, Any], timeout_seconds: int) -> bytes:
    """POST one message; returns the reply body (empty for a notification)."""
    request = urllib.request.Request(
        url,
        data=json.dumps(message).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            return bytes(response.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise BridgeFailure(f"the hub refused the call ({exc.code}): {detail}") from None
    except urllib.error.URLError as exc:
        raise BridgeFailure(
            f"cannot reach the hub at {url} ({exc.reason}); is `thub serve` running?"
        ) from None


class BridgeFailure(Exception):
    """A message could not be delivered to the hub; the bridge reports it as a JSON-RPC error."""


def _reply_for(line: str, url: str, token: str, timeout_seconds: int) -> str | None:
    """The line to write back for one stdin line; None when the message is a notification."""
    try:
        message = json.loads(line)
    except ValueError:
        return json.dumps(_error_reply(None, "the message is not valid JSON"))
    if not isinstance(message, dict):
        return json.dumps(_error_reply(None, "the message is not a JSON object"))
    request_id = message.get("id")
    try:
        payload = _post(url, token, message, timeout_seconds)
    except BridgeFailure as exc:
        return None if request_id is None else json.dumps(_error_reply(request_id, str(exc)))
    if payload.strip():
        return payload.decode("utf-8").strip()
    if request_id is None:
        return None
    return json.dumps(_error_reply(request_id, "the hub sent no reply"))


def relay(lines: Iterable[str], out: IO[str], url: str, token: str, timeout_seconds: int) -> None:
    """Relay each line of ``lines`` to the hub and write the replies to ``out``, one per line."""
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        reply = _reply_for(line, url, token, timeout_seconds)
        if reply is not None:
            out.write(reply + "\n")
            out.flush()
