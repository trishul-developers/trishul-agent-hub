"""Roles (messenger.md section 5): per project, a name, instructions and the one hub permission, ``manage``.

Roles live in the database. A participant whose role has ``manage`` may define roles and retire
participants of its project; while a project has no role at all, any authenticated caller may define
the first one (the bootstrap rule). The hub does not interpret the instructions.
"""

import sqlite3
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, is_allowed, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.projects import project_by_name, project_context
from trishul_agent_hub.errors import (
    DomainValidationError,
    GuardFailed,
    NotFound,
    RoleUnknown,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import PARTICIPANT_NAME_RE
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Rx, Store, Tx

ENTITY_ROLE = "role"
MAX_INSTRUCTIONS_BYTES = 64 * 1024
_OP_DEFINE = "role.define"


def role_row(db: Tx | Rx, project_id: str, name: str) -> sqlite3.Row:
    """The role of a project, or ``RoleUnknown``."""
    row = db.fetchone("SELECT * FROM roles WHERE project_id = ? AND name = ?", (project_id, name))
    if row is None:
        raise RoleUnknown(f"the project has no role {name!r}", {"role": name})
    return row


def role_view(row: sqlite3.Row, project: str, *, instructions: bool) -> dict[str, Any]:
    """The JSON form of a ``roles`` row; ``instructions`` only for readers who may see them."""
    view: dict[str, Any] = {
        "id": row["id"],
        "project": project,
        "name": row["name"],
        "manage": bool(row["manage"]),
        "version": row["version"],
        "updated_at": row["updated_at"],
    }
    if instructions:
        view["instructions"] = row["instructions"]
    return view


class RoleService:
    """Define and list the roles of a project."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._events = EventLog(clock, ids)

    def define(
        self,
        actor: str,
        project: str,
        name: str,
        instructions: str,
        manage: bool = False,
        expected_version: int | None = None,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Create a role, or update it with ``expected_version`` (``version_conflict`` when it moved)."""
        require_text(idempotency_key, "idempotency_key")
        if not isinstance(name, str) or not PARTICIPANT_NAME_RE.match(name):
            raise DomainValidationError(f"role name must match {PARTICIPANT_NAME_RE.pattern}")
        require_text(instructions, "instructions")
        if len(instructions.encode("utf-8")) > MAX_INSTRUCTIONS_BYTES:
            raise DomainValidationError(f"instructions exceed {MAX_INSTRUCTIONS_BYTES} bytes")
        if not isinstance(manage, bool):
            raise DomainValidationError("manage must be true or false")
        request = {
            "project": project,
            "name": name,
            "instructions": instructions,
            "manage": manage,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            project_row = project_by_name(tx, project)
            now = format_ts(self._clock.now())
            existing = tx.fetchone(
                "SELECT * FROM roles WHERE project_id = ? AND name = ?", (project_row["id"], name)
            )
            if existing is None:
                if expected_version is not None:
                    raise NotFound("role", name)
                role_id = self._ids.new()
                tx.execute(
                    "INSERT INTO roles (id, project_id, name, instructions, manage, version, created_by, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)",
                    (role_id, project_row["id"], name, instructions, int(manage), actor, now, now),
                )
                event_type = ev.ROLE_DEFINED
            else:
                if expected_version is None:
                    raise GuardFailed(
                        "role_exists",
                        f"role {name!r} exists at version {existing['version']}; "
                        "pass expected_version to update it",
                    )
                if existing["version"] != expected_version:
                    raise VersionConflict("role", name, expected_version, existing["version"])
                role_id = existing["id"]
                updated = tx.execute(
                    "UPDATE roles SET instructions = ?, manage = ?, version = version + 1, updated_at = ? "
                    "WHERE id = ? AND version = ?",
                    (instructions, int(manage), now, role_id, expected_version),
                )
                if updated != 1:
                    raise VersionConflict("role", name, expected_version, -1)
                event_type = ev.ROLE_UPDATED
            self._events.emit(
                tx,
                ENTITY_ROLE,
                role_id,
                event_type,
                actor,
                {"project": project, "name": name, "manage": manage},
            )
            row = tx.fetchone("SELECT * FROM roles WHERE id = ?", (role_id,))
            assert row is not None
            return {**role_view(row, project, instructions=True), "created": existing is None}

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            project_row = project_by_name(tx, project)
            authorize(acting, Operation.ROLE_DEFINE, project_context(tx, acting, project_row["id"]))
            return run_idempotent(tx, self._clock, actor, _OP_DEFINE, idempotency_key, request, fn)

    def list_roles(self, actor: str, project: str) -> list[dict[str, Any]]:
        """The roles of a project; instructions only for its participants and the owner."""
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
            authorize(acting, Operation.ROLE_LIST, Context())
            project_row = project_by_name(rx, project)
            see = is_allowed(
                acting, Operation.ROLE_READ_INSTRUCTIONS, project_context(rx, acting, project_row["id"])
            )
            rows = rx.fetchall("SELECT * FROM roles WHERE project_id = ? ORDER BY name", (project_row["id"],))
        return [role_view(r, project, instructions=see) for r in rows]
