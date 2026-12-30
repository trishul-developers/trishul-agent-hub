"""Task service (H1.05): create, depend, transition, assign and run attempts.

Every operation is one write transaction that changes rows and emits its events together
(hard rule 3), checks ``expected_version`` on the task (rule 4) and may be wrapped by an
idempotency key (rule 5). Actors are node ids; the caller's credential decides who that is.
"""

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from trishul_agent_hub.auth.permissions import (
    Context,
    Operation,
    authorize,
    load_actor,
    sees_all_tasks,
)
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.task_states import (
    TaskStatus,
    TransitionContext,
    check_transition,
)
from trishul_agent_hub.errors import (
    AttemptLimitReached,
    DependencyCycle,
    DomainValidationError,
    Forbidden,
    GuardFailed,
    NotFound,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Rx, Store, Tx

_OP_CREATE = "task.create"
_OP_DEPENDENCY = "task.add_dependency"
_OP_TRANSITION = "task.transition"
_OP_ASSIGN = "task.assign"
_OP_ATTEMPT_START = "attempt.start"
_OP_ATTEMPT_CANDIDATE = "attempt.submit_candidate"
_OP_ATTEMPT_FAIL = "attempt.fail"
_OP_PARTICIPANTS = "task.set_participants"

_ENTITY_TASK = "task"
_ATTEMPT_STATUSES = (TaskStatus.ASSIGNED, TaskStatus.RUNNING)


@dataclass(frozen=True)
class TaskFields:
    """Caller-supplied fields of a new task."""

    kind: str
    title: str
    objective: str
    acceptance: Any
    risk_tier: str
    priority: int = 100
    parent_id: str | None = None
    base_revision: str | None = None
    branch: str | None = None
    worktree: str | None = None
    portable: bool = False
    attempt_limit: int = 2


@dataclass(frozen=True)
class Task:
    """A ``tasks`` row."""

    id: str
    project_id: str
    parent_id: str | None
    kind: str
    title: str
    objective: str
    acceptance: Any
    risk_tier: str
    owner_node: str | None
    owner_provider: str | None
    status: TaskStatus
    blocked_from: TaskStatus | None
    status_reason: str | None
    priority: int
    base_revision: str | None
    branch: str | None
    worktree: str | None
    portable: bool
    attempt_limit: int
    participants: tuple[str, ...]
    version: int
    created_at: str | None
    updated_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Task:
        """Build a task from a ``tasks`` row."""
        blocked_from = row["blocked_from"]
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            parent_id=row["parent_id"],
            kind=row["kind"],
            title=row["title"],
            objective=row["objective"],
            acceptance=json.loads(row["acceptance"]),
            risk_tier=row["risk_tier"],
            owner_node=row["owner_node"],
            owner_provider=row["owner_provider"],
            status=TaskStatus(row["status"]),
            blocked_from=TaskStatus(blocked_from) if blocked_from is not None else None,
            status_reason=row["status_reason"],
            priority=row["priority"],
            base_revision=row["base_revision"],
            branch=row["branch"],
            worktree=row["worktree"],
            portable=bool(row["portable"]),
            attempt_limit=row["attempt_limit"],
            participants=tuple(json.loads(row["participants"])),
            version=row["version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form (used for stored idempotent results)."""
        data = asdict(self)
        data["status"] = str(self.status)
        data["blocked_from"] = str(self.blocked_from) if self.blocked_from is not None else None
        data["participants"] = list(self.participants)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Task:
        """Inverse of ``to_dict``."""
        blocked_from = data["blocked_from"]
        return cls(
            **{
                **data,
                "status": TaskStatus(data["status"]),
                "blocked_from": TaskStatus(blocked_from) if blocked_from is not None else None,
                "participants": tuple(data["participants"]),
            }
        )


@dataclass(frozen=True)
class Attempt:
    """A ``task_attempts`` row."""

    id: str
    task_id: str
    n: int
    session_id: str | None
    candidate_revision: str | None
    outcome: str | None
    failure_reason: str | None
    started_at: str | None
    ended_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Attempt:
        """Build an attempt from a ``task_attempts`` row."""
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            n=row["n"],
            session_id=row["session_id"],
            candidate_revision=row["candidate_revision"],
            outcome=row["outcome"],
            failure_reason=row["failure_reason"],
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )


@dataclass(frozen=True)
class AttemptResult:
    """The task and attempt after an attempt operation."""

    task: Task
    attempt: Attempt

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form (used for stored idempotent results)."""
        return {"task": self.task.to_dict(), "attempt": asdict(self.attempt)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AttemptResult:
        """Inverse of ``to_dict``."""
        return cls(Task.from_dict(data["task"]), Attempt(**data["attempt"]))


@dataclass(frozen=True)
class TaskFilter:
    """Filters for ``list_tasks``; ``ready_candidates`` selects ``DRAFT`` dependants whose
    prerequisites are all ``ACCEPTED`` (nothing is moved automatically in H1)."""

    status: TaskStatus | str | None = None
    owner: str | None = None
    project: str | None = None
    kind: str | None = None
    ready_candidates: bool = False


def _require_text(value: str | None, name: str) -> str:
    if value is None or not value.strip():
        raise DomainValidationError(f"{name} must be a non-empty string")
    return value


def _json(value: Any, name: str) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise DomainValidationError(f"{name} is not JSON-serialisable: {exc}") from exc


def _parse_status(value: TaskStatus | str) -> TaskStatus:
    try:
        return TaskStatus(value)
    except ValueError as exc:
        raise DomainValidationError(f"unknown task status {value!r}") from exc


def _validate_fields(fields: TaskFields) -> str:
    _require_text(fields.kind, "kind")
    _require_text(fields.title, "title")
    _require_text(fields.objective, "objective")
    _require_text(fields.risk_tier, "risk_tier")
    if fields.attempt_limit < 1:
        raise DomainValidationError("attempt_limit must be >= 1")
    return _json(fields.acceptance, "acceptance")


def _transition_operation(current: TaskStatus, to: TaskStatus) -> Operation:
    """The matrix operation a status change falls under (H2.03)."""
    if to is TaskStatus.BLOCKED:
        return Operation.TASK_BLOCK
    if to is TaskStatus.ACCEPTED:
        return Operation.TASK_ACCEPT
    if to is TaskStatus.ASSIGNED:
        return Operation.TASK_ASSIGN
    if current is TaskStatus.ASSIGNED and to is TaskStatus.READY:
        return Operation.TASK_UNASSIGN
    return Operation.TASK_TRANSITION


class TaskService:
    """Task operations over the store, with injected time and ids."""

    def __init__(
        self,
        store: Store,
        clock: Clock,
        ids: IdFactory,
        roles: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._events = EventLog(clock, ids)
        # role name -> task kinds, from the project configuration (used by task.create_subtask)
        self._role_kinds = {name: frozenset(kinds) for name, kinds in (roles or {}).items()}

    # ------------------------------------------------------------------ plumbing

    def _now(self) -> str:
        return format_ts(self._clock.now())

    def _run(
        self,
        actor: str,
        operation: str,
        key: str | None,
        request: dict[str, Any],
        fn: Callable[[Tx], dict[str, Any]],
    ) -> dict[str, Any]:
        key = _require_text(key, "idempotency_key")
        with self._store.write() as tx:
            if operation == _OP_CREATE:
                parent_id = request["fields"]["parent_id"]
                if parent_id is None:
                    self._authorize(tx, actor, Operation.TASK_CREATE, None)
                else:
                    self._authorize(tx, actor, Operation.TASK_CREATE_SUBTASK, self._load(tx, parent_id))
            else:
                row = self._load(tx, request["task_id"])
                operations = {
                    _OP_DEPENDENCY: Operation.TASK_ADD_DEPENDENCY,
                    _OP_ASSIGN: Operation.TASK_ASSIGN,
                    _OP_ATTEMPT_START: Operation.ATTEMPT_START,
                    _OP_ATTEMPT_CANDIDATE: Operation.ATTEMPT_SUBMIT_CANDIDATE,
                    _OP_ATTEMPT_FAIL: Operation.ATTEMPT_FAIL,
                    _OP_PARTICIPANTS: Operation.TASK_SET_PARTICIPANTS,
                }
                if operation == _OP_TRANSITION:
                    cached = tx.fetchone(
                        "SELECT result FROM idempotency_records "
                        "WHERE caller_node = ? AND operation = ? AND key = ?",
                        (actor, operation, key),
                    )
                    if cached is None:
                        permission = _transition_operation(
                            TaskStatus(row["status"]), TaskStatus(request["to"])
                        )
                    else:
                        result = json.loads(cached["result"])
                        original = result.get("_authorization_operation")
                        if original is None:
                            target = TaskStatus(result["status"])
                            if target is TaskStatus.READY:
                                raise Forbidden(operation, "legacy transition authorization is ambiguous")
                            permission = _transition_operation(target, target)
                        else:
                            permission = Operation(original)
                        cached_row = self._load(tx, result["id"])
                        self._authorize(tx, actor, permission, cached_row)
                    self._authorize(tx, actor, permission, row)
                else:
                    self._authorize(tx, actor, operations[operation], row)
            return run_idempotent(tx, self._clock, actor, operation, key, request, fn)

    @staticmethod
    def _load(db: Tx | Rx, task_id: str) -> sqlite3.Row:
        row = db.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise NotFound("task", task_id)
        return row

    def _authorize(self, db: Tx | Rx, actor: str, operation: Operation, row: sqlite3.Row | None) -> None:
        """Check the matrix for ``actor`` against the task ``row`` (None: no task involved)."""
        acting = load_actor(db, actor)
        kinds = self._role_kinds.get(acting.role, frozenset()) if acting.role else frozenset()
        owner_runner: str | None = None
        if row is not None and row["owner_node"] is not None:
            agent = db.fetchone("SELECT runner_node FROM agents WHERE node_id = ?", (row["owner_node"],))
            owner_runner = agent["runner_node"] if agent is not None else None
        ctx = (
            Context.for_task(row, role_task_kinds=kinds, owner_runner_node=owner_runner)
            if row is not None
            else Context()
        )
        authorize(acting, operation, ctx)

    def _load_authorized(
        self, tx: Tx, actor: str, operation: Operation, task_id: str, expected_version: int
    ) -> sqlite3.Row:
        """Load the task, authorize first, then check ``expected_version`` (rules 1 and 4)."""
        row = self._load(tx, task_id)
        self._authorize(tx, actor, operation, row)
        if row["version"] != expected_version:
            raise VersionConflict("task", task_id, expected_version, row["version"])
        return row

    def _touch(self, tx: Tx, row: sqlite3.Row) -> None:
        """Bump the version of a task whose row changes only by version (dependency, attempt)."""
        self._update(tx, row, {})

    def _update(self, tx: Tx, row: sqlite3.Row, changes: dict[str, Any]) -> None:
        columns = {**changes, "version": row["version"] + 1, "updated_at": self._now()}
        assignments = ", ".join(f"{name} = ?" for name in columns)
        updated = tx.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ? AND version = ?",
            (*columns.values(), row["id"], row["version"]),
        )
        if updated != 1:
            raise VersionConflict("task", row["id"], row["version"], -1)

    def _task(self, tx: Tx, task_id: str) -> Task:
        return Task.from_row(self._load(tx, task_id))

    def _change_status(
        self,
        tx: Tx,
        actor: str,
        row: sqlite3.Row,
        to: TaskStatus,
        *,
        reason: str | None,
        owner_node: str | None = None,
        owner_provider: str | None = None,
        candidate_recorded: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        current = TaskStatus(row["status"])
        blocked_from = TaskStatus(row["blocked_from"]) if row["blocked_from"] is not None else None
        unaccepted: tuple[str, ...] = ()
        if current is TaskStatus.DRAFT and to is TaskStatus.READY:
            unaccepted = tuple(
                r["id"]
                for r in tx.fetchall(
                    "SELECT p.id FROM task_dependencies d JOIN tasks p ON p.id = d.prerequisite_id "
                    "WHERE d.task_id = ? AND p.status <> ? ORDER BY p.id",
                    (row["id"], str(TaskStatus.ACCEPTED)),
                )
            )
        check_transition(
            current,
            to,
            TransitionContext(
                prerequisites_unaccepted=unaccepted,
                owner_node=owner_node,
                candidate_recorded=candidate_recorded,
                reason=reason,
                blocked_from=blocked_from,
            ),
        )
        changes: dict[str, Any] = {
            "status": str(to),
            "status_reason": reason,
            "blocked_from": str(current) if to is TaskStatus.BLOCKED else None,
        }
        sets_owner = current is TaskStatus.READY and to is TaskStatus.ASSIGNED
        if to is TaskStatus.ASSIGNED and not sets_owner and (owner_node or owner_provider):
            raise GuardFailed("owner_not_applicable", f"owner fields are not accepted on {current} -> {to}")
        if sets_owner:
            assert owner_node is not None  # guaranteed by check_transition
            node = tx.fetchone("SELECT provider FROM nodes WHERE id = ?", (owner_node,))
            if node is None:
                raise NotFound("node", owner_node)
            if node["provider"] != owner_provider:
                raise DomainValidationError("owner_provider must match the assigned node provider")
            changes["owner_node"] = owner_node
            changes["owner_provider"] = owner_provider
        elif current is TaskStatus.ASSIGNED and to is TaskStatus.READY:
            changes["owner_node"] = None
            changes["owner_provider"] = None
        self._update(tx, row, changes)
        self._events.emit(
            tx,
            _ENTITY_TASK,
            row["id"],
            ev.TASK_STATUS_CHANGED,
            actor,
            {"from": str(current), "to": str(to), "reason": reason, **(details or {})},
        )
        if sets_owner:
            self._events.emit(
                tx,
                _ENTITY_TASK,
                row["id"],
                ev.TASK_ASSIGNED,
                actor,
                {"owner_node": owner_node, "owner_provider": owner_provider},
            )

    def change_status_in_tx(
        self,
        tx: Tx,
        actor: str,
        task_id: str,
        to: TaskStatus,
        *,
        reason: str | None,
        details: Mapping[str, Any] | None = None,
    ) -> Task:
        """Apply a state-machine transition inside the caller's write transaction.

        For services that have already authorised their own operation (reviews, acceptance):
        this checks the state machine and its guards, bumps the version and emits
        ``task.status_changed`` (with ``details`` merged in), but does not consult the matrix.
        """
        self._change_status(tx, actor, self._load(tx, task_id), to, reason=reason, details=details)
        return self._task(tx, task_id)

    # ------------------------------------------------------------------ operations

    def create_task(
        self,
        actor: str,
        project: str,
        fields: TaskFields,
        idempotency_key: str | None = None,
    ) -> Task:
        """Create a ``DRAFT`` task (version 1) and emit ``task.created``."""
        acceptance = _validate_fields(fields)
        request = {"project": project, "fields": asdict(fields)}

        def fn(tx: Tx) -> dict[str, Any]:
            if fields.parent_id is None:
                self._authorize(tx, actor, Operation.TASK_CREATE, None)
            else:
                self._authorize(tx, actor, Operation.TASK_CREATE_SUBTASK, self._load(tx, fields.parent_id))
            if tx.fetchone("SELECT 1 FROM projects WHERE id = ?", (project,)) is None:
                raise NotFound("project", project)
            task_id = self._ids.new()
            now = self._now()
            tx.execute(
                "INSERT INTO tasks (id, project_id, parent_id, kind, title, objective, acceptance, "
                "risk_tier, status, priority, base_revision, branch, worktree, portable, "
                "attempt_limit, version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    task_id,
                    project,
                    fields.parent_id,
                    fields.kind,
                    fields.title,
                    fields.objective,
                    acceptance,
                    fields.risk_tier,
                    str(TaskStatus.DRAFT),
                    fields.priority,
                    fields.base_revision,
                    fields.branch,
                    fields.worktree,
                    int(fields.portable),
                    fields.attempt_limit,
                    now,
                    now,
                ),
            )
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.TASK_CREATED,
                actor,
                {"project_id": project, "kind": fields.kind, "title": fields.title},
            )
            return self._task(tx, task_id).to_dict()

        return Task.from_dict(self._run(actor, _OP_CREATE, idempotency_key, request, fn))

    def add_dependency(
        self,
        actor: str,
        task_id: str,
        prerequisite_id: str,
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> Task:
        """Make ``task_id`` depend on ``prerequisite_id``; rejects cycles and tasks past ``READY``."""
        request = {
            "task_id": task_id,
            "prerequisite_id": prerequisite_id,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(tx, actor, Operation.TASK_ADD_DEPENDENCY, task_id, expected_version)
            if tx.fetchone("SELECT 1 FROM tasks WHERE id = ?", (prerequisite_id,)) is None:
                raise NotFound("task", prerequisite_id)
            if TaskStatus(row["status"]) not in (TaskStatus.DRAFT, TaskStatus.READY):
                raise GuardFailed(
                    "task_past_ready", f"dependencies cannot be added to a {row['status']} task"
                )
            if tx.fetchone(
                "SELECT 1 FROM task_dependencies WHERE task_id = ? AND prerequisite_id = ?",
                (task_id, prerequisite_id),
            ):
                raise DomainValidationError("dependency already exists")
            path = self._path_to(tx, prerequisite_id, task_id)
            if path is not None:
                raise DependencyCycle((task_id, *path))
            tx.execute(
                "INSERT INTO task_dependencies (task_id, prerequisite_id) VALUES (?, ?)",
                (task_id, prerequisite_id),
            )
            self._touch(tx, row)
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.TASK_DEPENDENCY_ADDED,
                actor,
                {"prerequisite_id": prerequisite_id},
            )
            return self._task(tx, task_id).to_dict()

        return Task.from_dict(self._run(actor, _OP_DEPENDENCY, idempotency_key, request, fn))

    @staticmethod
    def _path_to(tx: Tx, start: str, target: str) -> tuple[str, ...] | None:
        """DFS along prerequisite edges from ``start``; the path to ``target`` or None."""
        if start == target:
            return (start,)
        stack: list[tuple[str, tuple[str, ...]]] = [(start, (start,))]
        seen = {start}
        while stack:
            node, path = stack.pop()
            for r in tx.fetchall(
                "SELECT prerequisite_id FROM task_dependencies WHERE task_id = ? ORDER BY prerequisite_id",
                (node,),
            ):
                nxt = r["prerequisite_id"]
                if nxt == target:
                    return (*path, nxt)
                if nxt not in seen:
                    seen.add(nxt)
                    stack.append((nxt, (*path, nxt)))
        return None

    def transition(
        self,
        actor: str,
        task_id: str,
        to: TaskStatus | str,
        expected_version: int,
        reason: str | None = None,
        idempotency_key: str | None = None,
        *,
        owner_node: str | None = None,
        owner_provider: str | None = None,
    ) -> Task:
        """Apply a state-machine transition with its guards; emits ``task.status_changed``.

        ``owner_node``/``owner_provider`` are the op fields of ``READY -> ASSIGNED``.
        ``RUNNING -> AWAITING_REVIEW`` is only reachable through ``submit_candidate``.
        """
        target = _parse_status(to)
        if (owner_node is not None or owner_provider is not None) and target is not TaskStatus.ASSIGNED:
            raise DomainValidationError("owner fields are only valid when moving to ASSIGNED")
        request = {
            "task_id": task_id,
            "to": str(target),
            "expected_version": expected_version,
            "reason": reason,
            "owner_node": owner_node,
            "owner_provider": owner_provider,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load(tx, task_id)
            self._authorize(tx, actor, _transition_operation(TaskStatus(row["status"]), target), row)
            if target in (TaskStatus.INTEGRATING, TaskStatus.VERIFYING, TaskStatus.ACCEPTED):
                raise DomainValidationError("acceptance states require task.accept")
            if row["version"] != expected_version:
                raise VersionConflict("task", task_id, expected_version, row["version"])
            self._change_status(
                tx, actor, row, target, reason=reason, owner_node=owner_node, owner_provider=owner_provider
            )
            result = self._task(tx, task_id).to_dict()
            result["_authorization_operation"] = _transition_operation(
                TaskStatus(row["status"]), target
            ).value
            return result

        result = self._run(actor, _OP_TRANSITION, idempotency_key, request, fn)
        result.pop("_authorization_operation", None)
        return Task.from_dict(result)

    def assign(
        self,
        actor: str,
        task_id: str,
        owner_node: str,
        owner_provider: str | None,
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> Task:
        """``READY -> ASSIGNED`` with the owner set in the same operation."""
        request = {
            "task_id": task_id,
            "owner_node": owner_node,
            "owner_provider": owner_provider,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(tx, actor, Operation.TASK_ASSIGN, task_id, expected_version)
            self._assign(tx, actor, row, owner_node, owner_provider, reassign=False)
            return self._task(tx, task_id).to_dict()

        return Task.from_dict(self._run(actor, _OP_ASSIGN, idempotency_key, request, fn))

    def _assign(
        self,
        tx: Tx,
        actor: str,
        row: sqlite3.Row,
        owner_node: str,
        owner_provider: str | None,
        *,
        reassign: bool,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Set the owner: ``READY -> ASSIGNED``, shared by ``assign`` and routing (PLAN_V2 section 5.4).

        With ``reassign`` an ``ASSIGNED`` task first returns to ``READY`` in the same transaction, so
        the state machine and its events stay the same as an unassign followed by an assign.
        """
        if reassign and TaskStatus(row["status"]) is TaskStatus.ASSIGNED:
            self._change_status(tx, actor, row, TaskStatus.READY, reason=None)
            row = self._load(tx, row["id"])
        self._change_status(
            tx,
            actor,
            row,
            TaskStatus.ASSIGNED,
            reason=None,
            owner_node=owner_node,
            owner_provider=owner_provider,
            details=details,
        )

    def route_in_tx(
        self,
        tx: Tx,
        actor: str,
        task_id: str,
        expected_version: int,
        owner_node: str,
        owner_provider: str | None,
        details: Mapping[str, Any],
    ) -> Task:
        """Assign (or reassign) a ``READY`` or ``ASSIGNED`` task inside the caller's transaction.

        For the routing service, which has already authorised ``task.route`` and chosen the owner.
        """
        row = self._load(tx, task_id)
        if row["version"] != expected_version:
            raise VersionConflict("task", task_id, expected_version, row["version"])
        status = TaskStatus(row["status"])
        if status not in (TaskStatus.READY, TaskStatus.ASSIGNED):
            raise GuardFailed("route_status", f"a {status} task cannot be routed; only READY or ASSIGNED")
        self._assign(tx, actor, row, owner_node, owner_provider, reassign=True, details=details)
        return self._task(tx, task_id)

    def start_attempt(
        self,
        actor: str,
        task_id: str,
        session_id: str | None,
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> AttemptResult:
        """Open attempt ``n = max(n) + 1``; ``ASSIGNED`` moves to ``RUNNING``.

        Allowed from ``ASSIGNED``, or from ``RUNNING`` with no open attempt (the state after
        ``changes_requested``, ``verification_failed`` or a failed attempt). Raises
        ``AttemptLimitReached`` once ``attempt_limit`` attempts have failed.
        """
        request = {"task_id": task_id, "session_id": session_id, "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(tx, actor, Operation.ATTEMPT_START, task_id, expected_version)
            status = TaskStatus(row["status"])
            if status not in _ATTEMPT_STATUSES:
                raise GuardFailed("attempt_status", f"cannot start an attempt on a {status} task")
            if tx.fetchone("SELECT 1 FROM task_attempts WHERE task_id = ? AND outcome IS NULL", (task_id,)):
                raise GuardFailed("attempt_open", "the task already has an open attempt")
            failed_row = tx.fetchone(
                "SELECT COUNT(*) AS c FROM task_attempts WHERE task_id = ? AND outcome = 'failed'",
                (task_id,),
            )
            assert failed_row is not None
            if failed_row["c"] >= row["attempt_limit"]:
                raise AttemptLimitReached(task_id, failed_row["c"], row["attempt_limit"])
            next_row = tx.fetchone(
                "SELECT COALESCE(MAX(n), 0) + 1 AS n FROM task_attempts WHERE task_id = ?", (task_id,)
            )
            assert next_row is not None
            attempt_id = self._ids.new()
            tx.execute(
                "INSERT INTO task_attempts (id, task_id, n, session_id, started_at) VALUES (?, ?, ?, ?, ?)",
                (attempt_id, task_id, next_row["n"], session_id, self._now()),
            )
            if status is TaskStatus.ASSIGNED:
                self._change_status(tx, actor, row, TaskStatus.RUNNING, reason=None)
            else:
                self._touch(tx, row)
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.ATTEMPT_STARTED,
                actor,
                {"attempt_id": attempt_id, "n": next_row["n"], "session_id": session_id},
            )
            return self._result(tx, task_id, attempt_id).to_dict()

        return AttemptResult.from_dict(self._run(actor, _OP_ATTEMPT_START, idempotency_key, request, fn))

    def _result(self, tx: Tx, task_id: str, attempt_id: str) -> AttemptResult:
        attempt = tx.fetchone("SELECT * FROM task_attempts WHERE id = ?", (attempt_id,))
        assert attempt is not None
        return AttemptResult(self._task(tx, task_id), Attempt.from_row(attempt))

    @staticmethod
    def _load_attempt(tx: Tx, task_id: str, attempt_id: str) -> sqlite3.Row:
        row = tx.fetchone("SELECT * FROM task_attempts WHERE id = ? AND task_id = ?", (attempt_id, task_id))
        if row is None:
            raise NotFound("attempt", attempt_id)
        return row

    def submit_candidate(
        self,
        actor: str,
        task_id: str,
        attempt_id: str,
        revision: str,
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> AttemptResult:
        """Close the attempt as ``candidate``, move to ``AWAITING_REVIEW``, reset stale gates."""
        request = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "revision": revision,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(
                tx, actor, Operation.ATTEMPT_SUBMIT_CANDIDATE, task_id, expected_version
            )
            _require_text(revision, "revision")
            attempt = self._load_attempt(tx, task_id, attempt_id)
            check_transition(
                TaskStatus(row["status"]),
                TaskStatus.AWAITING_REVIEW,
                TransitionContext(candidate_recorded=True),
            )
            if attempt["outcome"] is not None:
                raise GuardFailed("attempt_closed", f"attempt {attempt_id!r} is already {attempt['outcome']}")
            tx.execute(
                "UPDATE task_attempts SET outcome = 'candidate', candidate_revision = ?, ended_at = ? "
                "WHERE id = ?",
                (revision, self._now(), attempt_id),
            )
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.ATTEMPT_CANDIDATE,
                actor,
                {"attempt_id": attempt_id, "revision": revision},
            )
            self._invalidate_gates(tx, actor, task_id, revision)
            self._change_status(
                tx, actor, row, TaskStatus.AWAITING_REVIEW, reason=None, candidate_recorded=True
            )
            return self._result(tx, task_id, attempt_id).to_dict()

        return AttemptResult.from_dict(self._run(actor, _OP_ATTEMPT_CANDIDATE, idempotency_key, request, fn))

    def _invalidate_gates(self, tx: Tx, actor: str, task_id: str, revision: str) -> None:
        stale = tx.fetchall(
            "SELECT id, bound_revision FROM gates "
            "WHERE task_id = ? AND bound_revision IS NOT NULL AND bound_revision <> ? ORDER BY id",
            (task_id, revision),
        )
        for gate in stale:
            tx.execute(
                "UPDATE gates SET state = 'pending', bound_revision = NULL, version = version + 1 "
                "WHERE id = ?",
                (gate["id"],),
            )
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.GATE_INVALIDATED,
                actor,
                {"gate_id": gate["id"], "previous_revision": gate["bound_revision"], "revision": revision},
            )

    def fail_attempt(
        self,
        actor: str,
        task_id: str,
        attempt_id: str,
        reason: str,
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> AttemptResult:
        """Close an open attempt as ``failed``; the task keeps its status and gains a version."""
        request = {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "reason": reason,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(tx, actor, Operation.ATTEMPT_FAIL, task_id, expected_version)
            _require_text(reason, "reason")
            attempt = self._load_attempt(tx, task_id, attempt_id)
            if attempt["outcome"] is not None:
                raise GuardFailed("attempt_closed", f"attempt {attempt_id!r} is already {attempt['outcome']}")
            tx.execute(
                "UPDATE task_attempts SET outcome = 'failed', failure_reason = ?, ended_at = ? WHERE id = ?",
                (reason, self._now(), attempt_id),
            )
            self._touch(tx, row)
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.ATTEMPT_FAILED,
                actor,
                {"attempt_id": attempt_id, "reason": reason},
            )
            return self._result(tx, task_id, attempt_id).to_dict()

        return AttemptResult.from_dict(self._run(actor, _OP_ATTEMPT_FAIL, idempotency_key, request, fn))

    def set_participants(
        self,
        actor: str,
        task_id: str,
        node_ids: Sequence[str],
        expected_version: int,
        idempotency_key: str | None = None,
    ) -> Task:
        """Replace the participants of a task (nodes that may exchange messages on it).

        The task owner is implicitly a participant and need not be listed. Duplicates are
        dropped, keeping first occurrence order. Emits ``task.participants_set``.
        """
        request = {"task_id": task_id, "node_ids": list(node_ids), "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            row = self._load_authorized(tx, actor, Operation.TASK_SET_PARTICIPANTS, task_id, expected_version)
            unique = list(dict.fromkeys(node_ids))
            for node_id in unique:
                _require_text(node_id, "participant node id")
                if tx.fetchone("SELECT 1 FROM nodes WHERE id = ?", (node_id,)) is None:
                    raise NotFound("node", node_id)
            self._update(tx, row, {"participants": _json(unique, "participants")})
            self._events.emit(
                tx,
                _ENTITY_TASK,
                task_id,
                ev.TASK_PARTICIPANTS_SET,
                actor,
                {"participants": unique, "previous": json.loads(row["participants"])},
            )
            return self._task(tx, task_id).to_dict()

        return Task.from_dict(self._run(actor, _OP_PARTICIPANTS, idempotency_key, request, fn))

    # ------------------------------------------------------------------ reads

    def get_task_for(self, actor: str, task_id: str) -> Task:
        """``task.read``: the task if ``actor`` may see it, else ``Forbidden``.

        Owner, controller and policy see every task; other nodes the tasks they own or
        participate in.
        """
        with self._store.read() as rx:
            row = self._load(rx, task_id)
            self._authorize(rx, actor, Operation.TASK_READ, row)
            return Task.from_row(row)

    def list_tasks_for(self, actor: str, filter: TaskFilter | None = None) -> list[Task]:
        """``list_tasks`` limited to the tasks ``actor`` may read."""
        with self._store.read() as rx:
            acting = load_actor(rx, actor)
        tasks = self.list_tasks(filter)
        if sees_all_tasks(acting):
            return tasks
        return [t for t in tasks if t.owner_node == actor or actor in t.participants]

    def get_task(self, task_id: str) -> Task:
        """Return a task or raise ``NotFound``."""
        with self._store.read() as rx:
            return Task.from_row(self._load(rx, task_id))

    def get_prerequisites(self, task_id: str) -> tuple[str, ...]:
        """Prerequisite task ids of ``task_id``, sorted."""
        with self._store.read() as rx:
            self._load(rx, task_id)
            rows = rx.fetchall(
                "SELECT prerequisite_id FROM task_dependencies WHERE task_id = ? ORDER BY prerequisite_id",
                (task_id,),
            )
        return tuple(r["prerequisite_id"] for r in rows)

    def get_attempts(self, task_id: str) -> list[Attempt]:
        """Attempts of ``task_id`` ordered by ``n``."""
        with self._store.read() as rx:
            self._load(rx, task_id)
            rows = rx.fetchall("SELECT * FROM task_attempts WHERE task_id = ? ORDER BY n", (task_id,))
        return [Attempt.from_row(r) for r in rows]

    def list_tasks(self, filter: TaskFilter | None = None) -> list[Task]:
        """List tasks ordered by priority (lower first), then creation time, then id."""
        f = filter or TaskFilter()
        clauses: list[str] = []
        params: list[Any] = []
        if f.status is not None:
            clauses.append("t.status = ?")
            params.append(str(_parse_status(f.status)))
        if f.owner is not None:
            clauses.append("t.owner_node = ?")
            params.append(f.owner)
        if f.project is not None:
            clauses.append("t.project_id = ?")
            params.append(f.project)
        if f.kind is not None:
            clauses.append("t.kind = ?")
            params.append(f.kind)
        if f.ready_candidates:
            clauses.append(
                "t.status = ? AND EXISTS (SELECT 1 FROM task_dependencies d WHERE d.task_id = t.id) "
                "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks p ON p.id = d.prerequisite_id "
                "WHERE d.task_id = t.id AND p.status <> ?)"
            )
            params.extend([str(TaskStatus.DRAFT), str(TaskStatus.ACCEPTED)])
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._store.read() as rx:
            rows = rx.fetchall(
                f"SELECT t.* FROM tasks t{where} ORDER BY t.priority ASC, t.created_at ASC, t.id ASC",
                params,
            )
        return [Task.from_row(r) for r in rows]
