"""Event log (H1.07): the audit trail written in the same transaction as every state change."""

import json
from dataclasses import dataclass
from typing import Any

from trishul_agent_hub.auth.permissions import (
    Context,
    Operation,
    authorize,
    load_actor,
    run_id_of,
    sees_all_tasks,
)
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Rx, Tx

TASK_CREATED = "task.created"
TASK_UPDATED = "task.updated"
TASK_DEPENDENCY_ADDED = "task.dependency_added"
TASK_STATUS_CHANGED = "task.status_changed"
TASK_ASSIGNED = "task.assigned"
TASK_PARTICIPANTS_SET = "task.participants_set"
ATTEMPT_STARTED = "attempt.started"
ATTEMPT_CANDIDATE = "attempt.candidate"
ATTEMPT_FAILED = "attempt.failed"
GATE_INVALIDATED = "gate.invalidated"
ARTIFACT_STORED = "artifact.stored"
NODE_CREATED = "node.created"
TOKEN_ISSUED = "token.issued"
TOKEN_REVOKED = "token.revoked"
MESSAGE_SENT = "message.sent"
DELIVERY_CLAIMED = "delivery.claimed"
DELIVERY_ACKNOWLEDGED = "delivery.acknowledged"
DELIVERY_EXTENDED = "delivery.extended"
DELIVERY_DEAD_LETTERED = "delivery.dead_lettered"
ESCALATION_RAISED = "escalation.raised"
ESCALATION_RESOLVED = "escalation.resolved"
REVIEW_SUBMITTED = "review.submitted"
TASK_ACCEPTED = "task.accepted"
CATALOG_APPLIED = "catalog.applied"
AGENT_CREATED = "agent.created"
AGENT_BOUND = "agent.bound"
AGENT_UPDATED = "agent.updated"
AGENT_PAUSED = "agent.paused"
AGENT_RESUMED = "agent.resumed"
AGENT_RETIRED = "agent.retired"
SESSION_CREATED = "session.created"
SESSION_UPDATED = "session.updated"
SESSION_ARCHIVED = "session.archived"
RUN_CREATED = "run.created"
RUN_RUNNING = "run.running"
RUN_FINISHED = "run.finished"
RUN_LOST = "run.lost"
PROVIDER_SET = "provider.set"
RUNNER_HELLO = "runner.hello"
DELIVERY_RELEASED = "delivery.released"
TASK_ROUTED = "task.routed"
PROJECT_REGISTERED = "project.registered"
PROJECT_UPDATED = "project.updated"
PROJECT_REMOVED = "project.removed"
ROLE_DEFINED = "role.defined"
ROLE_UPDATED = "role.updated"
PARTICIPANT_ADDED = "participant.added"
PARTICIPANT_REMOVED = "participant.removed"
APP_CREDENTIAL_ISSUED = "app_credential.issued"
APP_CREDENTIAL_REVOKED = "app_credential.revoked"
SESSION_JOINED = "session.joined"
SESSION_LEFT = "session.left"
SESSION_REPLACED = "session.replaced"
WAKE_SIGNALED = "wake.signaled"
WAKE_REGISTERED = "wake.registered"


@dataclass(frozen=True)
class Event:
    """One row of the ``events`` table."""

    seq: int
    id: str
    entity: str
    entity_id: str
    type: str
    actor_node: str
    at: str
    details: dict[str, Any]


@dataclass(frozen=True)
class EventPage:
    """Events after a cursor, ascending, plus the cursor to resume from."""

    events: tuple[Event, ...]
    next_cursor: int


def read_events_for(
    rx: Rx,
    actor: str,
    cursor_seq: int,
    entity: str | None = None,
    entity_id: str | None = None,
    limit: int = 200,
) -> EventPage:
    """``events.read``: ``read_events`` limited to what ``actor`` may see.

    Owner, controller and policy see every event. Other nodes see the events of tasks they
    own or participate in; asking for a task they cannot access is ``Forbidden``.
    """
    acting = load_actor(rx, actor)
    if sees_all_tasks(acting):
        return read_events(rx, cursor_seq, entity, entity_id, limit)
    if entity == "task" and entity_id is not None:
        row = rx.fetchone("SELECT * FROM tasks WHERE id = ?", (entity_id,))
        authorize(
            acting,
            Operation.EVENTS_READ,
            Context.for_task(row) if row is not None else Context(has_task=True),
        )
    return read_events(rx, cursor_seq, entity, entity_id, limit, visible_to=actor)


class EventLog:
    """Writes events with injected time and ids; called only from domain services."""

    def __init__(self, clock: Clock, ids: IdFactory) -> None:
        self._clock = clock
        self._ids = ids

    def emit(
        self,
        tx: Tx,
        entity: str,
        entity_id: str,
        type: str,
        actor: str,
        details: dict[str, Any],
    ) -> str:
        """Insert one event inside the caller's write transaction; return its id.

        ``actor`` may be an ``ActingNode``; the run it acts under is recorded in ``run_id``.
        """
        event_id = self._ids.new()
        tx.execute(
            "INSERT INTO events (id, entity, entity_id, type, actor_node, run_id, at, details) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                entity,
                entity_id,
                type,
                actor,
                run_id_of(actor),
                format_ts(self._clock.now()),
                json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            ),
        )
        return event_id


def read_events(
    rx: Rx,
    cursor_seq: int,
    entity: str | None = None,
    entity_id: str | None = None,
    limit: int = 200,
    visible_to: str | None = None,
) -> EventPage:
    """Return events with ``seq > cursor_seq`` in ascending order, optionally filtered.

    ``visible_to`` (a node id) restricts the result to task events of tasks that node owns or
    participates in (the ``events.read`` rule for nodes without a global view).
    """
    if cursor_seq < 0:
        raise ValueError("cursor must be >= 0")
    if limit < 1:
        raise ValueError("limit must be >= 1")
    clauses = ["seq > ?"]
    params: list[Any] = [cursor_seq]
    if entity is not None:
        clauses.append("entity = ?")
        params.append(entity)
    if entity_id is not None:
        clauses.append("entity_id = ?")
        params.append(entity_id)
    if visible_to is not None:
        clauses.append(
            "entity = 'task' AND entity_id IN (SELECT t.id FROM tasks t WHERE t.owner_node = ? "
            "OR EXISTS (SELECT 1 FROM json_each(t.participants) j WHERE j.value = ?))"
        )
        params.extend([visible_to, visible_to])
    params.append(limit)
    rows = rx.fetchall(
        "SELECT seq, id, entity, entity_id, type, actor_node, at, details FROM events "
        f"WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?",
        params,
    )
    events = tuple(
        Event(
            seq=r["seq"],
            id=r["id"],
            entity=r["entity"],
            entity_id=r["entity_id"],
            type=r["type"],
            actor_node=r["actor_node"],
            at=r["at"],
            details=json.loads(r["details"]),
        )
        for r in rows
    )
    return EventPage(events, events[-1].seq if events else cursor_seq)
