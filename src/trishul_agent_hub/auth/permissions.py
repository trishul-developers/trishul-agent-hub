"""Permission matrix (H2.03): one table of rules, checked by the domain services.

Every rule is a pure function of the acting node (``Actor``, read from the credential's node
row) and the facts about the target (``Context``, filled by the service inside its write
transaction). Services call ``authorize`` before they change anything, so a denial leaves no
state change and no event (hard rule 1).
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum

from trishul_agent_hub.errors import Forbidden, GuardFailed, SessionEnded, SessionInvalid
from trishul_agent_hub.store.db import Rx, Tx


class Operation(StrEnum):
    """Every operation the matrix governs."""

    TASK_CREATE = "task.create"
    TASK_CREATE_SUBTASK = "task.create_subtask"
    TASK_ASSIGN = "task.assign"
    TASK_UNASSIGN = "task.unassign"
    TASK_SET_PRIORITY = "task.set_priority"
    TASK_ADD_DEPENDENCY = "task.add_dependency"
    TASK_SET_PARTICIPANTS = "task.set_participants"
    TASK_BLOCK = "task.transition.block"
    TASK_ACCEPT = "task.transition.accept"
    TASK_TRANSITION = "task.transition"
    ATTEMPT_START = "attempt.start"
    ATTEMPT_SUBMIT_CANDIDATE = "attempt.submit_candidate"
    ATTEMPT_FAIL = "attempt.fail"
    MESSAGE_SEND = "message.send"
    INBOX_RECEIVE = "inbox.receive"
    DELIVERY_ACK = "delivery.ack"
    ESCALATION_RAISE = "escalation.raise"
    ESCALATION_RESOLVE = "escalation.resolve"
    NODE_CREATE = "node.create"
    NODE_LIST = "node.list"
    TOKEN_ISSUE = "token.issue"
    TOKEN_REVOKE = "token.revoke"
    TASK_READ = "task.read"
    EVENTS_READ = "events.read"
    ARTIFACT_PUT = "artifact.put"
    ARTIFACT_READ = "artifact.read"
    REVIEW_SUBMIT = "review.submit"
    REVIEW_READ = "review.read"
    CATALOG_READ = "catalog.read"
    CATALOG_VALIDATE = "catalog.validate"
    CATALOG_APPLY = "catalog.apply"
    AGENT_CREATE = "agent.create"
    AGENT_BIND = "agent.bind"
    AGENT_UPDATE = "agent.update"
    AGENT_PAUSE = "agent.pause"
    AGENT_RESUME = "agent.resume"
    AGENT_RETIRE = "agent.retire"
    AGENT_READ = "agent.read"
    SESSION_READ = "session.read"
    SESSION_ARCHIVE = "session.archive"
    PROVIDER_READ = "provider.read"
    PROVIDER_SET = "provider.set"
    TASK_ROUTE = "task.route"
    RUNNER_HELLO = "runner.hello"
    RUNNER_WORK = "runner.work"
    RUN_START = "run.start"
    RUN_FINISH = "run.finish"
    RUN_LIST = "run.list"
    MESSAGE_STATUS = "message.status"
    PROJECT_REGISTER = "project.register"
    PROJECT_LIST = "project.list"
    PROJECT_UPDATE = "project.update"
    PROJECT_REMOVE = "project.remove"
    ROLE_DEFINE = "role.define"
    ROLE_LIST = "role.list"
    ROLE_READ_INSTRUCTIONS = "role.read_instructions"
    PARTICIPANT_LIST = "participant.list"
    PARTICIPANT_REMOVE = "participant.remove"
    APP_CREDENTIAL_ISSUE = "app_credential.issue"
    APP_CREDENTIAL_REVOKE = "app_credential.revoke"
    BINDING_LIST = "binding.list"
    BINDING_END = "binding.end"
    SESSION_JOIN = "session.join"
    SESSION_LEAVE = "session.leave"
    INBOX_WAIT = "inbox.wait"


class ActingNode(str):
    """A node id that also carries the run and the session binding it acts under (None if none).

    Services take the acting node as a plain id string; this subclass is that string, so every
    service signature and stored value is unchanged, while ``EventLog.emit`` and the delivery
    claim read ``run_id`` from it (PLAN_V2 section 5.2). ``load_actor`` reads ``binding_id`` and
    checks it against the database inside the caller's transaction (messenger.md section 6.2).
    It is only made by ``Actor.ref``, from the credential.
    """

    __slots__ = ("binding_id", "run_id")
    run_id: str | None
    binding_id: str | None

    def __new__(cls, node_id: str, run_id: str | None = None, binding_id: str | None = None) -> ActingNode:
        obj = super().__new__(cls, node_id)
        obj.run_id = run_id
        obj.binding_id = binding_id
        return obj


def run_id_of(actor: str) -> str | None:
    """The run an acting node id was authenticated for, or None."""
    return actor.run_id if isinstance(actor, ActingNode) else None


def binding_id_of(actor: str) -> str | None:
    """The session binding an acting node id was authenticated for, or None."""
    return actor.binding_id if isinstance(actor, ActingNode) else None


@dataclass(frozen=True)
class Actor:
    """The acting node, as stored in its ``nodes`` row, and the run its credential is for."""

    node_id: str
    identity: str
    kind: str
    provider: str | None = None
    role: str | None = None
    run_id: str | None = None
    # the session binding a chat acts under (app credential plus session handle), else None
    binding_id: str | None = None
    # the app credential the request authenticated with (None for node and run tokens)
    app_credential_id: str | None = None

    @property
    def ref(self) -> ActingNode:
        """The node id to hand to a service, carrying ``run_id``."""
        return ActingNode(self.node_id, self.run_id, self.binding_id)


@dataclass(frozen=True)
class Context:
    """Facts about the target of an operation; unused fields keep their defaults."""

    has_task: bool = False
    task_owner_node: str | None = None
    task_owner_provider: str | None = None
    participants: frozenset[str] = field(default_factory=frozenset)
    role_task_kinds: frozenset[str] = field(default_factory=frozenset)
    recipient_node: str | None = None
    audience: str | None = None
    message_type: str | None = None
    # agent, session and provider operations
    target_node: str | None = None
    target_provider: str | None = None
    target_runner_node: str | None = None
    # the task owner's agent runs on this runner (None: no agent row)
    owner_runner_node: str | None = None
    # the role involved may be managed by an orchestrator, and its approval is within the
    # acting orchestrator's own ceiling
    role_manageable: bool = False
    approval_within_ceiling: bool = False
    requested_state: str | None = None
    # messenger operations: facts about the project and message the call is about
    actor_manages: bool = False  # the actor is a participant of the project whose role has ``manage``
    same_project: bool = False  # the actor is a participant of the project
    project_is_empty: bool = False  # the project has no role yet (the bootstrap rule)
    message_sender: str | None = None
    # the approval a headless participant would be added with (participant_add, architect ruling M3)
    approval_requested: str | None = None

    @classmethod
    def for_task(cls, row: sqlite3.Row, **extra: object) -> Context:
        """Context of an existing ``tasks`` row."""
        return cls(
            has_task=True,
            task_owner_node=row["owner_node"],
            task_owner_provider=row["owner_provider"],
            participants=frozenset(json.loads(row["participants"])),
            **extra,  # type: ignore[arg-type]
        )


_OWNER = "owner"
_CONTROLLER = "controller"
_POLICY = "policy"
_RUNTIME = "runtime"
_ORCHESTRATOR = "orchestrator"
_SPECIALIST = "specialist"

_SEND_BY_COORDINATOR = frozenset({"task_assignment", "dependency_ready"})
# Kinds that take part in conversations; policy, runtime and gateway are software.
_CONVERSING_KINDS = frozenset({_OWNER, _CONTROLLER, _ORCHESTRATOR, _SPECIALIST})


def _kind_in(*kinds: str) -> Callable[[Actor, Context], bool]:
    allowed = frozenset(kinds)
    return lambda actor, ctx: actor.kind in allowed


def _owns(actor: Actor, ctx: Context) -> bool:
    return ctx.task_owner_node is not None and ctx.task_owner_node == actor.node_id


def _participates(actor: Actor, ctx: Context) -> bool:
    return actor.node_id in ctx.participants


def sees_all_tasks(actor: Actor) -> bool:
    """Owner, controller and policy see every task; other nodes only their own."""
    return actor.kind in (_OWNER, _CONTROLLER, _POLICY)


def _can_access_task(actor: Actor, ctx: Context) -> bool:
    return sees_all_tasks(actor) or _owns(actor, ctx) or _participates(actor, ctx)


def _create_subtask(actor: Actor, ctx: Context) -> bool:
    if actor.kind in (_OWNER, _CONTROLLER):
        return True
    if actor.kind == _ORCHESTRATOR:
        return actor.provider is not None and actor.provider == ctx.task_owner_provider
    return actor.kind == _SPECIALIST and "subtask" in ctx.role_task_kinds and _owns(actor, ctx)


def _owner_or_controller_or_task_owner(actor: Actor, ctx: Context) -> bool:
    return actor.kind in (_OWNER, _CONTROLLER) or _owns(actor, ctx)


def _attempt_start_or_fail(actor: Actor, ctx: Context) -> bool:
    """The task owner, or the runtime node that runs the owner's agent."""
    return _owns(actor, ctx) or (
        actor.kind == _RUNTIME
        and ctx.owner_runner_node is not None
        and ctx.owner_runner_node == actor.node_id
    )


def _send_message(actor: Actor, ctx: Context) -> bool:
    if not ctx.has_task:
        return actor.kind in _CONVERSING_KINDS
    if ctx.message_type in _SEND_BY_COORDINATOR:
        return actor.kind in (_OWNER, _CONTROLLER, _POLICY)
    return actor.kind in (_OWNER, _CONTROLLER) or _owns(actor, ctx) or _participates(actor, ctx)


def _is_recipient(actor: Actor, ctx: Context) -> bool:
    return ctx.recipient_node is not None and ctx.recipient_node == actor.node_id


def _resolve_escalation(actor: Actor, ctx: Context) -> bool:
    if ctx.audience == "controller":
        return actor.kind in (_OWNER, _CONTROLLER)
    if ctx.audience == "owner":
        # PLAN_V2 section 5.1: owner and controller resolve task-less escalations; task escalations
        # addressed to the owner stay owner-only.
        return actor.kind == _OWNER or (not ctx.has_task and actor.kind == _CONTROLLER)
    return False


def _artifact_access(actor: Actor, ctx: Context) -> bool:
    if ctx.has_task:
        return _can_access_task(actor, ctx)
    return actor.kind in (_OWNER, _CONTROLLER)


def _submit_review(actor: Actor, ctx: Context) -> bool:
    """A reviewer-capable node that takes part in the task but does not own it."""
    return actor.kind == _SPECIALIST and _participates(actor, ctx) and not _owns(actor, ctx)


_COORDINATORS = _kind_in(_OWNER, _CONTROLLER)


def _runs_agent(actor: Actor, ctx: Context) -> bool:
    return (
        actor.kind == _RUNTIME
        and ctx.target_runner_node is not None
        and ctx.target_runner_node == actor.node_id
    )


def _manages_own_provider(actor: Actor, ctx: Context) -> bool:
    """An orchestrator acts only inside its own provider, on roles that allow it, within its ceiling."""
    return (
        actor.kind == _ORCHESTRATOR
        and actor.provider is not None
        and actor.provider == ctx.target_provider
        and ctx.role_manageable
        and ctx.approval_within_ceiling
    )


def _manage_agent(actor: Actor, ctx: Context) -> bool:
    return actor.kind in (_OWNER, _CONTROLLER) or _manages_own_provider(actor, ctx)


def _pause_agent(actor: Actor, ctx: Context) -> bool:
    return _manage_agent(actor, ctx) or _runs_agent(actor, ctx)


def _read_session(actor: Actor, ctx: Context) -> bool:
    if actor.kind in (_OWNER, _CONTROLLER) or actor.node_id == ctx.target_node:
        return True
    return (
        actor.kind == _ORCHESTRATOR and actor.provider is not None and actor.provider == ctx.target_provider
    )


def _archive_session(actor: Actor, ctx: Context) -> bool:
    if actor.kind in (_OWNER, _CONTROLLER):
        return True
    return (
        actor.kind == _ORCHESTRATOR and actor.provider is not None and actor.provider == ctx.target_provider
    )


def _set_provider(actor: Actor, ctx: Context) -> bool:
    if actor.kind == _OWNER:
        return True
    return actor.kind == _CONTROLLER and ctx.requested_state in ("paused", "available")


def _route_task(actor: Actor, ctx: Context) -> bool:
    if actor.kind in (_OWNER, _CONTROLLER):
        return True
    return (
        actor.kind == _ORCHESTRATOR and actor.provider is not None and actor.provider == ctx.target_provider
    )


def _define_role(actor: Actor, ctx: Context) -> bool:
    """The owner, a ``manage`` participant of the project, or anyone while the project has no role."""
    return actor.kind == _OWNER or ctx.actor_manages or ctx.project_is_empty


def _manage_participants(actor: Actor, ctx: Context) -> bool:
    return actor.kind == _OWNER or ctx.actor_manages


def _bind_agent(actor: Actor, ctx: Context) -> bool:
    """The owner binds any approval; a ``manage`` participant of the project only a ``workspace`` or less.

    ``thub agent bind`` passes no project facts, so it stays owner-only; ``participant_add`` fills them.
    """
    if actor.kind == _OWNER:
        return True
    return ctx.actor_manages and ctx.approval_requested in ("read_only", "workspace")


def _read_role_instructions(actor: Actor, ctx: Context) -> bool:
    return actor.kind == _OWNER or ctx.same_project


def _is_message_sender(actor: Actor, ctx: Context) -> bool:
    return ctx.message_sender is not None and ctx.message_sender == actor.node_id


def _unjoined_app_caller(actor: Actor, ctx: Context) -> bool:
    """An app credential that has not yet joined: the only caller that may join (messenger.md 6.2)."""
    return actor.app_credential_id is not None and actor.binding_id is None


def _bound_chat(actor: Actor, ctx: Context) -> bool:
    """A chat acting under an open session binding (its handle was checked by the caller)."""
    return actor.binding_id is not None


PERMISSIONS: dict[Operation, Callable[[Actor, Context], bool]] = {
    Operation.TASK_CREATE: _COORDINATORS,
    Operation.TASK_CREATE_SUBTASK: _create_subtask,
    Operation.TASK_ASSIGN: _COORDINATORS,
    Operation.TASK_UNASSIGN: _COORDINATORS,
    Operation.TASK_SET_PRIORITY: _COORDINATORS,
    Operation.TASK_ADD_DEPENDENCY: _COORDINATORS,
    Operation.TASK_SET_PARTICIPANTS: _COORDINATORS,
    Operation.TASK_BLOCK: _owner_or_controller_or_task_owner,
    Operation.TASK_ACCEPT: _COORDINATORS,
    Operation.TASK_TRANSITION: _kind_in(_OWNER, _CONTROLLER, _POLICY),
    Operation.ATTEMPT_START: _attempt_start_or_fail,
    Operation.ATTEMPT_SUBMIT_CANDIDATE: _owns,
    Operation.ATTEMPT_FAIL: _attempt_start_or_fail,
    Operation.MESSAGE_SEND: _send_message,
    Operation.INBOX_RECEIVE: _is_recipient,
    Operation.DELIVERY_ACK: _is_recipient,
    Operation.ESCALATION_RAISE: _can_access_task,
    Operation.ESCALATION_RESOLVE: _resolve_escalation,
    Operation.NODE_CREATE: _kind_in(_OWNER),
    Operation.NODE_LIST: _kind_in(_OWNER),
    Operation.TOKEN_ISSUE: _kind_in(_OWNER),
    Operation.TOKEN_REVOKE: _kind_in(_OWNER),
    Operation.TASK_READ: _can_access_task,
    Operation.EVENTS_READ: _can_access_task,
    Operation.ARTIFACT_PUT: _artifact_access,
    Operation.ARTIFACT_READ: _artifact_access,
    Operation.REVIEW_SUBMIT: _submit_review,
    Operation.REVIEW_READ: _can_access_task,
    Operation.CATALOG_READ: lambda actor, ctx: True,
    Operation.CATALOG_VALIDATE: _kind_in(_OWNER, _CONTROLLER, _ORCHESTRATOR),
    Operation.CATALOG_APPLY: _COORDINATORS,
    Operation.AGENT_CREATE: _manage_agent,
    Operation.AGENT_BIND: _bind_agent,
    Operation.AGENT_UPDATE: _manage_agent,
    Operation.AGENT_PAUSE: _pause_agent,
    Operation.AGENT_RESUME: _manage_agent,
    Operation.AGENT_RETIRE: _manage_agent,
    Operation.AGENT_READ: lambda actor, ctx: True,
    Operation.SESSION_READ: _read_session,
    Operation.SESSION_ARCHIVE: _archive_session,
    Operation.PROVIDER_READ: lambda actor, ctx: True,
    Operation.PROVIDER_SET: _set_provider,
    Operation.TASK_ROUTE: _route_task,
    Operation.RUNNER_HELLO: _kind_in(_RUNTIME),
    Operation.RUNNER_WORK: _kind_in(_RUNTIME),
    Operation.RUN_START: _runs_agent,
    Operation.RUN_FINISH: _runs_agent,
    Operation.RUN_LIST: _kind_in(_RUNTIME),
    Operation.MESSAGE_STATUS: _is_message_sender,
    Operation.PROJECT_REGISTER: lambda actor, ctx: True,
    Operation.PROJECT_LIST: lambda actor, ctx: True,
    Operation.PROJECT_UPDATE: _manage_participants,
    Operation.PROJECT_REMOVE: _manage_participants,
    Operation.ROLE_DEFINE: _define_role,
    Operation.ROLE_LIST: lambda actor, ctx: True,
    Operation.ROLE_READ_INSTRUCTIONS: _read_role_instructions,
    Operation.PARTICIPANT_LIST: lambda actor, ctx: True,
    Operation.PARTICIPANT_REMOVE: _manage_participants,
    Operation.APP_CREDENTIAL_ISSUE: _kind_in(_OWNER),
    Operation.APP_CREDENTIAL_REVOKE: _kind_in(_OWNER),
    Operation.BINDING_LIST: _kind_in(_OWNER),
    Operation.BINDING_END: _kind_in(_OWNER),
    Operation.SESSION_JOIN: _unjoined_app_caller,
    Operation.SESSION_LEAVE: _bound_chat,
    Operation.INBOX_WAIT: _is_recipient,
}


def is_allowed(actor: Actor, operation: Operation, ctx: Context | None = None) -> bool:
    """Whether the matrix allows ``actor`` to perform ``operation`` (no exception)."""
    return PERMISSIONS[operation](actor, ctx if ctx is not None else Context())


def authorize(actor: Actor, operation: Operation, ctx: Context | None = None) -> None:
    """Raise ``Forbidden`` unless the matrix allows ``actor`` to perform ``operation``."""
    if not is_allowed(actor, operation, ctx):
        raise Forbidden(operation.value, f"{actor.kind} node {actor.identity!r} may not do this")


def load_actor(db: Rx | Tx, node_id: str) -> Actor:
    """Read the acting node; an unknown node id is ``Forbidden`` (it cannot hold any right).

    A chat acting under a session binding is checked here, against the database, in the caller's
    transaction: the binding must still be open and belong to this node, and the node must still be
    active. Ending a binding (a replacement, a leave, a rotated or revoked credential, a retired
    participant) therefore refuses every call that was resolved before it ended.
    """
    row = db.fetchone("SELECT id, identity, kind, provider, role, status FROM nodes WHERE id = ?", (node_id,))
    if row is None:
        raise Forbidden("actor", f"unknown node {node_id!r}")
    binding_id = binding_id_of(node_id)
    app_credential_id = None
    if binding_id is not None:
        app_credential_id = _open_binding_credential(db, node_id, binding_id, row["status"])
    return replace(
        actor_from_row(row),
        run_id=run_id_of(node_id),
        binding_id=binding_id,
        app_credential_id=app_credential_id,
    )


def _open_binding_credential(db: Rx | Tx, node_id: str, binding_id: str, node_status: str) -> str:
    """The app credential of a binding that is open for this node; otherwise a refusal."""
    bound = db.fetchone(
        "SELECT node_id, app_credential_id, ended_at, end_reason FROM session_bindings WHERE id = ?",
        (binding_id,),
    )
    if bound is None or bound["node_id"] != node_id:
        raise SessionInvalid("session handle does not belong to this participant; call session_join again")
    if bound["ended_at"] is not None:
        raise SessionEnded(
            f"this session ended ({bound['end_reason']}); call session_join again to take a role"
        )
    if node_status != "active":
        raise GuardFailed("participant_retired", f"the participant is {node_status}")
    return str(bound["app_credential_id"])


def actor_from_row(row: sqlite3.Row) -> Actor:
    """Build an ``Actor`` from a ``nodes`` row."""
    return Actor(
        node_id=row["id"],
        identity=row["identity"],
        kind=row["kind"],
        provider=row["provider"],
        role=row["role"],
    )
