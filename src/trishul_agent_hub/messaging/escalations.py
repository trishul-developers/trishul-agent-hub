"""Escalations (H2.08): questions raised to the controller or the owner, and their resolution.

An escalation row always travels with a message of type ``escalation`` (and so a delivery)
to the audience node, so the audience finds it in its inbox. Resolving sends a
``status_notice`` with the resolution back to the raiser.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import DomainValidationError, Forbidden, GuardFailed, NotFound, VersionConflict
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import (
    ENTITY_ESCALATION,
    ENTITY_TASK,
    Writer,
    audience_node,
    dump_json,
    node_by_id,
    require_text,
)
from trishul_agent_hub.store.db import Store, Tx

AUDIENCES = ("controller", "owner")
STATES = ("open", "resolved")
_OP_RAISE = "escalation.raise"
_OP_RESOLVE = "escalation.resolve"


@dataclass(frozen=True)
class Escalation:
    """An ``escalations`` row."""

    id: str
    task_id: str | None
    raised_by: str
    audience: str
    cause: str
    question: str
    options: list[Any]
    recommendation: str | None
    source_message_id: str | None
    state: str
    resolution: str | None
    resolved_by: str | None
    resolved_at: str | None
    version: int
    created_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Escalation:
        """Build an escalation from an ``escalations`` row."""
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            raised_by=row["raised_by"],
            audience=row["audience"],
            cause=row["cause"],
            question=row["question"],
            options=json.loads(row["options"]),
            recommendation=row["recommendation"],
            source_message_id=row["source_message_id"],
            state=row["state"],
            resolution=row["resolution"],
            resolved_by=row["resolved_by"],
            resolved_at=row["resolved_at"],
            version=row["version"],
            created_at=row["created_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form (also the stored idempotent result)."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Escalation:
        """Inverse of ``to_dict``."""
        return cls(**data)


def create_escalation(
    tx: Tx,
    writer: Writer,
    *,
    now: str,
    actor: str,
    task_id: str | None,
    raised_by: str,
    audience: str,
    cause: str,
    question: str,
    options: list[Any],
    recommendation: str | None,
    source_message_id: str | None,
    notify: bool,
) -> Escalation:
    """Insert an escalation and emit ``escalation.raised`` in the caller's transaction.

    With ``notify`` the escalation also gets its own ``escalation`` message and delivery to the
    audience node; without it the caller has already queued a message for that node (the
    converted clarification request) and passes it as ``source_message_id``. An escalation
    without a task (catalog change, provider limit) is delivered to the owner or controller node
    like any other, and its events are about the ``escalation`` entity (R-P6a-2).
    """
    escalation_id = writer.ids.new()
    audience_row = audience_node(tx, audience)
    tx.execute(
        "INSERT INTO escalations (id, task_id, raised_by, audience, cause, question, options, "
        "recommendation, source_message_id, state, version, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 1, ?)",
        (
            escalation_id,
            task_id,
            raised_by,
            audience,
            cause,
            question,
            dump_json(options, "options"),
            recommendation,
            source_message_id,
            now,
        ),
    )
    if notify:
        writer.post_message(
            tx,
            now=now,
            actor=actor,
            sender=raised_by,
            recipient=audience_row,
            type="escalation",
            task_id=task_id,
            correlation_id=f"escalation:{escalation_id}",
            revision=None,
            expected_response="action",
            respond_by=None,
            body_json=dump_json(
                {
                    "escalation_id": escalation_id,
                    "cause": cause,
                    "question": question,
                    "options": options,
                    "recommendation": recommendation,
                    "source_message_id": source_message_id,
                },
                "body",
            ),
        )
    writer.events.emit(
        tx,
        ENTITY_TASK if task_id is not None else ENTITY_ESCALATION,
        task_id if task_id is not None else escalation_id,
        ev.ESCALATION_RAISED,
        actor,
        {
            "escalation_id": escalation_id,
            "cause": cause,
            "audience": audience,
            "raised_by": raised_by,
            "source_message_id": source_message_id,
        },
    )
    row = tx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
    assert row is not None
    return Escalation.from_row(row)


class EscalationService:
    """Raise, resolve and list escalations."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory) -> None:
        self._store = store
        self._clock = clock
        self._writer = Writer(clock, ids)

    def _run(
        self,
        actor: str,
        operation: str,
        key: str,
        request: dict[str, Any],
        fn: Callable[[Tx], dict[str, Any]],
        check_authorization: Callable[[Tx], None],
    ) -> dict[str, Any]:
        require_text(key, "idempotency_key")
        with self._store.write() as tx:
            check_authorization(tx)
            return run_idempotent(tx, self._clock, actor, operation, key, request, fn)

    def raise_escalation(
        self,
        actor: str,
        task_id: str,
        audience: str,
        question: str,
        options: list[Any] | None,
        recommendation: str | None,
        *,
        idempotency_key: str,
    ) -> Escalation:
        """``escalation.raise``: any node with access to the task asks the controller or owner."""
        if audience not in AUDIENCES:
            raise DomainValidationError(f"audience must be one of {', '.join(AUDIENCES)}")
        require_text(question, "question")
        if options is not None and not isinstance(options, list):
            raise DomainValidationError("options must be a list")
        if recommendation is not None and not isinstance(recommendation, str):
            raise DomainValidationError("recommendation must be a string")
        request = {
            "task_id": task_id,
            "audience": audience,
            "question": question,
            "options": options,
            "recommendation": recommendation,
        }

        def check_authorization(tx: Tx) -> None:
            task = tx.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
            if task is None:
                raise NotFound("task", task_id)
            acting = load_actor(tx, actor)
            authorize(acting, Operation.ESCALATION_RAISE, Context.for_task(task))

        def fn(tx: Tx) -> dict[str, Any]:
            return create_escalation(
                tx,
                self._writer,
                now=self._writer.now(),
                actor=actor,
                task_id=task_id,
                raised_by=actor,
                audience=audience,
                cause="explicit",
                question=question,
                options=list(options or []),
                recommendation=recommendation,
                source_message_id=None,
                notify=True,
            ).to_dict()

        return Escalation.from_dict(
            self._run(actor, _OP_RAISE, idempotency_key, request, fn, check_authorization)
        )

    def raise_for_attempt_limit(self, actor: str, task_id: str, failed: int, limit: int) -> Escalation:
        """Escalate a task that hit its attempt limit (cause ``attempt_limit``, to the controller).

        Called by the REST handler in its own transaction after the failed ``start_attempt``.
        While an earlier attempt-limit escalation of the task is still open it is returned
        instead of raising another.
        """
        with self._store.write() as tx:
            task = tx.fetchone("SELECT id FROM tasks WHERE id = ?", (task_id,))
            if task is None:
                raise NotFound("task", task_id)
            existing = tx.fetchone(
                "SELECT * FROM escalations WHERE task_id = ? AND cause = 'attempt_limit' AND state = 'open' "
                "ORDER BY created_at, id LIMIT 1",
                (task_id,),
            )
            if existing is not None:
                return Escalation.from_row(existing)
            return create_escalation(
                tx,
                self._writer,
                now=self._writer.now(),
                actor=actor,
                task_id=task_id,
                raised_by=actor,
                audience="controller",
                cause="attempt_limit",
                question=(
                    f"Task {task_id} has {failed} failed attempts (limit {limit}). "
                    "Decide how it should proceed."
                ),
                options=[],
                recommendation=None,
                source_message_id=None,
                notify=True,
            )

    def resolve(
        self,
        actor: str,
        escalation_id: str,
        resolution: str,
        expected_version: int,
        idempotency_key: str,
    ) -> Escalation:
        """``escalation.resolve``: the controller (or owner) answers; the raiser is notified."""
        request = {
            "escalation_id": escalation_id,
            "resolution": resolution,
            "expected_version": expected_version,
        }

        def check_authorization(tx: Tx) -> None:
            row = tx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
            if row is None:
                raise NotFound("escalation", escalation_id)
            acting = load_actor(tx, actor)
            authorize(
                acting,
                Operation.ESCALATION_RESOLVE,
                Context(has_task=row["task_id"] is not None, audience=row["audience"]),
            )

        def fn(tx: Tx) -> dict[str, Any]:
            row = tx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
            assert row is not None
            require_text(resolution, "resolution")
            if row["version"] != expected_version:
                raise VersionConflict("escalation", escalation_id, expected_version, row["version"])
            if row["state"] != "open":
                raise GuardFailed("escalation_resolved", f"escalation {escalation_id!r} is already resolved")
            now = self._writer.now()
            updated = tx.execute(
                "UPDATE escalations SET state = 'resolved', resolution = ?, resolved_by = ?, "
                "resolved_at = ?, version = version + 1 WHERE id = ? AND version = ?",
                (resolution, actor, now, escalation_id, expected_version),
            )
            if updated != 1:
                raise VersionConflict("escalation", escalation_id, expected_version, -1)
            if row["task_id"] is None:
                # A task-less escalation has no task thread to answer on; resolving records the event.
                self._writer.events.emit(
                    tx,
                    ENTITY_ESCALATION,
                    escalation_id,
                    ev.ESCALATION_RESOLVED,
                    actor,
                    {"escalation_id": escalation_id, "resolved_by": actor, "cause": row["cause"]},
                )
                fresh = tx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
                assert fresh is not None
                return Escalation.from_row(fresh).to_dict()
            self._writer.events.emit(
                tx,
                ENTITY_TASK,
                row["task_id"],
                ev.ESCALATION_RESOLVED,
                actor,
                {"escalation_id": escalation_id, "resolved_by": actor, "cause": row["cause"]},
            )
            self._writer.post_message(
                tx,
                now=now,
                actor=actor,
                sender=actor,
                recipient=node_by_id(tx, row["raised_by"]),
                type="status_notice",
                task_id=row["task_id"],
                correlation_id=f"escalation:{escalation_id}",
                revision=None,
                expected_response="none",
                respond_by=None,
                body_json=dump_json({"escalation_id": escalation_id, "resolution": resolution}, "body"),
            )
            fresh = tx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
            assert fresh is not None
            return Escalation.from_row(fresh).to_dict()

        return Escalation.from_dict(
            self._run(actor, _OP_RESOLVE, idempotency_key, request, fn, check_authorization)
        )

    def list_escalations(
        self, actor: str, state: str | None = None, audience: str | None = None
    ) -> list[Escalation]:
        """Owner and controller only: escalations, oldest first, optionally filtered."""
        if state is not None and state not in STATES:
            raise DomainValidationError(f"state must be one of {', '.join(STATES)}")
        if audience is not None and audience not in AUDIENCES:
            raise DomainValidationError(f"audience must be one of {', '.join(AUDIENCES)}")
        clauses: list[str] = []
        params: list[str] = []
        if state is not None:
            clauses.append("state = ?")
            params.append(state)
        if audience is not None:
            clauses.append("audience = ?")
            params.append(audience)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
            if acting.kind not in ("owner", "controller"):
                raise Forbidden("escalation.list", f"{acting.kind} node {acting.identity!r} may not do this")
            rows = rx.fetchall(f"SELECT * FROM escalations{where} ORDER BY created_at, id", params)
        return [Escalation.from_row(r) for r in rows]
