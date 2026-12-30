"""Projects (messenger.md section 4.1): registered by repository root, addressed by a short name.

A project is identified by its root: the parent of the Git common directory, so every worktree of
a repository maps to one project. A directory outside Git is its own root. Registration is
idempotent per root and writes nothing into the project directory.

A project can be corrected (``update`` moves its root) and retired (``remove``). Retiring keeps the row and
everything that points at it; it only frees the name and the root so a later registration may take them:
the name becomes ``<name>~<id>`` (a form no registration can ask for), the old one is kept in
``former_name``, and the root becomes NULL.
"""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import has_stored_result, run_idempotent
from trishul_agent_hub.domain.task_states import TERMINAL
from trishul_agent_hub.errors import (
    DomainValidationError,
    NotFound,
    ProjectInUse,
    ProjectNameTaken,
    ProjectNotRegistered,
    ProjectRootTaken,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.platform import git_common_dir, normalise_path
from trishul_agent_hub.store.db import Rx, Store, Tx

ENTITY_PROJECT = "project"
PROJECT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_OP_REGISTER = "project.register"
_OP_UPDATE = "project.update"
_OP_REMOVE = "project.remove"
_NAME_LIMIT = 40


@dataclass(frozen=True)
class Root:
    """A project root: ``key`` is the comparable form (``projects.root``), ``path`` the display form."""

    key: str
    path: str


def project_root(directory: str | Path) -> Root:
    """The root of the project that contains ``directory`` (the Git common directory's parent, else itself).

    A Git directory that is not called ``.git`` (a bare repository, a submodule) does not name a
    root by its parent, so the directory itself is used there.
    """
    resolved = Path(directory).expanduser().resolve()
    if not resolved.is_dir():
        raise DomainValidationError(f"project_dir {str(directory)!r} is not an existing directory")
    common = git_common_dir(resolved)
    base = common.parent if common is not None and common.name == ".git" else resolved
    return Root(key=normalise_path(base), path=str(base))


def default_project_name(root: Root) -> str:
    """The folder name of the root in lower case, with every other character turned into a dash."""
    folder = Path(root.path).name.lower()
    name = re.sub(r"[^a-z0-9]+", "-", folder).strip("-")[:_NAME_LIMIT].rstrip("-")
    if not PROJECT_NAME_RE.match(name):
        raise DomainValidationError(
            f"cannot derive a project name from {root.path!r}; "
            f"pass a name of the form {PROJECT_NAME_RE.pattern}"
        )
    return name


def check_project_name(name: str) -> str:
    """Return ``name`` when it follows the project name rule, else raise a validation error."""
    if not isinstance(name, str) or not PROJECT_NAME_RE.match(name):
        raise DomainValidationError(f"project name must match {PROJECT_NAME_RE.pattern}")
    return name


def project_by_name(db: Tx | Rx, name: str) -> sqlite3.Row:
    """The ``projects`` row with this name, or ``NotFound``."""
    row = db.fetchone("SELECT * FROM projects WHERE name = ?", (name,))
    if row is None:
        raise NotFound("project", name)
    return row


def project_context(db: Tx | Rx, acting: Actor, project_id: str) -> Context:
    """The facts about ``acting`` and the project that the role and participant rules read."""
    row = db.fetchone(
        "SELECT n.project_id AS project_id, r.manage AS manage FROM nodes n "
        "LEFT JOIN roles r ON r.project_id = n.project_id AND r.name = n.role WHERE n.id = ?",
        (acting.node_id,),
    )
    same_project = row is not None and row["project_id"] == project_id
    has_role = db.fetchone("SELECT 1 FROM roles WHERE project_id = ? LIMIT 1", (project_id,)) is not None
    return Context(
        same_project=same_project,
        actor_manages=same_project and row is not None and bool(row["manage"]),
        project_is_empty=not has_role,
    )


def project_view(row: sqlite3.Row) -> dict[str, Any]:
    """The JSON form of a ``projects`` row."""
    return {
        "id": row["id"],
        "name": row["name"],
        "root": row["root"],
        "repo_path": row["repo_path"],
        "created_at": row["created_at"],
        "version": row["version"],
        "state": "active" if row["retired_at"] is None else "retired",
        "retired_at": row["retired_at"],
        "former_name": row["former_name"],
    }


def _check_version(expected_version: object) -> None:
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
        raise DomainValidationError("expected_version must be a positive integer (read it with project_list)")


def _require_version(row: sqlite3.Row, expected_version: int) -> None:
    if row["version"] != expected_version:
        raise VersionConflict(ENTITY_PROJECT, row["name"], expected_version, row["version"])


def _row_by_id(tx: Tx, project_id: str) -> sqlite3.Row:
    row = tx.fetchone("SELECT * FROM projects WHERE id = ?", (project_id,))
    assert row is not None
    return row


def _blockers(tx: Tx, row: sqlite3.Row) -> dict[str, Any]:
    """What keeps a project from being retired: participants that are not retired (with their bound
    chats and pending mail), open tasks, the catalog the hub serves. Empty when nothing does."""
    found: dict[str, Any] = {}
    participants = tx.fetchall(
        "SELECT n.name, n.kind, "
        "(SELECT COUNT(*) FROM session_bindings b WHERE b.node_id = n.id AND b.ended_at IS NULL) AS bound, "
        "(SELECT COUNT(*) FROM deliveries d WHERE d.recipient_node = n.id "
        "AND d.state IN ('PENDING', 'CLAIMED')) "
        "AS pending "
        "FROM nodes n WHERE n.project_id = ? AND n.status <> 'retired' ORDER BY n.name",
        (row["id"],),
    )
    if participants:
        found["participants"] = [
            {
                "address": f"{row['name']}/{p['name']}",
                "kind": p["kind"],
                "bound_sessions": p["bound"],
                "pending_deliveries": p["pending"],
            }
            for p in participants
        ]
    terminal = sorted(str(t) for t in TERMINAL)
    marks = ", ".join("?" for _ in terminal)
    open_tasks = tx.fetchone(
        f"SELECT COUNT(*) AS n FROM tasks WHERE project_id = ? AND status NOT IN ({marks})",
        (row["id"], *terminal),
    )
    if open_tasks is not None and open_tasks["n"]:
        found["open_tasks"] = open_tasks["n"]
    if row["config_hash"] is not None:
        found["catalog"] = "the hub serves this project's catalog"
    return found


def _in_use_message(project: str, blockers: dict[str, Any]) -> str:
    parts: list[str] = []
    if "participants" in blockers:
        listed = ", ".join(
            f"{p['address']} (sessions {p['bound_sessions']}, pending mail {p['pending_deliveries']})"
            for p in blockers["participants"]
        )
        parts.append(f"participants not retired: {listed}")
    if "open_tasks" in blockers:
        parts.append(f"{blockers['open_tasks']} open task(s)")
    if "catalog" in blockers:
        parts.append(blockers["catalog"])
    return (
        f"project {project!r} in use ({'; '.join(parts)}): retire its participants and finish its tasks first"
    )


class ProjectService:
    """Register, list and resolve projects."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._events = EventLog(clock, ids)

    def register(
        self, actor: str, project_dir: str | Path, name: str | None = None, *, idempotency_key: str
    ) -> dict[str, Any]:
        """Register the project that contains ``project_dir``; the same root returns the existing project.

        The result adds ``created``: false when the root was already registered (the name is then
        ignored). A second root asking for a name another root holds is ``ProjectNameTaken``.
        """
        if not idempotency_key or not idempotency_key.strip():
            raise DomainValidationError("idempotency_key must be a non-empty string")
        if name is not None:
            check_project_name(name)
        root = project_root(project_dir)  # runs Git: before and outside any transaction
        request = {"root": root.key, "name": name}

        def fn(tx: Tx) -> dict[str, Any]:
            existing = tx.fetchone("SELECT * FROM projects WHERE root = ?", (root.key,))
            if existing is not None:
                return {**project_view(existing), "created": False}
            chosen = name if name is not None else default_project_name(root)
            holder = tx.fetchone("SELECT root FROM projects WHERE name = ?", (chosen,))
            if holder is not None:
                raise ProjectNameTaken(
                    f"project name {chosen!r} is taken by another root",
                    {"name": chosen, "root": holder["root"]},
                )
            project_id = self._ids.new()
            tx.execute(
                "INSERT INTO projects (id, name, repo_path, root, active, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (project_id, chosen, root.path, root.key, format_ts(self._clock.now())),
            )
            self._events.emit(
                tx,
                ENTITY_PROJECT,
                project_id,
                ev.PROJECT_REGISTERED,
                actor,
                {"name": chosen, "root": root.key},
            )
            created = tx.fetchone("SELECT * FROM projects WHERE id = ?", (project_id,))
            assert created is not None
            return {**project_view(created), "created": True}

        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.PROJECT_REGISTER, Context())
            return run_idempotent(tx, self._clock, actor, _OP_REGISTER, idempotency_key, request, fn)

    def list_projects(self, actor: str, *, include_retired: bool = False) -> list[dict[str, Any]]:
        """Every registered project, by name; retired ones only when asked for."""
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.PROJECT_LIST, Context())
            where = "" if include_retired else "WHERE retired_at IS NULL "
            rows = rx.fetchall(f"SELECT * FROM projects {where}ORDER BY name")
        return [project_view(r) for r in rows]

    def update(
        self,
        actor: str,
        project: str,
        project_dir: str | Path,
        expected_version: int,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """Move a project to another root (the owner, or a ``manage`` participant of that project).

        The new root follows the registration rules (``project_root``) and must not belong to another
        project (``ProjectRootTaken``). A root the project already has changes nothing and emits no event.
        A stale ``expected_version`` is ``VersionConflict``. The result adds ``changed``.
        """
        require_text(idempotency_key, "idempotency_key")
        check_project_name(project)
        _check_version(expected_version)
        request = {"project": project, "project_dir": str(project_dir), "expected_version": expected_version}
        with self._store.read() as rx:
            stored = has_stored_result(rx, actor, _OP_UPDATE, idempotency_key, request)
        # A retry whose first run succeeded needs no file system: the directory may be gone by now.
        # A new operation resolves it here, with Git running outside any transaction.
        root = None if stored else project_root(project_dir)

        def fn(tx: Tx) -> dict[str, Any]:
            if root is None:  # the stored result vanished between the check and the write
                raise DomainValidationError("the earlier result is gone; retry with a new idempotency_key")
            row = project_by_name(tx, project)
            _require_version(row, expected_version)
            if row["root"] == root.key:
                return {**project_view(row), "changed": False}
            holder = tx.fetchone(
                "SELECT name FROM projects WHERE root = ? AND id <> ?", (root.key, row["id"])
            )
            if holder is not None:
                raise ProjectRootTaken(
                    f"root {root.path!r} belongs to project {holder['name']!r}",
                    {"root": root.key, "project": holder["name"]},
                )
            changed = tx.execute(
                "UPDATE projects SET root = ?, repo_path = ?, version = version + 1 "
                "WHERE id = ? AND version = ?",
                (root.key, root.path, row["id"], expected_version),
            )
            if changed != 1:
                raise VersionConflict(ENTITY_PROJECT, project, expected_version, -1)
            self._events.emit(
                tx,
                ENTITY_PROJECT,
                row["id"],
                ev.PROJECT_UPDATED,
                actor,
                {"name": project, "from_root": row["root"], "root": root.key},
            )
            return {**project_view(_row_by_id(tx, row["id"])), "changed": True}

        return self._run_managed(
            actor, Operation.PROJECT_UPDATE, project, _OP_UPDATE, idempotency_key, request, fn
        )

    def remove(
        self, actor: str, project: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """Retire a project (the owner, or a ``manage`` participant of that project).

        Refused with ``ProjectInUse`` (listing what is in the way) while the project has a participant that
        is not retired, an open task, or is the catalog the hub serves. Nothing is deleted: the row, its
        roles, retired participants, tasks and messages stay, and the name and root are freed.
        """
        require_text(idempotency_key, "idempotency_key")
        check_project_name(project)
        _check_version(expected_version)
        request = {"project": project, "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            row = project_by_name(tx, project)
            _require_version(row, expected_version)
            blockers = _blockers(tx, row)
            if blockers:
                raise ProjectInUse(_in_use_message(project, blockers), blockers)
            now = format_ts(self._clock.now())
            changed = tx.execute(
                "UPDATE projects SET name = ?, former_name = ?, root = NULL, active = 0, retired_at = ?, "
                "version = version + 1 WHERE id = ? AND version = ?",
                (f"{project}~{row['id']}", project, now, row["id"], expected_version),
            )
            if changed != 1:
                raise VersionConflict(ENTITY_PROJECT, project, expected_version, -1)
            self._events.emit(
                tx,
                ENTITY_PROJECT,
                row["id"],
                ev.PROJECT_REMOVED,
                actor,
                {"name": project, "root": row["root"]},
            )
            return project_view(_row_by_id(tx, row["id"]))

        return self._run_managed(
            actor, Operation.PROJECT_REMOVE, project, _OP_REMOVE, idempotency_key, request, fn
        )

    def _run_managed(
        self,
        actor: str,
        operation: Operation,
        project: str,
        op_name: str,
        key: str,
        request: dict[str, Any],
        fn: Callable[[Tx], dict[str, Any]],
    ) -> dict[str, Any]:
        """Authorize ``operation`` against the project's context, then run ``fn`` once per key.

        A project that no longer answers to this name has no context to check: a retried call whose first
        run succeeded (so the name is gone) still gets its stored result; anything else is NotFound.
        """
        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            row = tx.fetchone("SELECT id FROM projects WHERE name = ?", (project,))
            if row is not None:
                authorize(acting, operation, project_context(tx, acting, row["id"]))
            return run_idempotent(tx, self._clock, actor, op_name, key, request, fn)

    def resolve(self, name: str | None = None, project_dir: str | Path | None = None) -> dict[str, Any]:
        """The project with this name, or the one that contains this directory (exactly one is given)."""
        if (name is None) == (project_dir is None):
            raise DomainValidationError("give exactly one of project and project_dir")
        if name is not None:
            with self._store.read() as rx:
                return project_view(project_by_name(rx, name))
        assert project_dir is not None
        root = project_root(project_dir)
        with self._store.read() as rx:
            row = rx.fetchone("SELECT * FROM projects WHERE root = ?", (root.key,))
        if row is None:
            raise ProjectNotRegistered(
                f"{root.path!r} is not a registered project; call project_register first", {"root": root.path}
            )
        return project_view(row)
