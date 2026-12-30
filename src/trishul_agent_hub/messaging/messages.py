"""Sending messages (H2.05, messenger.md section 7) and the exchange limit (H2.07).

A message is a notification, task-free (type ``message``) or on a task thread; it never changes task
state, ownership or participants. The sender is always the authenticated acting node (hard rule 7).
"""

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, is_allowed, load_actor
from trishul_agent_hub.clock import Clock, parse_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    NotFound,
    NotSender,
    ReplyToNotYours,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import (
    address_of,
    check_addressable,
    node_project,
    resolve_address,
)
from trishul_agent_hub.messaging.escalations import create_escalation
from trishul_agent_hub.messaging.records import (
    Writer,
    audience_node,
    dump_json,
    event_ref,
    node_by_id,
    require_text,
)
from trishul_agent_hub.store.db import Store, Tx

TASKLESS_TYPE = "message"
MESSAGE_TYPES = (
    TASKLESS_TYPE,
    "task_assignment",
    "clarification_request",
    "clarification_response",
    "candidate_available",
    "review_findings",
    "dependency_ready",
    "regression_notice",
    "escalation",
    "status_notice",
)
EXPECTED_RESPONSES = ("none", "answer", "action")
MAX_BODY_BYTES = 64 * 1024
_OP_SEND = "message.send"
_CLARIFICATION = "clarification_request"
_ESCALATION = "escalation"


@dataclass(frozen=True)
class SendResult:
    """What ``send`` returns; when the exchange limit applied, the escalation it created."""

    message_id: str
    delivery_id: str
    recipient_node: str
    converted_to_escalation: bool
    escalation_id: str | None
    recipient: str
    correlation_id: str
    state: str = "PENDING"

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form (also the stored idempotent result)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SendResult:
        """Inverse of ``to_dict``."""
        return cls(**data)


class MessageService:
    """Send messages with at-least-once delivery; report what became of them to their sender."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory, exchange_limit: int = 3) -> None:
        if exchange_limit < 1:
            raise ValueError("exchange_limit must be >= 1")
        self._store = store
        self._clock = clock
        self._writer = Writer(clock, ids)
        self._exchange_limit = exchange_limit

    def send(
        self,
        actor: str,
        recipient_identity: str | None,
        type: str,
        task_id: str | None,
        correlation_id: str | None,
        revision: str | None,
        body: dict[str, Any],
        expected_response: str,
        *,
        respond_by: str | None = None,
        reply_to: str | None = None,
        idempotency_key: str,
    ) -> SendResult:
        """Store one message and one ``PENDING`` delivery for the recipient (idempotent per sender).

        ``recipient_identity`` is an address (``<project>/<name>``, a bare name in the sender's
        project, or a built-in); it may be left out for a reply, which goes to the sender of the
        message it answers. Without a task the type is ``message``. A ``clarification_request`` that
        would exceed the thread's exchange limit is stored as an ``escalation`` to the controller
        instead (H2.07).
        """
        require_text(idempotency_key, "idempotency_key")
        body_json = self._validate(
            type, task_id, correlation_id, revision, body, expected_response, respond_by
        )
        if recipient_identity is None and reply_to is None:
            raise DomainValidationError("give a recipient (to) or a message to reply to (reply_to)")
        request = {
            "recipient_identity": recipient_identity,
            "type": type,
            "task_id": task_id,
            "correlation_id": correlation_id,
            "revision": revision,
            "body": body,
            "expected_response": expected_response,
            "respond_by": respond_by,
            "reply_to": reply_to,
        }

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            task: sqlite3.Row | None = None
            if task_id is not None:
                task = tx.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
                if task is None:
                    raise NotFound("task", task_id)
                ctx = Context.for_task(task, message_type=type)
                scope: str | None = task["project_id"]
            else:
                ctx = Context(message_type=type)
                scope = node_project(tx, actor)
            authorize(acting, Operation.MESSAGE_SEND, ctx)
            # Who may be reached is checked against current state before a stored result is replayed.
            parent = self._parent(tx, actor, reply_to) if reply_to is not None else None
            if recipient_identity is not None:
                recipient = resolve_address(tx, recipient_identity, scope)
            else:
                assert parent is not None
                recipient = node_by_id(tx, parent["sender_node"])
                check_addressable(recipient, address_of(tx, recipient))
            if task is not None:
                self._check_recipient(acting.kind, recipient, ctx, task["project_id"])

            def fn(tx: Tx) -> dict[str, Any]:
                now = self._writer.now()
                message_id = self._writer.ids.new()
                thread = correlation_id or (parent["correlation_id"] if parent is not None else message_id)
                if (
                    task is not None
                    and type == _CLARIFICATION
                    and self._thread_is_full(tx, task["id"], thread)
                ):
                    return self._convert(
                        tx,
                        now,
                        actor,
                        task["id"],
                        thread,
                        revision,
                        expected_response,
                        respond_by,
                        body,
                        body_json,
                    )
                _, delivery_id = self._writer.post_message(
                    tx,
                    now=now,
                    actor=actor,
                    sender=actor,
                    recipient=recipient,
                    type=type,
                    task_id=task_id,
                    correlation_id=thread,
                    revision=revision,
                    expected_response=expected_response,
                    respond_by=respond_by,
                    body_json=body_json,
                    message_id=message_id,
                    reply_to=reply_to,
                )
                return SendResult(
                    message_id, delivery_id, recipient["id"], False, None, address_of(tx, recipient), thread
                ).to_dict()

            return SendResult.from_dict(
                run_idempotent(tx, self._clock, actor, _OP_SEND, idempotency_key, request, fn)
            )

    @staticmethod
    def _parent(tx: Tx, actor: str, reply_to: str) -> sqlite3.Row:
        """The message being answered; it must have been delivered to the caller."""
        row = tx.fetchone(
            "SELECT m.* FROM messages m JOIN deliveries d ON d.message_id = m.id "
            "WHERE m.id = ? AND d.recipient_node = ?",
            (reply_to, actor),
        )
        if row is None:
            raise ReplyToNotYours(
                f"message {reply_to!r} was not delivered to you (or does not exist)", {"reply_to": reply_to}
            )
        return row

    def message_status(self, actor: str, message_id: str) -> dict[str, Any]:
        """What became of a message: its delivery state, attempts and times. For the sender only."""
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
            message = rx.fetchone("SELECT * FROM messages WHERE id = ?", (message_id,))
            if message is None:
                raise NotFound("message", message_id)
            if not is_allowed(
                acting, Operation.MESSAGE_STATUS, Context(message_sender=message["sender_node"])
            ):
                raise NotSender(
                    Operation.MESSAGE_STATUS.value, "only the sender of a message can see its status"
                )
            delivery = rx.fetchone(
                "SELECT * FROM deliveries WHERE message_id = ? ORDER BY id LIMIT 1", (message_id,)
            )
            assert delivery is not None
            recipient = address_of(rx, node_by_id(rx, delivery["recipient_node"]))
            entity, entity_id = event_ref(message["task_id"], message_id)
            times = {
                row["type"]: row["at"]
                for row in rx.fetchall(
                    "SELECT type, MAX(at) AS at FROM events WHERE entity = ? AND entity_id = ? "
                    "AND type IN (?, ?) AND json_extract(details, '$.delivery_id') = ? GROUP BY type",
                    (entity, entity_id, ev.DELIVERY_CLAIMED, ev.DELIVERY_DEAD_LETTERED, delivery["id"]),
                )
            }
        return {
            "message_id": message_id,
            "delivery_id": delivery["id"],
            "recipient": recipient,
            "state": delivery["state"],
            "attempts": delivery["attempts"],
            "created_at": message["created_at"],
            "visible_after": delivery["visible_after"],
            "claimed_at": times.get(ev.DELIVERY_CLAIMED),
            "acked_at": delivery["acked_at"],
            "dead_lettered_at": times.get(ev.DELIVERY_DEAD_LETTERED),
        }

    @staticmethod
    def _validate(
        type: str,
        task_id: str | None,
        correlation_id: str | None,
        revision: str | None,
        body: dict[str, Any],
        expected_response: str,
        respond_by: str | None,
    ) -> str:
        if type == _ESCALATION:
            raise DomainValidationError("escalations are raised with the escalation operation, not sent")
        if type not in MESSAGE_TYPES:
            raise DomainValidationError(f"unknown message type {type!r}")
        if task_id is None and type != TASKLESS_TYPE:
            raise DomainValidationError(
                f"a {type!r} message needs a task_id; without a task the type is 'message'"
            )
        if expected_response not in EXPECTED_RESPONSES:
            raise DomainValidationError(f"expected_response must be one of {', '.join(EXPECTED_RESPONSES)}")
        if correlation_id is not None:
            require_text(correlation_id, "correlation_id")
        if revision is not None:
            require_text(revision, "revision")
        if respond_by is not None:
            try:
                parse_ts(respond_by)
            except ValueError as exc:
                raise DomainValidationError(f"respond_by: {exc}") from exc
        if not isinstance(body, dict):
            raise DomainValidationError("body must be a JSON object")
        body_json = dump_json(body, "body")
        if len(body_json.encode("utf-8")) > MAX_BODY_BYTES:
            raise DomainValidationError(
                f"body exceeds {MAX_BODY_BYTES} bytes; put larger content in an artifact and reference its id"
            )
        return body_json

    @staticmethod
    def _check_recipient(sender_kind: str, recipient: sqlite3.Row, ctx: Context, task_project: str) -> None:
        """Who a task-bound message may reach: the task's people, in the task's project."""
        recipient_kind = recipient["kind"]
        if sender_kind == "specialist" and recipient_kind == "owner":
            raise Forbidden(
                Operation.MESSAGE_SEND.value, "specialists may reach the owner only through an escalation"
            )
        on_task = (
            recipient_kind in ("owner", "controller")
            or recipient["id"] == ctx.task_owner_node
            or recipient["id"] in ctx.participants
        )
        if not on_task:
            raise Forbidden(
                Operation.MESSAGE_SEND.value, f"recipient {recipient['identity']!r} is not on this task"
            )
        if recipient["project_id"] is not None and recipient["project_id"] != task_project:
            raise Forbidden(
                Operation.MESSAGE_SEND.value,
                f"recipient {recipient['identity']!r} is not in the project of this task",
            )

    def _thread_is_full(self, tx: Tx, task_id: str, correlation_id: str) -> bool:
        row = tx.fetchone(
            "SELECT COUNT(*) AS c FROM messages WHERE task_id = ? AND correlation_id = ? AND type = ?",
            (task_id, correlation_id, _CLARIFICATION),
        )
        assert row is not None
        return bool(row["c"] >= self._exchange_limit)

    def _convert(
        self,
        tx: Tx,
        now: str,
        actor: str,
        task_id: str,
        correlation_id: str,
        revision: str | None,
        expected_response: str,
        respond_by: str | None,
        body: dict[str, Any],
        body_json: str,
    ) -> dict[str, Any]:
        controller = audience_node(tx, "controller")
        message_id, delivery_id = self._writer.post_message(
            tx,
            now=now,
            actor=actor,
            sender=actor,
            recipient=controller,
            type=_ESCALATION,
            task_id=task_id,
            correlation_id=correlation_id,
            revision=revision,
            expected_response=expected_response,
            respond_by=respond_by,
            body_json=body_json,
            converted_from=_CLARIFICATION,
        )
        question = body.get("question")
        escalation = create_escalation(
            tx,
            self._writer,
            now=now,
            actor=actor,
            task_id=task_id,
            raised_by=actor,
            audience="controller",
            cause="exchange_limit",
            question=question if isinstance(question, str) and question.strip() else body_json,
            options=[],
            recommendation=None,
            source_message_id=message_id,
            notify=False,
        )
        return SendResult(
            message_id,
            delivery_id,
            controller["id"],
            True,
            escalation.id,
            address_of(tx, controller),
            correlation_id,
        ).to_dict()


def decode_body(text: str) -> dict[str, Any]:
    """Parse a stored message body."""
    parsed: dict[str, Any] = json.loads(text)
    return parsed
