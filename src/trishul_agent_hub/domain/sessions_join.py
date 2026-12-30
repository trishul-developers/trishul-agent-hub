"""Session handles and joining (messenger.md sections 6.2 and 6.3).

A chat joins a role with ``session_join`` and gets a **session handle**, ``<binding_id>.<mac>``. The
MAC is an HMAC of the binding id under the hub's claim key with its own label, so the hub can check
a handle without storing it. Every later call from an app credential passes the handle as
``session``; the hub resolves it to the participant of the open binding and acts as that
participant (hard rule 7). A handle is valid only with the app credential that made its binding and
only while the binding is open. Nothing here stores or logs a handle.
"""

import hashlib
import hmac
import json
import sqlite3
from typing import Any

from trishul_agent_hub.auth.nodes import insert_node
from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.bindings import ENTITY_BINDING, end_binding, open_binding_of
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.participants import participant_by_address
from trishul_agent_hub.domain.projects import project_root
from trishul_agent_hub.domain.protocol import AGENT_PROTOCOL
from trishul_agent_hub.domain.roles import role_row
from trishul_agent_hub.errors import (
    DomainValidationError,
    GuardFailed,
    NotJoined,
    ParticipantInUse,
    ParticipantIsHeadless,
    ProjectNotRegistered,
    RoleMismatch,
    SessionEnded,
    SessionInvalid,
    SessionNotApplicable,
    Unauthenticated,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import address_of, check_participant_name, node_project
from trishul_agent_hub.messaging.inbox_wait import InboxSignal, visible_count
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Store, Tx

HANDLE_LABEL = "agent-hub.session.v1"
# 128 bits of the HMAC: enough that a handle cannot be guessed, short enough to paste.
HANDLE_MAC_HEX_CHARS = 32
NOT_JOINED_TEXT = (
    "This app session has not joined a role yet. If the project is new, call project_register with "
    "its directory. Then call session_join with the role you were given and the project directory, "
    "and pass the session it returns as `session` on every later call."
)
_OP_JOIN = "session.join"
_OP_LEAVE = "session.leave"
_OP_END = "binding.end"
_BOUND_SQL = (
    "SELECT b.id AS binding_id, b.node_id, b.app_credential_id, b.ended_at, b.end_reason, "
    "n.identity, n.kind, n.provider AS node_provider, n.role "
    "FROM session_bindings b JOIN nodes n ON n.id = b.node_id WHERE b.id = ?"
)


def handle_mac(claim_key: bytes, binding_id: str) -> str:
    """The MAC part of a handle: an HMAC of the binding id with the session label."""
    message = json.dumps([HANDLE_LABEL, binding_id], separators=(",", ":"))
    return hmac.new(claim_key, message.encode("utf-8"), hashlib.sha256).hexdigest()[:HANDLE_MAC_HEX_CHARS]


def make_handle(claim_key: bytes, binding_id: str) -> str:
    """The session handle of an open binding. Derived on demand; never stored."""
    return f"{binding_id}.{handle_mac(claim_key, binding_id)}"


def binding_id_of(claim_key: bytes, handle: str) -> str:
    """The binding a handle names, or ``SessionInvalid`` when its MAC does not verify."""
    binding_id, dot, mac = handle.rpartition(".")
    if not dot or not binding_id or not mac:
        raise SessionInvalid("session handle is malformed; call session_join again")
    expected = handle_mac(claim_key, binding_id)
    if not hmac.compare_digest(mac.encode("utf-8"), expected.encode("utf-8")):
        raise SessionInvalid("session handle is not valid; call session_join again")
    return binding_id


class SessionService:
    """Join, leave and resolve sessions; the owner's list and end of bindings."""

    def __init__(
        self, store: Store, clock: Clock, ids: IdFactory, claim_key: bytes, inbox: InboxSignal | None = None
    ) -> None:
        if len(claim_key) != 32:
            raise ValueError("claim_key must be 32 bytes")
        self._store = store
        self._clock = clock
        self._ids = ids
        self._claim_key = claim_key
        self._inbox = inbox
        self._events = EventLog(clock, ids)

    # ------------------------------------------------------------------ resolving a call

    def actor_for_call(self, actor: Actor, session: str | None) -> Actor:
        """The actor a tool call acts as.

        A node or run token already names its node, so it takes no ``session``. An app credential
        needs one: the open binding it names becomes the acting participant. Refused: a session
        for a node token (``session_not_applicable``), no session (``not_joined``), a handle that
        does not verify or belongs to another credential (``session_invalid``), an ended binding
        (``session_ended``).
        """
        if actor.app_credential_id is None:
            if session is not None:
                raise SessionNotApplicable(
                    "session is for app credentials only; a node or run token already names its participant"
                )
            return actor
        if session is None:
            raise NotJoined(NOT_JOINED_TEXT)
        binding_id = binding_id_of(self._claim_key, session)
        with self._store.read() as rx:
            row = rx.fetchone(_BOUND_SQL, (binding_id,))
        if row is None or row["app_credential_id"] != actor.app_credential_id:
            raise SessionInvalid("session handle does not belong to this app credential")
        if row["ended_at"] is not None:
            raise SessionEnded(
                f"this session ended ({row['end_reason']}); call session_join again to take a role"
            )
        self._touch(row["node_id"])
        return Actor(
            node_id=row["node_id"],
            identity=row["identity"],
            kind=row["kind"],
            provider=row["node_provider"],
            role=row["role"],
            binding_id=binding_id,
            app_credential_id=actor.app_credential_id,
        )

    def _touch(self, node_id: str) -> None:
        """Note that the participant's chat made a call. In memory only: ``last_seen_at`` is a
        diagnostic and is not stored, so a read writes nothing and emits no event (messenger.md 6.3).
        """
        if self._inbox is not None:
            self._inbox.touch(node_id, format_ts(self._clock.now()))

    def _last_seen(self, node_id: str) -> str | None:
        return self._inbox.last_seen_at(node_id) if self._inbox is not None else None

    def whoami_view(self, actor: Actor) -> dict[str, Any]:
        """The participant an open binding acts as: address, role, its instructions and pending count.

        The binding is checked by ``load_actor`` in the same snapshot as the read, so an actor whose
        session ended or was replaced after it was resolved gets ``SessionEnded``, never the view.
        """
        with self._store.read() as rx:
            load_actor(rx, actor.ref)
            row = rx.fetchone(
                "SELECT n.id, n.name, n.role, p.name AS project_name, r.instructions AS instructions, "
                "b.id AS binding_id FROM session_bindings b JOIN nodes n ON n.id = b.node_id "
                "JOIN projects p ON p.id = n.project_id "
                "LEFT JOIN roles r ON r.project_id = n.project_id AND r.name = n.role "
                "WHERE b.id = ?",
                (actor.binding_id,),
            )
            pending = visible_count(rx, format_ts(self._clock.now()), actor.node_id) if row else 0
        if row is None:
            raise SessionInvalid("session is not open")
        return {
            "binding_id": row["binding_id"],
            "address": f"{row['project_name']}/{row['name']}",
            "project": row["project_name"],
            "name": row["name"],
            "role": row["role"],
            "role_instructions": row["instructions"],
            "pending": pending,
        }

    def node_whoami_view(self, actor: Actor) -> dict[str, Any]:
        """The participant a node or run token acts as: address, role, instructions, and pending count."""
        with self._store.read() as rx:
            load_actor(rx, actor.ref)
            row = rx.fetchone(
                "SELECT n.id, n.name, n.role, p.name AS project_name, r.instructions AS instructions "
                "FROM nodes n "
                "LEFT JOIN projects p ON p.id = n.project_id "
                "LEFT JOIN roles r ON r.project_id = n.project_id AND r.name = n.role "
                "WHERE n.id = ?",
                (actor.node_id,),
            )
            pending = visible_count(rx, format_ts(self._clock.now()), actor.node_id) if row else 0
        project_name = row["project_name"] if row and row["project_name"] else None
        name = row["name"] if row and row["name"] else actor.identity
        role = row["role"] if row and row["role"] else actor.role
        address = f"{project_name}/{name}" if project_name else name
        res: dict[str, Any] = {
            "address": address,
            "name": name,
            "role_instructions": row["instructions"] if row else None,
            "pending": pending,
        }
        if project_name:
            res["project"] = project_name
        if role:
            res["role"] = role
        return res

    # ------------------------------------------------------------------ join and leave

    def join(
        self,
        actor: Actor,
        *,
        role: str,
        idempotency_key: str,
        project: str | None = None,
        project_dir: str | None = None,
        name: str | None = None,
        replace: bool = False,
    ) -> dict[str, Any]:
        """Bind this app session to a participant of a role; returns the new session handle.

        Give exactly one of ``project`` (a name) and ``project_dir``. With ``name`` the participant
        is that one (created when it is new); without it a new ``<role>-<n>`` is created. A
        participant with an open binding is refused unless ``replace`` takes it over.
        """
        require_text(idempotency_key, "idempotency_key")
        require_text(role, "role")
        if (project is None) == (project_dir is None):
            raise DomainValidationError("give exactly one of project and project_dir")
        if name is not None:
            check_participant_name(name)
        if not isinstance(replace, bool):
            raise DomainValidationError("replace must be true or false")
        root = project_root(project_dir) if project_dir is not None else None  # runs Git: outside the tx
        request = {
            "project": project,
            "root": root.key if root else None,
            "role": role,
            "name": name,
            "replace": replace,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            return self._join_once(
                tx,
                actor,
                role,
                project,
                root.key if root else None,
                root.path if root else None,
                name,
                replace,
            )

        with self._store.write() as tx:
            authorize(actor, Operation.SESSION_JOIN, Context())
            result = run_idempotent(tx, self._clock, actor.node_id, _OP_JOIN, idempotency_key, request, fn)
        return {**result, "session": make_handle(self._claim_key, result["binding_id"])}

    def _join_once(
        self,
        tx: Tx,
        actor: Actor,
        role: str,
        project: str | None,
        root_key: str | None,
        root_path: str | None,
        name: str | None,
        replace: bool,
    ) -> dict[str, Any]:
        credential = tx.fetchone(
            "SELECT provider, revoked_at FROM app_credentials WHERE id = ?", (actor.app_credential_id,)
        )
        if credential is None or credential["revoked_at"] is not None:
            raise Unauthenticated("the app credential was revoked; a new one is needed")
        project_row = self._project(tx, project, root_key, root_path)
        project_id = project_row["id"]
        role_info = role_row(tx, project_id, role)
        now = format_ts(self._clock.now())
        if name is None:
            name = self._free_name(tx, project_id, role)
        address = f"{project_row['name']}/{name}"
        node = tx.fetchone("SELECT * FROM nodes WHERE project_id = ? AND name = ?", (project_id, name))
        replaced = False
        if node is None:
            if tx.fetchone("SELECT 1 FROM nodes WHERE identity = ?", (address,)) is not None:
                raise GuardFailed("identity_exists", f"a node with identity {address!r} already exists")
            node_id = insert_node(
                tx,
                self._events,
                self._clock,
                self._ids,
                actor.node_id,
                address,
                "specialist",
                credential["provider"],
                role,
                project_id,
                name,
            )
        else:
            node_id = node["id"]
            if node["status"] != "active":
                raise GuardFailed("participant_retired", f"participant {address!r} is {node['status']}")
            if node["role"] != role:
                raise RoleMismatch(
                    f"{address!r} has role {node['role']!r}, not {role!r}",
                    {"address": address, "role": node["role"]},
                )
            agent = tx.fetchone("SELECT mode FROM agents WHERE node_id = ?", (node_id,))
            if agent is not None and agent["mode"] == "headless":
                raise ParticipantIsHeadless(
                    f"{address!r} is a headless participant that the runner starts; a chat cannot join it",
                    {"address": address},
                )
            holder = open_binding_of(tx, node_id)
            if holder is not None:
                if not replace:
                    raise ParticipantInUse(
                        f"{address!r} is in use by another chat",
                        {
                            "address": address,
                            "joined_at": holder["joined_at"],
                            "last_seen_at": self._last_seen(node_id),
                        },
                    )
                end_binding(
                    tx,
                    self._events,
                    actor.node_id,
                    holder,
                    reason="replaced",
                    event_type=ev.SESSION_REPLACED,
                    now=now,
                )
                replaced = True
        binding_id = self._ids.new()
        tx.execute(
            "INSERT INTO session_bindings (id, node_id, app_credential_id, provider, joined_at, version) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (binding_id, node_id, actor.app_credential_id, credential["provider"], now),
        )
        self._events.emit(
            tx,
            ENTITY_BINDING,
            binding_id,
            ev.SESSION_JOINED,
            actor.node_id,
            {"binding_id": binding_id, "address": address, "role": role, "replaced": replaced},
        )
        return {
            "binding_id": binding_id,
            "address": address,
            "project": project_row["name"],
            "name": name,
            "role": role,
            "role_instructions": role_info["instructions"],
            "protocol": AGENT_PROTOCOL,
            "pending": visible_count(tx, now, node_id),
            "replaced": replaced,
        }

    @staticmethod
    def _project(tx: Tx, project: str | None, root_key: str | None, root_path: str | None) -> sqlite3.Row:
        if root_key is not None:
            row = tx.fetchone("SELECT * FROM projects WHERE root = ?", (root_key,))
            if row is None:
                raise ProjectNotRegistered(
                    f"{root_path!r} is not a registered project; call project_register first",
                    {"root": root_path},
                )
            return row
        row = tx.fetchone("SELECT * FROM projects WHERE name = ?", (project,))
        if row is None:
            raise ProjectNotRegistered(
                f"no registered project named {project!r}; call project_register first", {"project": project}
            )
        return row

    def _free_name(self, tx: Tx, project_id: str, role: str) -> str:
        """The first ``<role>-<n>`` (n from 1) that no participant of the project holds."""
        number = 1
        while True:
            candidate = f"{role}-{number}"
            if (
                tx.fetchone("SELECT 1 FROM nodes WHERE project_id = ? AND name = ?", (project_id, candidate))
                is None
            ):
                check_participant_name(candidate)
                return candidate
            number += 1

    def leave(self, actor: Actor, *, idempotency_key: str) -> dict[str, Any]:
        """End this chat's open binding. Its claims expire on their own and go to the next holder."""
        require_text(idempotency_key, "idempotency_key")

        def fn(tx: Tx) -> dict[str, Any]:
            binding = tx.fetchone("SELECT * FROM session_bindings WHERE id = ?", (actor.binding_id,))
            if binding is None or binding["ended_at"] is not None:
                raise SessionEnded("this session already ended")
            node = tx.fetchone("SELECT * FROM nodes WHERE id = ?", (binding["node_id"],))
            assert node is not None
            address = address_of(tx, node)
            end_binding(
                tx,
                self._events,
                actor.node_id,
                binding,
                reason="left",
                event_type=ev.SESSION_LEFT,
                now=format_ts(self._clock.now()),
            )
            return {"binding_id": binding["id"], "address": address, "left": True}

        with self._store.write() as tx:
            authorize(actor, Operation.SESSION_LEAVE, Context())
            return run_idempotent(
                tx,
                self._clock,
                actor.node_id,
                _OP_LEAVE,
                idempotency_key,
                {"binding_id": actor.binding_id},
                fn,
            )

    # ------------------------------------------------------------------ owner: list and end

    def list_bindings(self, actor: str) -> list[dict[str, Any]]:
        """Every open binding: its address, role, app credential, join and last-seen times."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.BINDING_LIST, Context())
            rows = rx.fetchall(
                "SELECT b.id AS binding_id, b.node_id, b.joined_at, b.provider, b.app_credential_id, "
                "n.identity, n.name, n.role, p.name AS project_name "
                "FROM session_bindings b JOIN nodes n ON n.id = b.node_id "
                "LEFT JOIN projects p ON p.id = n.project_id "
                "WHERE b.ended_at IS NULL ORDER BY b.joined_at, b.id"
            )
        return [
            {
                "binding_id": r["binding_id"],
                "address": f"{r['project_name']}/{r['name']}" if r["project_name"] else r["identity"],
                "role": r["role"],
                "provider": r["provider"],
                "app_credential_id": r["app_credential_id"],
                "joined_at": r["joined_at"],
                "last_seen_at": self._last_seen(r["node_id"]),
            }
            for r in rows
        ]

    def end_by_address(self, actor: str, address: str, *, idempotency_key: str) -> dict[str, Any]:
        """End the open binding of a participant (owner only; ``thub session end``)."""
        require_text(idempotency_key, "idempotency_key")
        require_text(address, "address")

        def fn(tx: Tx) -> dict[str, Any]:
            node, _ = participant_by_address(tx, address, node_project(tx, actor))
            binding = open_binding_of(tx, node["id"])
            if binding is None:
                raise GuardFailed("no_open_session", f"{address!r} has no open session")
            end_binding(
                tx,
                self._events,
                actor,
                binding,
                reason="ended_by_owner",
                event_type=ev.SESSION_LEFT,
                now=format_ts(self._clock.now()),
            )
            return {"binding_id": binding["id"], "address": address, "ended": True}

        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.BINDING_END, Context())
            return run_idempotent(tx, self._clock, actor, _OP_END, idempotency_key, {"address": address}, fn)
