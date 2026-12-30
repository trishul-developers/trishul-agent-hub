"""Agents and sessions (PLAN_V2 sections 5.1 and 5.3).

An agent is a node of kind ``specialist`` (or a bound ``controller`` or ``orchestrator``) plus an
``agents`` row that says which profile it runs, how (headless, interactive or manual) and, for a
headless agent, on which runner and in which working directory. The node's ``provider`` and ``role``
stay the single source for both. Every operation is one write transaction that checks the matrix
first (rule 1), checks ``expected_version`` where the row is versioned (rule 4), may be wrapped by
an idempotency key (rule 5) and emits its events in the same transaction (rule 3).
"""

import json
import sqlite3
from dataclasses import replace
from typing import Any

from trishul_agent_hub.auth.nodes import check_identity, insert_node
from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.config.enums import Effort
from trishul_agent_hub.config.schemas import ProfileTarget, ProjectConfig, RoleConfig
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.bindings import end_binding, open_binding_of
from trishul_agent_hub.domain.catalog import CatalogProvider
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.paths import Flavor, check_flavor, is_under, normalise
from trishul_agent_hub.domain.projects import project_by_name, project_context
from trishul_agent_hub.domain.roles import role_row
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    GuardFailed,
    NotFound,
    OwnerApprovalRequired,
    ProviderChangeForbidden,
    VersionConflict,
    WorkdirInUse,
    WorkdirInvalid,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import check_participant_name
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Rx, Store, Tx

ENTITY_AGENT = "agent"
ENTITY_SESSION = "session"
MODES = ("headless", "interactive", "manual")
APPROVALS = ("read_only", "workspace", "full")
SESSION_POLICIES = ("fresh", "resume")
_APPROVAL_RANK = {"read_only": 0, "workspace": 1, "full": 2}
_BINDABLE_KINDS = ("controller", "orchestrator", "specialist")
_AGENT_MANAGERS = ("owner", "controller", "orchestrator")
_ACTIVE_RUN_STATES = ("starting", "running")
_RECENT_RUNS = 5

_AGENT_SELECT = (
    "SELECT a.*, n.identity AS identity, n.kind AS kind, n.provider AS provider, n.role AS role, "
    "r.identity AS runner_identity FROM agents a JOIN nodes n ON n.id = a.node_id "
    "LEFT JOIN nodes r ON r.id = a.runner_node"
)


def approval_rank(role: RoleConfig | None) -> int:
    """How much a role may do without asking: ``read_only`` < ``workspace`` < ``full``."""
    return 0 if role is None else _APPROVAL_RANK[role.approval]


def load_agent(db: Tx | Rx, identity: str) -> sqlite3.Row:
    """The agent row (with its node's facts) for ``identity``, or ``NotFound``."""
    row = db.fetchone(f"{_AGENT_SELECT} WHERE n.identity = ?", (identity,))
    if row is None:
        raise NotFound("agent", identity)
    return row


def load_agent_by_node(db: Tx | Rx, node_id: str) -> sqlite3.Row:
    """The agent row for a node id, or ``NotFound``."""
    row = db.fetchone(f"{_AGENT_SELECT} WHERE a.node_id = ?", (node_id,))
    if row is None:
        raise NotFound("agent", node_id)
    return row


def agent_view(row: sqlite3.Row) -> dict[str, Any]:
    """The public form of an agent row."""
    return {
        "identity": row["identity"],
        "node_id": row["node_id"],
        "kind": row["kind"],
        "role": row["role"],
        "provider": row["provider"],
        "profile": row["profile"],
        "model": row["model"],
        "effort": row["effort"],
        "mode": row["mode"],
        "runner": row["runner_identity"],
        "workdir": row["workdir"],
        "approval": row["approval"],
        "max_turn_minutes": row["max_turn_minutes"],
        "session_policy": row["session_policy"],
        "status": row["status"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def session_view(row: sqlite3.Row) -> dict[str, Any]:
    """The public form of a session row."""
    return {
        "id": row["id"],
        "agent_node": row["agent_node"],
        "task_id": row["task_id"],
        "provider_session_ref": row["provider_session_ref"],
        "state": row["state"],
        "run_count": row["run_count"],
        "last_run_at": row["last_run_at"],
        "version": row["version"],
        "created_at": row["created_at"],
    }


def run_summary(row: sqlite3.Row) -> dict[str, Any]:
    """A run as listed inside an agent or by ``GET /v1/runs`` (no token material)."""
    return {
        "id": row["id"],
        "agent_node": row["agent_node"],
        "session_id": row["session_id"],
        "runner_node": row["runner_node"],
        "provider": row["provider"],
        "profile": row["profile"],
        "state": row["state"],
        "expires_at": row["expires_at"],
        "pid": row["pid"],
        "exit_code": row["exit_code"],
        "hub_mutations": row["hub_mutations"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "detail": json.loads(row["detail"]),
    }


def resolve_profile(config: ProjectConfig, name: str) -> ProfileTarget:
    """The catalog profile ``name``, or a validation error."""
    target = config.profiles.profiles.get(name)
    if target is None:
        raise DomainValidationError(f"profile {name!r} is not in the catalog")
    return target


DIRECT_PREFIX = "direct:"


def resolve_direct(config: ProjectConfig, provider: str, model: str, effort: str) -> ProfileTarget:
    """The target of a participant that names its provider, model and effort without a profile.

    ``model`` is a key of the provider's models in the catalog, or the model's id; the effort must be one
    the model lists. Anything else is a validation error that says what is allowed.
    """
    provider_cfg = config.providers.providers.get(provider)
    if provider_cfg is None:
        known = ", ".join(sorted(config.providers.providers))
        raise DomainValidationError(f"provider {provider!r} is not in the catalog (known: {known})")
    key = model if model in provider_cfg.models else None
    if key is None:
        key = next((k for k, m in provider_cfg.models.items() if m.id == model), None)
    if key is None:
        known = ", ".join(sorted(provider_cfg.models))
        raise DomainValidationError(
            f"model {model!r} is not a model of provider {provider!r} (known: {known})"
        )
    allowed = [str(e) for e in provider_cfg.models[key].efforts]
    if effort not in allowed:
        raise DomainValidationError(
            f"effort {effort!r} is not allowed for model {key!r} of provider {provider!r} "
            f"(allowed: {', '.join(allowed)})"
        )
    return ProfileTarget(provider=provider, model=key, effort=Effort(effort))


def direct_label(target: ProfileTarget) -> str:
    """The value ``agents.profile`` holds for a participant without a catalog profile."""
    return f"{DIRECT_PREFIX}{target.provider}/{target.model}/{target.effort}"


def agent_target(config: ProjectConfig, row: sqlite3.Row) -> ProfileTarget | None:
    """The provider, model and effort an agent runs with: its own, or its profile's (None when gone)."""
    if row["model"] is not None:
        return ProfileTarget(provider=row["provider"], model=row["model"], effort=Effort(row["effort"]))
    return config.profiles.profiles.get(row["profile"])


def check_pool_member(config: ProjectConfig, role_name: str, profile: str) -> RoleConfig:
    """The role ``role_name`` (a validation error when unknown), checking ``profile`` is in its pool."""
    role = config.roles.roles.get(role_name)
    if role is None:
        raise DomainValidationError(f"role {role_name!r} is not in the catalog")
    if profile not in config.pools.pools.get(role.pool, []):
        raise DomainValidationError(f"profile {profile!r} is not in pool {role.pool!r} of role {role_name!r}")
    return role


def _authority(
    acting: Actor, config: ProjectConfig, *, provider: str | None, roles: list[str | None], runner: str | None
) -> Context:
    """The facts an agent operation is judged on (orchestrator scope, approval ceiling)."""
    involved = [config.roles.roles.get(name) if name is not None else None for name in roles]
    own = config.roles.roles.get(acting.role) if acting.role is not None else None
    return Context(
        target_provider=provider,
        target_runner_node=runner,
        role_manageable=all(role is not None and role.orchestrator_may_manage for role in involved),
        approval_within_ceiling=all(approval_rank(role) <= approval_rank(own) for role in involved),
    )


def _active_run(db: Tx | Rx, node_id: str) -> sqlite3.Row | None:
    return db.fetchone(
        "SELECT * FROM runs WHERE agent_node = ? AND state IN ('starting', 'running')", (node_id,)
    )


def retire_node(tx: Tx, events: EventLog, actor: str, node_id: str, identity: str, now: str) -> None:
    """Revoke the node's token, end its chat session, mark it retired and archive the sessions of an
    agent on it. A retired participant cannot act through a session any more (messenger.md 6.2).
    """
    node = tx.fetchone("SELECT token_sha256 FROM nodes WHERE id = ?", (node_id,))
    assert node is not None
    tx.execute(
        "UPDATE nodes SET status = 'retired', token_sha256 = NULL, revoked_at = ? WHERE id = ?",
        (now, node_id),
    )
    if node["token_sha256"] is not None:
        events.emit(tx, "node", node_id, ev.TOKEN_REVOKED, actor, {"identity": identity})
    binding = open_binding_of(tx, node_id)
    if binding is not None:
        end_binding(
            tx, events, actor, binding, reason="participant_retired", event_type=ev.SESSION_LEFT, now=now
        )
    for session in tx.fetchall(
        "SELECT * FROM sessions WHERE agent_node = ? AND state <> 'archived' ORDER BY created_at, id",
        (node_id,),
    ):
        _archive_session(tx, events, actor, session)


def _archive_session(tx: Tx, events: EventLog, actor: str, session: sqlite3.Row) -> None:
    updated = tx.execute(
        "UPDATE sessions SET state = 'archived', version = version + 1 WHERE id = ? AND version = ?",
        (session["id"], session["version"]),
    )
    if updated != 1:
        raise VersionConflict("session", session["id"], session["version"], -1)
    events.emit(
        tx,
        ENTITY_SESSION,
        session["id"],
        ev.SESSION_ARCHIVED,
        actor,
        {"session_id": session["id"], "agent_node": session["agent_node"], "task_id": session["task_id"]},
    )


class AgentService:
    """Create, change and read agents and their sessions."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory, catalog: CatalogProvider) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._catalog = catalog
        self._events = EventLog(clock, ids)

    def _now(self) -> str:
        return format_ts(self._clock.now())

    # ------------------------------------------------------------------ placement

    def _placement(
        self, tx: Tx, runner_identity: str, workdir: str, *, exclude_node: str | None
    ) -> tuple[str, str, str]:
        """``(runner_node_id, workdir, workdir_key)`` for a headless agent, validated.

        The runner must have said hello; the workdir must normalise to a path under one of its roots
        (``workdir_invalid``) and no other live agent of the runner may use it (``workdir_in_use``).
        """
        runner = tx.fetchone(
            "SELECT n.id AS id, r.path_flavor AS path_flavor, r.workdir_roots AS workdir_roots "
            "FROM nodes n LEFT JOIN runners r ON r.node_id = n.id "
            "WHERE n.identity = ? AND n.kind = 'runtime'",
            (runner_identity,),
        )
        if runner is None:
            raise NotFound("runner", runner_identity)
        if runner["path_flavor"] is None:
            raise GuardFailed("runner_not_registered", f"runner {runner_identity!r} has not said hello yet")
        flavor: Flavor = check_flavor(runner["path_flavor"])
        key = normalise(flavor, workdir)
        roots = [str(root) for root in json.loads(runner["workdir_roots"])]
        if not any(is_under(flavor, root, key) for root in roots):
            raise WorkdirInvalid(
                f"workdir {workdir!r} is not under any workdir root of runner {runner_identity!r}",
                {"workdir": workdir, "roots": roots},
            )
        clash = tx.fetchone(
            "SELECT n.identity AS identity FROM agents a JOIN nodes n ON n.id = a.node_id "
            "WHERE a.runner_node = ? AND a.workdir_key = ? AND a.status <> 'retired' AND a.node_id IS NOT ?",
            (runner["id"], key, exclude_node),
        )
        if clash is not None:
            raise WorkdirInUse(
                f"workdir {workdir!r} is already used by agent {clash['identity']!r}",
                {"workdir": workdir, "agent": clash["identity"]},
            )
        return str(runner["id"]), workdir, key

    @staticmethod
    def _check_mode(mode: str, runner: str | None, workdir: str | None) -> None:
        if mode not in MODES:
            raise DomainValidationError(f"mode must be one of {', '.join(MODES)}")
        if mode == "headless" and (runner is None or workdir is None):
            raise DomainValidationError("a headless agent needs a runner and a workdir")
        if (runner is None) != (workdir is None):
            raise DomainValidationError("runner and workdir are given together")

    # ------------------------------------------------------------------ create and bind

    def create(
        self,
        actor: str,
        identity: str,
        role: str,
        profile: str,
        mode: str,
        runner: str | None,
        workdir: str | None,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``agent_create``: a new ``specialist`` node and its agent row. Headless agents get no token."""
        require_text(idempotency_key, "idempotency_key")
        require_text(identity, "identity")
        require_text(role, "role")
        require_text(profile, "profile")
        request = {
            "identity": identity,
            "role": role,
            "profile": profile,
            "mode": mode,
            "runner": runner,
            "workdir": workdir,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            check_identity(identity)
            self._check_mode(mode, runner, workdir)
            if tx.fetchone("SELECT 1 FROM nodes WHERE identity = ?", (identity,)) is not None:
                raise GuardFailed("identity_exists", f"a node with identity {identity!r} already exists")
            placement = (
                self._placement(tx, runner, workdir, exclude_node=None) if runner and workdir else None
            )
            now = self._now()
            node_id = insert_node(
                tx, self._events, self._clock, self._ids, actor, identity, "specialist", target.provider, role
            )
            tx.execute(
                "INSERT INTO agents (node_id, profile, mode, runner_node, workdir, workdir_key, status, "
                "version, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                (
                    node_id,
                    profile,
                    mode,
                    placement[0] if placement else None,
                    placement[1] if placement else None,
                    placement[2] if placement else None,
                    str(actor),
                    now,
                    now,
                ),
            )
            self._events.emit(
                tx,
                ENTITY_AGENT,
                node_id,
                ev.AGENT_CREATED,
                actor,
                {"identity": identity, "role": role, "profile": profile, "mode": mode, "runner": runner},
            )
            return agent_view(load_agent(tx, identity))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            if acting.kind not in _AGENT_MANAGERS:
                raise Forbidden(
                    Operation.AGENT_CREATE.value, f"{acting.kind} node {acting.identity!r} may not do this"
                )
            config = self._catalog.current().config
            target = resolve_profile(config, profile)
            check_pool_member(config, role, profile)
            authorize(
                acting,
                Operation.AGENT_CREATE,
                _authority(acting, config, provider=target.provider, roles=[role], runner=None),
            )
            return run_idempotent(tx, self._clock, actor, "agent.create", idempotency_key, request, fn)

    def bind(
        self,
        actor: str,
        identity: str,
        profile: str,
        mode: str,
        runner: str | None,
        workdir: str | None,
        role: str | None,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``agent.bind`` (owner, ``thub agent bind``): give an existing node an agent row.

        Makes the controller (or an orchestrator) runnable. The node's provider becomes the profile's
        provider; its role is set when ``role`` is given.
        """
        require_text(idempotency_key, "idempotency_key")
        require_text(identity, "identity")
        require_text(profile, "profile")
        request = {
            "identity": identity,
            "profile": profile,
            "mode": mode,
            "runner": runner,
            "workdir": workdir,
            "role": role,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            self._check_mode(mode, runner, workdir)
            node = tx.fetchone("SELECT * FROM nodes WHERE identity = ?", (identity,))
            if node is None:
                raise NotFound("node", identity)
            if node["kind"] not in _BINDABLE_KINDS:
                raise GuardFailed("kind_not_bindable", f"a {node['kind']} node cannot run as an agent")
            if tx.fetchone("SELECT 1 FROM agents WHERE node_id = ?", (node["id"],)) is not None:
                raise GuardFailed("agent_exists", f"node {identity!r} already has an agent row")
            effective_role = role if role is not None else node["role"]
            if effective_role is not None:
                check_pool_member(config, effective_role, profile)
            placement = (
                self._placement(tx, runner, workdir, exclude_node=None) if runner and workdir else None
            )
            now = self._now()
            tx.execute(
                "UPDATE nodes SET provider = ?, role = ? WHERE id = ?",
                (target.provider, effective_role, node["id"]),
            )
            tx.execute(
                "INSERT INTO agents (node_id, profile, mode, runner_node, workdir, workdir_key, status, "
                "version, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                (
                    node["id"],
                    profile,
                    mode,
                    placement[0] if placement else None,
                    placement[1] if placement else None,
                    placement[2] if placement else None,
                    str(actor),
                    now,
                    now,
                ),
            )
            self._events.emit(
                tx,
                ENTITY_AGENT,
                node["id"],
                ev.AGENT_BOUND,
                actor,
                {
                    "identity": identity,
                    "role": effective_role,
                    "profile": profile,
                    "mode": mode,
                    "runner": runner,
                },
            )
            return agent_view(load_agent(tx, identity))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            authorize(acting, Operation.AGENT_BIND, Context())
            config = self._catalog.current().config
            target = resolve_profile(config, profile)
            return run_idempotent(tx, self._clock, actor, "agent.bind", idempotency_key, request, fn)

    def add_participant(
        self,
        actor: str,
        project: str,
        name: str,
        role: str,
        profile: str | None,
        runner: str,
        workdir: str,
        approval: str = "workspace",
        max_turn_minutes: int = 30,
        session_policy: str = "fresh",
        *,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``participant_add`` (messenger.md section 9): a headless participant of a project.

        It runs with a catalog ``profile`` or, without one, with the ``provider``, ``model`` and ``effort``
        given directly (all three, checked against the catalog's providers; no profile entry is needed).

        A ``manage`` participant of the project adds one with ``read_only`` or ``workspace`` approval;
        the owner with any approval (architect ruling M3 on ``AGENT_BIND``, PLAN D10). The role is a
        role of the project, the profile comes from the catalog, and the runner and workdir pass the
        same checks as every headless agent. The execution settings are stored on the agent row.
        """
        require_text(idempotency_key, "idempotency_key")
        check_participant_name(name)
        require_text(role, "role")
        direct = (provider, model, effort)
        if profile is not None:
            require_text(profile, "profile")
            if any(value is not None for value in direct):
                raise DomainValidationError("give a profile, or provider, model and effort, not both")
        elif any(value is None for value in direct):
            raise DomainValidationError("give a profile, or all of provider, model and effort")
        else:
            for field, value in (("provider", provider), ("model", model), ("effort", effort)):
                require_text(value, field)
        require_text(runner, "runner")
        require_text(workdir, "workdir")
        if approval not in APPROVALS:
            raise DomainValidationError(f"approval must be one of {', '.join(APPROVALS)}")
        if session_policy not in SESSION_POLICIES:
            raise DomainValidationError(f"session_policy must be one of {', '.join(SESSION_POLICIES)}")
        if (
            not isinstance(max_turn_minutes, int)
            or isinstance(max_turn_minutes, bool)
            or max_turn_minutes < 1
        ):
            raise DomainValidationError("max_turn_minutes must be a positive integer")
        request = {
            "project": project,
            "name": name,
            "role": role,
            "profile": profile,
            "provider": provider,
            "model": model,
            "effort": effort,
            "runner": runner,
            "workdir": workdir,
            "approval": approval,
            "max_turn_minutes": max_turn_minutes,
            "session_policy": session_policy,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            project_row = project_by_name(tx, project)
            role_row(tx, project_row["id"], role)
            identity = f"{project}/{name}"
            clash = tx.fetchone(
                "SELECT 1 FROM nodes WHERE identity = ? OR (project_id = ? AND name = ?)",
                (identity, project_row["id"], name),
            )
            if clash is not None:
                raise GuardFailed("identity_exists", f"participant {identity!r} already exists")
            placement = self._placement(tx, runner, workdir, exclude_node=None)
            now = self._now()
            node_id = insert_node(
                tx,
                self._events,
                self._clock,
                self._ids,
                actor,
                identity,
                "specialist",
                target.provider,
                role,
                project_row["id"],
                name,
            )
            tx.execute(
                "INSERT INTO agents (node_id, profile, model, effort, mode, runner_node, workdir, "
                "workdir_key, approval, max_turn_minutes, session_policy, status, version, created_by, "
                "created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'headless', ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?)",
                (
                    node_id,
                    stored_profile,
                    target.model if profile is None else None,
                    str(target.effort) if profile is None else None,
                    placement[0],
                    placement[1],
                    placement[2],
                    approval,
                    max_turn_minutes,
                    session_policy,
                    str(actor),
                    now,
                    now,
                ),
            )
            self._events.emit(
                tx,
                ENTITY_AGENT,
                node_id,
                ev.PARTICIPANT_ADDED,
                actor,
                {
                    "address": identity,
                    "role": role,
                    "profile": stored_profile,
                    "provider": target.provider,
                    "model": target.model,
                    "effort": str(target.effort),
                    "runner": runner,
                    "workdir": workdir,
                    "approval": approval,
                    "max_turn_minutes": max_turn_minutes,
                    "session_policy": session_policy,
                },
            )
            return agent_view(load_agent(tx, identity))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            project_row = project_by_name(tx, project)
            context = replace(project_context(tx, acting, project_row["id"]), approval_requested=approval)
            authorize(acting, Operation.AGENT_BIND, context)
            config = self._catalog.current().config
            if profile is not None:
                target = resolve_profile(config, profile)
                stored_profile = profile
            else:
                assert provider is not None and model is not None and effort is not None
                target = resolve_direct(config, provider, model, effort)
                stored_profile = direct_label(target)
            return run_idempotent(tx, self._clock, actor, "participant.add", idempotency_key, request, fn)

    # ------------------------------------------------------------------ update

    def update(
        self,
        actor: str,
        identity: str,
        expected_version: int,
        *,
        role: str | None = None,
        profile: str | None = None,
        mode: str | None = None,
        runner: str | None = None,
        workdir: str | None = None,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``agent_update``: change role, profile, mode or placement; a field left None is unchanged."""
        require_text(idempotency_key, "idempotency_key")
        require_text(identity, "identity")
        if all(value is None for value in (role, profile, mode, runner, workdir)):
            raise DomainValidationError("give at least one field to change")
        request = {
            "identity": identity,
            "expected_version": expected_version,
            "role": role,
            "profile": profile,
            "mode": mode,
            "runner": runner,
            "workdir": workdir,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = load_agent(tx, identity)
            if row["version"] != expected_version:
                raise VersionConflict("agent", identity, expected_version, row["version"])
            if row["status"] == "retired":
                raise GuardFailed("agent_retired", f"agent {identity!r} is retired")
            if profile is not None and resolve_profile(config, profile).provider != row["provider"]:
                raise ProviderChangeForbidden(
                    f"profile {profile!r} is on another provider than agent {identity!r} ({row['provider']})",
                    {"agent": identity, "provider": row["provider"], "profile": profile},
                )
            new_role = role if role is not None else row["role"]
            new_profile = profile if profile is not None else row["profile"]
            direct_agent = row["model"] is not None and profile is None
            if new_role is not None and (role is not None or profile is not None) and not direct_agent:
                check_pool_member(config, new_role, new_profile)
            new_mode = mode if mode is not None else row["mode"]
            new_runner = runner if runner is not None else row["runner_identity"]
            new_workdir = workdir if workdir is not None else row["workdir"]
            self._check_mode(new_mode, new_runner, new_workdir)
            changes: dict[str, list[Any]] = {}
            columns: dict[str, Any] = {}
            if new_profile != row["profile"]:
                changes["profile"] = [row["profile"], new_profile]
                columns.update(profile=new_profile, model=None, effort=None)
            if new_mode != row["mode"]:
                changes["mode"] = [row["mode"], new_mode]
                columns["mode"] = new_mode
            placement_changed = (new_runner, new_workdir) != (row["runner_identity"], row["workdir"])
            if placement_changed:
                if new_runner is not None and new_workdir is not None:
                    node_id, kept, key = self._placement(
                        tx, new_runner, new_workdir, exclude_node=row["node_id"]
                    )
                    columns.update(runner_node=node_id, workdir=kept, workdir_key=key)
                else:
                    columns.update(runner_node=None, workdir=None, workdir_key=None)
                changes["runner"] = [row["runner_identity"], new_runner]
                changes["workdir"] = [row["workdir"], new_workdir]
            if new_role != row["role"]:
                changes["role"] = [row["role"], new_role]
            if not changes:
                raise DomainValidationError("the agent already has these values")
            if set(changes) - {"role"} and _active_run(tx, row["node_id"]) is not None:
                raise GuardFailed("agent_busy", f"agent {identity!r} has a run in progress")
            now = self._now()
            if "role" in changes:
                tx.execute("UPDATE nodes SET role = ? WHERE id = ?", (new_role, row["node_id"]))
            self._bump_agent(tx, row, columns, now)
            self._events.emit(
                tx,
                ENTITY_AGENT,
                row["node_id"],
                ev.AGENT_UPDATED,
                actor,
                {"identity": identity, "changes": changes},
            )
            return agent_view(load_agent(tx, identity))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            if acting.kind not in _AGENT_MANAGERS:
                raise Forbidden(
                    Operation.AGENT_UPDATE.value, f"{acting.kind} node {acting.identity!r} may not do this"
                )
            row = load_agent(tx, identity)
            config = self._catalog.current().config
            if role is not None and role not in config.roles.roles:
                raise DomainValidationError(f"role {role!r} is not in the catalog")
            roles = [row["role"], role] if role is not None else [row["role"]]
            authorize(
                acting,
                Operation.AGENT_UPDATE,
                _authority(acting, config, provider=row["provider"], roles=roles, runner=None),
            )
            if role is not None and acting.kind != "owner":
                widening = approval_rank(config.roles.roles[role]) > approval_rank(
                    config.roles.roles.get(row["role"] or "")
                )
                if widening:
                    raise OwnerApprovalRequired(["role.approval"], None)
            return run_idempotent(tx, self._clock, actor, "agent.update", idempotency_key, request, fn)

    @staticmethod
    def _bump_agent(tx: Tx, row: sqlite3.Row, columns: dict[str, Any], now: str) -> None:
        assignments = {**columns, "version": row["version"] + 1, "updated_at": now}
        sql = ", ".join(f"{name} = ?" for name in assignments)
        updated = tx.execute(
            f"UPDATE agents SET {sql} WHERE node_id = ? AND version = ?",
            (*assignments.values(), row["node_id"], row["version"]),
        )
        if updated != 1:
            raise VersionConflict("agent", row["identity"], row["version"], -1)

    # ------------------------------------------------------------------ pause, resume, retire

    def pause(
        self, actor: str, identity: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """``agent_pause``: stop new runs. The manager scope and the runtime that runs the agent may."""
        return self._set_status(actor, identity, expected_version, idempotency_key, "pause")

    def resume(
        self, actor: str, identity: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """``agent_resume``: a paused agent may run again."""
        return self._set_status(actor, identity, expected_version, idempotency_key, "resume")

    def retire(
        self, actor: str, identity: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """``agent_retire``: revoke the node token, archive sessions, keep tasks (reassigned by others)."""
        return self._set_status(actor, identity, expected_version, idempotency_key, "retire")

    def _set_status(
        self, actor: str, identity: str, expected_version: int, idempotency_key: str, verb: str
    ) -> dict[str, Any]:
        require_text(idempotency_key, "idempotency_key")
        require_text(identity, "identity")
        operation = {
            "pause": Operation.AGENT_PAUSE,
            "resume": Operation.AGENT_RESUME,
            "retire": Operation.AGENT_RETIRE,
        }[verb]
        request = {"identity": identity, "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            row = load_agent(tx, identity)
            if row["version"] != expected_version:
                raise VersionConflict("agent", identity, expected_version, row["version"])
            allowed = {"pause": ("active",), "resume": ("paused",), "retire": ("active", "paused")}[verb]
            if row["status"] not in allowed:
                raise GuardFailed("agent_status", f"cannot {verb} an agent that is {row['status']}")
            target_status = {"pause": "paused", "resume": "active", "retire": "retired"}[verb]
            now = self._now()
            columns: dict[str, Any] = {"status": target_status}
            if verb == "retire":
                self._retire_node(tx, actor, row, now)
            self._bump_agent(tx, row, columns, now)
            event_type = {"pause": ev.AGENT_PAUSED, "resume": ev.AGENT_RESUMED, "retire": ev.AGENT_RETIRED}[
                verb
            ]
            self._events.emit(
                tx,
                ENTITY_AGENT,
                row["node_id"],
                event_type,
                actor,
                {"identity": identity, "from": row["status"], "to": target_status},
            )
            return agent_view(load_agent(tx, identity))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            row = load_agent(tx, identity)
            config = self._catalog.current().config
            authorize(
                acting,
                operation,
                _authority(
                    acting, config, provider=row["provider"], roles=[row["role"]], runner=row["runner_node"]
                ),
            )
            return run_idempotent(tx, self._clock, actor, f"agent.{verb}", idempotency_key, request, fn)

    def _retire_node(self, tx: Tx, actor: str, row: sqlite3.Row, now: str) -> None:
        retire_node(tx, self._events, actor, row["node_id"], row["identity"], now)

    # ------------------------------------------------------------------ reads

    def list_agents(
        self, actor: str, role: str | None = None, provider: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """``agent_list``: agents, optionally by role, provider or status (read for every node)."""
        clauses: list[str] = []
        params: list[str] = []
        for column, value in (("n.role", role), ("n.provider", provider), ("a.status", status)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.AGENT_READ, Context())
            rows = rx.fetchall(f"{_AGENT_SELECT}{where} ORDER BY n.identity", params)
        return [agent_view(r) for r in rows]

    def get(self, actor: str, identity: str) -> dict[str, Any]:
        """``agent_get``: the agent with its current run, its sessions and its last five runs."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.AGENT_READ, Context())
            row = load_agent(rx, identity)
            current = _active_run(rx, row["node_id"])
            sessions = rx.fetchall(
                "SELECT * FROM sessions WHERE agent_node = ? ORDER BY created_at DESC, id DESC",
                (row["node_id"],),
            )
            recent = rx.fetchall(
                "SELECT * FROM runs WHERE agent_node = ? ORDER BY started_at DESC, id DESC LIMIT ?",
                (row["node_id"], _RECENT_RUNS),
            )
        return {
            **agent_view(row),
            "current_run": run_summary(current) if current is not None else None,
            "sessions": [session_view(s) for s in sessions],
            "recent_runs": [run_summary(r) for r in recent],
        }

    # ------------------------------------------------------------------ sessions

    def list_sessions(self, actor: str, identity: str | None = None) -> list[dict[str, Any]]:
        """``session_list``: your own sessions, or those of any agent you may read.

        With no ``identity`` the result holds every session the actor may read (all of them for the
        owner and the controller, the provider's agents' for an orchestrator, its own for an agent).
        """
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
            if identity is not None:
                agents = [load_agent(rx, identity)]
            else:
                agents = rx.fetchall(f"{_AGENT_SELECT} ORDER BY n.identity")
            result: list[dict[str, Any]] = []
            for agent in agents:
                ctx = Context(target_node=agent["node_id"], target_provider=agent["provider"])
                try:
                    authorize(acting, Operation.SESSION_READ, ctx)
                except Forbidden:
                    if identity is not None:
                        raise
                    continue
                for session in rx.fetchall(
                    "SELECT * FROM sessions WHERE agent_node = ? ORDER BY created_at, id", (agent["node_id"],)
                ):
                    result.append({**session_view(session), "agent": agent["identity"]})
        return result

    def archive_session(
        self, actor: str, session_id: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """``session_archive``: an archived session is never resumed. A running session cannot be archived."""
        require_text(idempotency_key, "idempotency_key")
        request = {"session_id": session_id, "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            session = _load_session(tx, session_id)
            if session["version"] != expected_version:
                raise VersionConflict("session", session_id, expected_version, session["version"])
            if session["state"] == "archived":
                raise GuardFailed("session_archived", f"session {session_id!r} is already archived")
            if session["state"] == "running":
                raise GuardFailed("session_running", f"session {session_id!r} has a run in progress")
            _archive_session(tx, self._events, actor, session)
            return session_view(_load_session(tx, session_id))

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            session = _load_session(tx, session_id)
            agent = load_agent_by_node(tx, session["agent_node"])
            authorize(
                acting,
                Operation.SESSION_ARCHIVE,
                Context(target_node=agent["node_id"], target_provider=agent["provider"]),
            )
            return run_idempotent(tx, self._clock, actor, "session.archive", idempotency_key, request, fn)


def _load_session(db: Tx | Rx, session_id: str) -> sqlite3.Row:
    row = db.fetchone("SELECT * FROM sessions WHERE id = ?", (session_id,))
    if row is None:
        raise NotFound("session", session_id)
    return row


__all__ = [
    "MODES",
    "AgentService",
    "agent_target",
    "agent_view",
    "approval_rank",
    "check_pool_member",
    "load_agent",
    "load_agent_by_node",
    "resolve_direct",
    "resolve_profile",
    "run_summary",
    "session_view",
]
