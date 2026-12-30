"""Session bindings (messenger.md section 6): the rows that tie one chat to one participant.

Low-level helpers shared by the app-credential service (a revoked credential ends its bindings),
the join service and the owner's ``thub session end``. Each takes the caller's write transaction;
none opens one.
"""

import sqlite3
from typing import Any

from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.errors import VersionConflict
from trishul_agent_hub.messaging.addresses import address_of
from trishul_agent_hub.store.db import Tx

ENTITY_BINDING = "binding"


def open_binding_of(tx: Tx, node_id: str) -> sqlite3.Row | None:
    """The open binding of a participant, or None (at most one: a unique index)."""
    return tx.fetchone("SELECT * FROM session_bindings WHERE node_id = ? AND ended_at IS NULL", (node_id,))


def end_binding(
    tx: Tx,
    events: EventLog,
    actor: str,
    binding: sqlite3.Row,
    *,
    reason: str,
    event_type: str,
    now: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Close an open binding with its reason and emit ``event_type`` in the same transaction."""
    updated = tx.execute(
        "UPDATE session_bindings SET ended_at = ?, end_reason = ?, version = version + 1 "
        "WHERE id = ? AND version = ? AND ended_at IS NULL",
        (now, reason, binding["id"], binding["version"]),
    )
    if updated != 1:
        raise VersionConflict("binding", binding["id"], binding["version"], -1)
    node = tx.fetchone("SELECT * FROM nodes WHERE id = ?", (binding["node_id"],))
    assert node is not None
    details: dict[str, Any] = {
        "binding_id": binding["id"],
        "address": address_of(tx, node),
        "reason": reason,
    }
    if extra:
        details.update(extra)
    events.emit(tx, ENTITY_BINDING, binding["id"], event_type, actor, details)


def end_bindings_of_credential(
    tx: Tx, events: EventLog, actor: str, credential_id: str, *, reason: str, event_type: str, now: str
) -> int:
    """End every open binding made under an app credential; returns how many."""
    rows = tx.fetchall(
        "SELECT * FROM session_bindings WHERE app_credential_id = ? AND ended_at IS NULL ORDER BY id",
        (credential_id,),
    )
    for row in rows:
        end_binding(tx, events, actor, row, reason=reason, event_type=event_type, now=now)
    return len(rows)
