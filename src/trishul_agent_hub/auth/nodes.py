"""Node management and bootstrap (H2.02).

Provider and role names come from the loaded project configuration (hard rule 9). Every
creation emits ``node.created`` in the same transaction; the bootstrap acts as ``owner``.
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.auth.tokens import generate_token, hash_token, store_token
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.config.schemas import ProjectConfig
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.projects import project_by_name
from trishul_agent_hub.domain.roles import role_row
from trishul_agent_hub.errors import DomainValidationError, GuardFailed, NotFound
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import check_participant_name
from trishul_agent_hub.store.db import Store, Tx

NODE_KINDS = ("owner", "controller", "policy", "runtime", "gateway", "orchestrator", "specialist")
# Kinds a caller may create; owner and policy are the built-in singletons seeded by migration.
CREATABLE_KINDS = ("controller", "runtime", "gateway", "orchestrator", "specialist")
# Kinds that can be a participant of a project (conversation partners).
PARTICIPANT_KINDS = ("orchestrator", "specialist")
BOOTSTRAP_NODES = (("controller", "controller"), ("runtime", "runtime"))
BOOTSTRAP_TOKEN_IDENTITIES = ("owner", *(identity for identity, _ in BOOTSTRAP_NODES))

_KINDS_TEXT = ", ".join(NODE_KINDS)
_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENTITY_NODE = "node"
_OP_CREATE = "node.create"


def insert_node(
    tx: Tx,
    events: EventLog,
    clock: Clock,
    ids: IdFactory,
    actor: str,
    identity: str,
    kind: str,
    provider: str | None,
    role: str | None,
    project_id: str | None = None,
    name: str | None = None,
) -> str:
    """Insert an ``active`` node and emit ``node.created``, inside the caller's write transaction.

    A participant of a project has its ``project_id`` and ``name``; its identity is the address.
    """
    node_id = ids.new()
    tx.execute(
        "INSERT INTO nodes (id, identity, kind, provider, role, project_id, name, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (node_id, identity, kind, provider, role, project_id, name, format_ts(clock.now())),
    )
    details: dict[str, Any] = {"identity": identity, "kind": kind, "provider": provider, "role": role}
    if project_id is not None:
        details["project_id"] = project_id
        details["name"] = name
    events.emit(tx, _ENTITY_NODE, node_id, ev.NODE_CREATED, actor, details)
    return node_id


def check_identity(identity: str) -> None:
    """Raise unless ``identity`` is a valid node identity."""
    if not _IDENTITY_RE.match(identity):
        raise DomainValidationError(
            "identity must be 1-128 characters: letters, digits, dot, underscore or dash, "
            "starting with a letter or digit"
        )


@dataclass(frozen=True)
class Node:
    """A ``nodes`` row without token material."""

    id: str
    identity: str
    kind: str
    provider: str | None
    role: str | None
    status: str
    created_at: str | None
    has_token: bool
    token_issued_at: str | None
    revoked_at: str | None
    project_id: str | None = None
    name: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Node:
        """Build a node from a ``nodes`` row."""
        return cls(
            id=row["id"],
            identity=row["identity"],
            kind=row["kind"],
            provider=row["provider"],
            role=row["role"],
            status=row["status"],
            created_at=row["created_at"],
            has_token=row["token_sha256"] is not None,
            token_issued_at=row["token_issued_at"],
            revoked_at=row["revoked_at"],
            project_id=row["project_id"],
            name=row["name"],
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Node:
        """Inverse of ``to_dict``."""
        return cls(**data)


@dataclass(frozen=True)
class BootstrapResult:
    """Identities created and identities that were given a token by ``bootstrap``."""

    created: tuple[str, ...]
    issued: tuple[str, ...]


class NodeService:
    """Create and list nodes; bootstrap the built-in set."""

    def __init__(
        self, store: Store, clock: Clock, ids: IdFactory, config: ProjectConfig | None = None
    ) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._config = config
        self._events = EventLog(clock, ids)

    def create_node(
        self,
        actor: str,
        identity: str,
        kind: str,
        provider: str | None,
        role: str | None,
        idempotency_key: str,
    ) -> Node:
        """Owner only. Create an ``active`` node; provider and role must be configured names.

        The idempotency key is required. The actor is authorized against the current database
        state before the replay cache is read, so a replay is never served to an actor who is
        no longer allowed to create nodes.
        """
        request = {"identity": identity, "kind": kind, "provider": provider, "role": role}

        def fn(tx: Tx) -> dict[str, Any]:
            self._validate(identity, kind, provider, role)
            if tx.fetchone("SELECT 1 FROM nodes WHERE identity = ?", (identity,)) is not None:
                raise GuardFailed("identity_exists", f"a node with identity {identity!r} already exists")
            node_id = self._insert(tx, actor, identity, kind, provider, role)
            return self._read(tx, node_id).to_dict()

        if not idempotency_key or not idempotency_key.strip():
            raise DomainValidationError("idempotency_key must be a non-empty string")
        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.NODE_CREATE, Context())
            return Node.from_dict(
                run_idempotent(tx, self._clock, actor, _OP_CREATE, idempotency_key, request, fn)
            )

    def create_participant(
        self,
        actor: str,
        project: str,
        name: str,
        role: str,
        provider: str | None,
        idempotency_key: str,
        kind: str = "specialist",
    ) -> Node:
        """Owner only. Create an ``active`` participant of a project; its identity is ``<project>/<name>``.

        The role must be defined in the project (``role_unknown`` otherwise). The provider is metadata.
        """
        request = {"project": project, "name": name, "role": role, "provider": provider, "kind": kind}

        def fn(tx: Tx) -> dict[str, Any]:
            check_participant_name(name)
            if kind not in PARTICIPANT_KINDS:
                raise DomainValidationError(f"a participant is one of: {', '.join(PARTICIPANT_KINDS)}")
            if (
                provider is not None
                and self._config is not None
                and provider not in self._config.providers.providers
            ):
                raise DomainValidationError(f"provider {provider!r} is not in the project configuration")
            project_row = project_by_name(tx, project)
            role_row(tx, project_row["id"], role)
            identity = f"{project}/{name}"
            if (
                tx.fetchone(
                    "SELECT 1 FROM nodes WHERE identity = ? OR (project_id = ? AND name = ?)",
                    (identity, project_row["id"], name),
                )
                is not None
            ):
                raise GuardFailed("identity_exists", f"participant {identity!r} already exists")
            node_id = insert_node(
                tx,
                self._events,
                self._clock,
                self._ids,
                actor,
                identity,
                kind,
                provider,
                role,
                project_row["id"],
                name,
            )
            return self._read(tx, node_id).to_dict()

        if not idempotency_key or not idempotency_key.strip():
            raise DomainValidationError("idempotency_key must be a non-empty string")
        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.NODE_CREATE, Context())
            return Node.from_dict(
                run_idempotent(tx, self._clock, actor, "participant.create", idempotency_key, request, fn)
            )

    def list_nodes(self, actor: str) -> list[Node]:
        """Owner only. All nodes ordered by identity."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.NODE_LIST, Context())
            rows = rx.fetchall("SELECT * FROM nodes ORDER BY identity")
        return [Node.from_row(r) for r in rows]

    def resolve(self, identity: str) -> Node:
        """Look a node up by identity (used by thub, whose caller is already authenticated)."""
        with self._store.read() as rx:
            row = rx.fetchone("SELECT * FROM nodes WHERE identity = ?", (identity,))
        if row is None:
            raise NotFound("node", identity)
        return Node.from_row(row)

    def bootstrap(self, deliver_tokens: Callable[[dict[str, str]], None]) -> BootstrapResult:
        """Create the missing built-in nodes and give a token to every one that never had one.

        ``deliver_tokens`` receives the new plaintext tokens (identity to token) before any
        hash is stored, outside every transaction, so a failed delivery leaves no token that
        nobody holds. It is not called when there is nothing to issue. Existing tokens,
        including revoked ones, are never re-issued.
        """
        with self._store.read() as rx:
            existing = {r["identity"]: r for r in rx.fetchall("SELECT * FROM nodes")}
        needing = tuple(
            identity
            for identity in BOOTSTRAP_TOKEN_IDENTITIES
            if identity not in existing or self._never_had_token(existing[identity])
        )
        tokens = {identity: generate_token() for identity in needing}
        if tokens:
            deliver_tokens(dict(tokens))
        created: list[str] = []
        issued: list[str] = []
        with self._store.write() as tx:
            owner = tx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
            if owner is None:
                raise NotFound("node", "owner")
            for identity, kind in BOOTSTRAP_NODES:
                if tx.fetchone("SELECT 1 FROM nodes WHERE identity = ?", (identity,)) is None:
                    self._insert(tx, owner["id"], identity, kind, None, None)
                    created.append(identity)
            for identity in needing:
                row = tx.fetchone("SELECT * FROM nodes WHERE identity = ?", (identity,))
                assert row is not None
                if not self._never_had_token(row):
                    continue
                store_token(
                    tx, self._events, self._clock, owner["id"], row["id"], hash_token(tokens[identity])
                )
                issued.append(identity)
        return BootstrapResult(tuple(created), tuple(issued))

    @staticmethod
    def _never_had_token(row: sqlite3.Row) -> bool:
        return row["token_sha256"] is None and row["token_issued_at"] is None

    def _validate(self, identity: str, kind: str, provider: str | None, role: str | None) -> None:
        check_identity(identity)
        if kind not in NODE_KINDS:
            raise DomainValidationError(f"unknown node kind {kind!r}; expected one of {_KINDS_TEXT}")
        if kind not in CREATABLE_KINDS:
            raise GuardFailed("kind_not_creatable", f"{kind} nodes are built in and cannot be created")
        if provider is None and role is None:
            return
        if self._config is None:
            raise DomainValidationError("provider and role need a project configuration")
        if provider is not None and provider not in self._config.providers.providers:
            raise DomainValidationError(f"provider {provider!r} is not in the project configuration")
        if role is not None and role not in self._config.roles.roles:
            raise DomainValidationError(f"role {role!r} is not in the project configuration")

    def _insert(
        self, tx: Tx, actor: str, identity: str, kind: str, provider: str | None, role: str | None
    ) -> str:
        return insert_node(tx, self._events, self._clock, self._ids, actor, identity, kind, provider, role)

    @staticmethod
    def _read(tx: Tx, node_id: str) -> Node:
        row = tx.fetchone("SELECT * FROM nodes WHERE id = ?", (node_id,))
        assert row is not None
        return Node.from_row(row)
