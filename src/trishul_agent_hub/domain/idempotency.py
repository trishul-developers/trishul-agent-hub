"""Idempotency service (H1.06): replay stored results for repeated requests."""

import hashlib
import json
from collections.abc import Callable
from typing import Any

from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.errors import IdempotencyConflict
from trishul_agent_hub.store.db import Rx, Tx


def request_sha256(request: dict[str, Any]) -> str:
    """SHA-256 (hex) over the canonical JSON of ``request`` (sorted keys, no whitespace)."""
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def has_stored_result(db: Tx | Rx, caller: str, operation: str, key: str, request: dict[str, Any]) -> bool:
    """Whether (caller, operation, key) already has a stored result for this request.

    The same key with another request raises ``IdempotencyConflict``. This lets a caller skip work that
    must happen outside the write transaction (Git, the file system) when the result is stored anyway;
    ``run_idempotent`` still decides inside the transaction.
    """
    row = db.fetchone(
        "SELECT request_sha256 FROM idempotency_records WHERE caller_node = ? AND operation = ? AND key = ?",
        (caller, operation, key),
    )
    if row is None:
        return False
    if row["request_sha256"] != request_sha256(request):
        raise IdempotencyConflict(operation, key)
    return True


def run_idempotent(
    tx: Tx,
    clock: Clock,
    caller: str,
    operation: str,
    key: str,
    request: dict[str, Any],
    fn: Callable[[Tx], dict[str, Any]],
) -> dict[str, Any]:
    """Run ``fn(tx)`` once per (caller, operation, key) inside the caller's write transaction.

    A stored record with the same request hash returns its stored result without calling
    ``fn``; a different hash raises ``IdempotencyConflict``. The record is written in the
    same transaction as ``fn``'s changes, so both persist or neither does.
    """
    digest = request_sha256(request)
    row = tx.fetchone(
        "SELECT request_sha256, result FROM idempotency_records "
        "WHERE caller_node = ? AND operation = ? AND key = ?",
        (caller, operation, key),
    )
    if row is not None:
        if row["request_sha256"] != digest:
            raise IdempotencyConflict(operation, key)
        stored: dict[str, Any] = json.loads(row["result"])
        return stored
    result = fn(tx)
    tx.execute(
        "INSERT INTO idempotency_records (caller_node, operation, key, request_sha256, result, at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            caller,
            operation,
            key,
            digest,
            json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            format_ts(clock.now()),
        ),
    )
    return result
