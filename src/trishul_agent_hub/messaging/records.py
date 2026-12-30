"""Shared write helpers of the messaging package: node lookups and message plus delivery inserts.

Everything here runs inside the caller's write transaction (hard rule 2) and emits the event
of the change it makes (rule 3). Time and ids are injected (rule 8).
"""

import json
import sqlite3
from typing import Any

from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.errors import DomainValidationError, GuardFailed, NotFound
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Rx, Tx

ENTITY_TASK = "task"
ENTITY_CATALOG = "catalog"
ENTITY_MESSAGE = "message"
ENTITY_ESCALATION = "escalation"


def event_ref(task_id: str | None, message_id: str) -> tuple[str, str]:
    """The ``(entity, entity_id)`` events about a message use: its task, or the message itself."""
    if task_id is None:
        return ENTITY_MESSAGE, message_id
    return ENTITY_TASK, task_id


def dump_json(value: Any, name: str) -> str:
    """Canonical JSON text of ``value``; anything not serialisable is a validation error."""
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise DomainValidationError(f"{name} is not JSON-serialisable: {exc}") from exc


def require_text(value: object, name: str) -> str:
    """Return ``value`` when it is a non-blank string, else raise a validation error."""
    if not isinstance(value, str) or not value.strip():
        raise DomainValidationError(f"{name} must be a non-empty string")
    return value


def node_by_identity(db: Tx | Rx, identity: str) -> sqlite3.Row:
    """The ``nodes`` row with this identity, or ``NotFound``."""
    row = db.fetchone("SELECT * FROM nodes WHERE identity = ?", (identity,))
    if row is None:
        raise NotFound("node", identity)
    return row


def node_by_id(db: Tx | Rx, node_id: str) -> sqlite3.Row:
    """The ``nodes`` row with this id, or ``NotFound``."""
    row = db.fetchone("SELECT * FROM nodes WHERE id = ?", (node_id,))
    if row is None:
        raise NotFound("node", node_id)
    return row


def audience_node(db: Tx | Rx, audience: str) -> sqlite3.Row:
    """The node an escalation audience is routed to: the owner, or the first controller node."""
    kind = "owner" if audience == "owner" else "controller"
    row = db.fetchone("SELECT * FROM nodes WHERE kind = ? ORDER BY created_at, id LIMIT 1", (kind,))
    if row is None:
        raise GuardFailed("no_audience_node", f"no {kind} node exists to receive the escalation")
    return row


class Writer:
    """Inserts messages and deliveries with injected time and ids."""

    def __init__(self, clock: Clock, ids: IdFactory) -> None:
        self.clock = clock
        self.ids = ids
        self.events = EventLog(clock, ids)

    def now(self) -> str:
        """The current time as a stored timestamp."""
        return format_ts(self.clock.now())

    def post_message(
        self,
        tx: Tx,
        *,
        now: str,
        actor: str,
        sender: str,
        recipient: sqlite3.Row,
        type: str,
        task_id: str | None,
        correlation_id: str,
        revision: str | None,
        expected_response: str,
        respond_by: str | None,
        body_json: str,
        converted_from: str | None = None,
        message_id: str | None = None,
        reply_to: str | None = None,
    ) -> tuple[str, str]:
        """Insert a message with one ``PENDING`` delivery and emit ``message.sent``.

        Returns ``(message_id, delivery_id)``. ``actor`` is the node that caused the event. A message
        without a task (an escalation about the catalog or a provider, R-P6a-2) has the event
        reference ``("message", message_id)``. A caller that needs the id before the insert (a thread
        starts with its first message's id) passes ``message_id``.
        """
        message_id = message_id if message_id is not None else self.ids.new()
        delivery_id = self.ids.new()
        tx.execute(
            "INSERT INTO messages (id, sender_node, type, task_id, correlation_id, revision, "
            "expected_response, respond_by, body, converted_from, reply_to, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                sender,
                type,
                task_id,
                correlation_id,
                revision,
                expected_response,
                respond_by,
                body_json,
                converted_from,
                reply_to,
                now,
            ),
        )
        tx.execute(
            "INSERT INTO deliveries "
            "(id, message_id, recipient_node, state, visible_after, attempts, version) "
            "VALUES (?, ?, ?, 'PENDING', ?, 0, 1)",
            (delivery_id, message_id, recipient["id"], now),
        )
        entity, entity_id = event_ref(task_id, message_id)
        self.events.emit(
            tx,
            entity,
            entity_id,
            ev.MESSAGE_SENT,
            actor,
            {
                "message_id": message_id,
                "delivery_id": delivery_id,
                "type": type,
                "sender_node": sender,
                "recipient_node": recipient["id"],
                "recipient_identity": recipient["identity"],
                "correlation_id": correlation_id,
                "revision": revision,
                "converted_from": converted_from,
                "reply_to": reply_to,
            },
        )
        return message_id, delivery_id
