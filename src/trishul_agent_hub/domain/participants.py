"""Participants (messenger.md section 4.3): list the nodes of a project and retire them.

Creating an interactive participant is the join of M2; in M1 the owner creates one with
``thub node create --project``. Retiring revokes the node's token. Deliveries already addressed to
it stay as they are, so the sender can still see them with ``message_status``.
"""

import sqlite3
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.agents import retire_node
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.projects import project_by_name, project_context
from trishul_agent_hub.errors import DomainValidationError, GuardFailed, NotFound, VersionConflict
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import node_project
from trishul_agent_hub.messaging.inbox_wait import InboxSignal
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Rx, Store, Tx

ENTITY_NODE = "node"
ENTITY_AGENT = "agent"
_OP_REMOVE = "participant.remove"

_LIST_SQL = (
    "SELECT n.id, n.name, n.kind, n.provider, n.role, n.status, a.mode AS mode, "
    "(SELECT COUNT(*) FROM deliveries d WHERE d.recipient_node = n.id AND d.state IN ('PENDING', 'CLAIMED')) "
    "AS pending "
    "FROM nodes n LEFT JOIN agents a ON a.node_id = n.id WHERE n.project_id = ? {extra} ORDER BY n.name"
)


def _participant_view(row: sqlite3.Row, project: str, waiting: bool, last_seen: str | None) -> dict[str, Any]:
    return {
        "address": f"{project}/{row['name']}",
        "name": row["name"],
        "project": project,
        "role": row["role"],
        "kind": row["kind"],
        "mode": row["mode"] or "interactive",
        "provider": row["provider"],
        "status": row["status"],
        "waiting": waiting,
        "last_seen_at": last_seen,
        "pending": row["pending"],
    }


def participant_by_address(db: Tx | Rx, address: str, own_project: str | None) -> tuple[sqlite3.Row, str]:
    """The node an address names, in any state, with its project name; a bare name uses ``own_project``."""
    if "/" in address:
        project_name, _, name = address.partition("/")
        row = db.fetchone(
            "SELECT n.*, p.name AS project_name FROM nodes n JOIN projects p ON p.id = n.project_id "
            "WHERE p.name = ? AND n.name = ?",
            (project_name, name),
        )
    elif own_project is not None:
        row = db.fetchone(
            "SELECT n.*, p.name AS project_name FROM nodes n JOIN projects p ON p.id = n.project_id "
            "WHERE n.project_id = ? AND n.name = ?",
            (own_project, address),
        )
    else:
        row = None
    if row is None:
        raise NotFound("participant", address)
    return row, row["project_name"]


class ParticipantService:
    """List and retire the participants of a project."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory, inbox: InboxSignal | None = None) -> None:
        self._store = store
        self._clock = clock
        self._events = EventLog(clock, ids)
        self._inbox = inbox

    def list_participants(
        self, actor: str, project: str, include_retired: bool = False
    ) -> list[dict[str, Any]]:
        """The participants of any project: address, role, mode, provider, status, pending count."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.PARTICIPANT_LIST, Context())
            project_row = project_by_name(rx, project)
            extra = "" if include_retired else "AND n.status = 'active'"
            rows = rx.fetchall(_LIST_SQL.format(extra=extra), (project_row["id"],))
        return [
            _participant_view(r, project, self._is_waiting(r["id"]), self._last_seen(r["id"])) for r in rows
        ]

    def _is_waiting(self, node_id: str) -> bool:
        return self._inbox is not None and self._inbox.is_waiting(node_id)

    def _last_seen(self, node_id: str) -> str | None:
        return self._inbox.last_seen_at(node_id) if self._inbox is not None else None

    def remove(
        self,
        actor: str,
        address: str,
        *,
        idempotency_key: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        """Retire a participant (a ``manage`` participant of its project, or the owner).

        A headless participant is versioned by its ``agents`` row, so retiring it needs the
        ``expected_version`` the caller read (``agent_get``); a stale value is ``VersionConflict``.
        An interactive participant has no such row and needs none.
        """
        require_text(idempotency_key, "idempotency_key")
        require_text(address, "address")
        if expected_version is not None and (not isinstance(expected_version, int) or expected_version < 0):
            raise DomainValidationError("expected_version must be a non-negative integer")

        def fn(tx: Tx) -> dict[str, Any]:
            row, project = participant_by_address(tx, address, node_project(tx, actor))
            if row["status"] == "retired":
                raise GuardFailed("participant_retired", f"participant {address!r} is already retired")
            agent = tx.fetchone("SELECT node_id, status, version FROM agents WHERE node_id = ?", (row["id"],))
            if agent is not None and agent["status"] != "retired":
                if expected_version is None:
                    raise DomainValidationError(
                        f"expected_version is required to retire the headless participant {address!r}; "
                        "read it with agent_get"
                    )
                if expected_version != agent["version"]:
                    raise VersionConflict("agent", row["identity"], expected_version, agent["version"])
            now = format_ts(self._clock.now())
            retire_node(tx, self._events, actor, row["id"], row["identity"], now)
            if agent is not None and agent["status"] != "retired":
                updated = tx.execute(
                    "UPDATE agents SET status = 'retired', version = version + 1, updated_at = ? "
                    "WHERE node_id = ? AND version = ?",
                    (now, row["id"], agent["version"]),
                )
                if updated != 1:
                    raise VersionConflict("agent", row["identity"], agent["version"], -1)
                self._events.emit(
                    tx,
                    ENTITY_AGENT,
                    row["id"],
                    ev.AGENT_RETIRED,
                    actor,
                    {"identity": row["identity"], "from": agent["status"], "to": "retired"},
                )
            full = f"{project}/{row['name']}"
            self._events.emit(
                tx,
                ENTITY_NODE,
                row["id"],
                ev.PARTICIPANT_REMOVED,
                actor,
                {"address": full, "identity": row["identity"], "role": row["role"]},
            )
            return {"address": full, "status": "retired"}

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            target, _ = participant_by_address(tx, address, node_project(tx, actor))
            authorize(acting, Operation.PARTICIPANT_REMOVE, project_context(tx, acting, target["project_id"]))
            return run_idempotent(
                tx,
                self._clock,
                actor,
                _OP_REMOVE,
                idempotency_key,
                {"address": address, "expected_version": expected_version},
                fn,
            )
