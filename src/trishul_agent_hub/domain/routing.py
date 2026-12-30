"""Deterministic task routing (PLAN_V2 section 5.4).

``task_route`` picks the agent of a role that should own a task and assigns it in one transaction.
The choice depends only on the catalog (pool order, ``never_to``, ``portable``, ``max_open_tasks``),
provider status and the number of open tasks, so the same state always gives the same answer. Every
candidate's reasons are recorded in the ``task.routed`` event and returned.
"""

import sqlite3
from typing import Any

from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.config.schemas import ProjectConfig, RoleConfig
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.catalog import CatalogProvider
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.providers import is_blocked, read_status
from trishul_agent_hub.domain.task_states import TERMINAL
from trishul_agent_hub.domain.tasks import TaskService
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    NoEligibleAgent,
    NotFound,
    UnknownTaskKind,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Store, Tx

ENTITY_TASK = "task"
_ROUTERS = ("owner", "controller", "orchestrator")
_NOT_RANKED = 1_000_000


def _open_counts(tx: Tx) -> dict[str, int]:
    """Open (non-terminal) task counts by owner node."""
    terminal = sorted(str(s) for s in TERMINAL)
    marks = ", ".join("?" for _ in terminal)
    rows = tx.fetchall(
        "SELECT owner_node, COUNT(*) AS n FROM tasks "
        f"WHERE owner_node IS NOT NULL AND status NOT IN ({marks}) "
        "GROUP BY owner_node",
        terminal,
    )
    return {str(r["owner_node"]): int(r["n"]) for r in rows}


def _candidate_rows(tx: Tx, role: str) -> list[sqlite3.Row]:
    return tx.fetchall(
        "SELECT a.node_id AS node_id, a.profile AS profile, a.mode AS mode, n.identity AS identity, "
        "n.provider AS provider FROM agents a JOIN nodes n ON n.id = a.node_id "
        "WHERE n.role = ? AND a.status = 'active' AND a.mode IN ('headless', 'interactive') "
        "ORDER BY n.identity",
        (role,),
    )


class RoutingService:
    """Pick an agent for a task and assign it."""

    def __init__(
        self, store: Store, clock: Clock, ids: IdFactory, catalog: CatalogProvider, tasks: TaskService
    ) -> None:
        self._store = store
        self._clock = clock
        self._catalog = catalog
        self._tasks = tasks
        self._events = EventLog(clock, ids)

    def route(
        self, actor: str, task_id: str, role: str, expected_version: int, *, idempotency_key: str
    ) -> dict[str, Any]:
        """``task_route``: assign a READY or ASSIGNED task to the best eligible agent of ``role``."""
        require_text(idempotency_key, "idempotency_key")
        require_text(role, "role")
        request = {"task_id": task_id, "role": role, "expected_version": expected_version}

        def fn(tx: Tx) -> dict[str, Any]:
            config = self._catalog.current().config
            task = tx.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
            if task is None:
                raise NotFound("task", task_id)
            if task["version"] != expected_version:
                raise VersionConflict("task", task_id, expected_version, task["version"])
            role_cfg = config.roles.roles.get(role)
            if role_cfg is None:
                raise DomainValidationError(f"role {role!r} is not in the catalog")
            reasons, chosen = self._evaluate(tx, config, role_cfg, role, task)
            if chosen is None:
                raise NoEligibleAgent(
                    f"no eligible {role!r} agent for task {task_id!r}", {"candidates": reasons}
                )
            authorize(acting, Operation.TASK_ROUTE, Context(target_provider=chosen["provider"]))
            routed = self._tasks.route_in_tx(
                tx,
                actor,
                task_id,
                expected_version,
                chosen["node_id"],
                chosen["provider"],
                {"routed_to": chosen["identity"], "role": role},
            )
            self._events.emit(
                tx,
                ENTITY_TASK,
                task_id,
                ev.TASK_ROUTED,
                actor,
                {
                    "role": role,
                    "agent": chosen["identity"],
                    "provider": chosen["provider"],
                    "candidates": reasons,
                },
            )
            return {"task": routed.to_dict(), "agent": chosen["identity"], "candidates": reasons}

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            self._require_router(acting)
            return run_idempotent(tx, self._clock, actor, "task.route", idempotency_key, request, fn)

    @staticmethod
    def _require_router(acting: Actor) -> None:
        if acting.kind not in _ROUTERS:
            raise Forbidden(
                Operation.TASK_ROUTE.value, f"{acting.kind} node {acting.identity!r} may not do this"
            )

    def _evaluate(
        self, tx: Tx, config: ProjectConfig, role_cfg: RoleConfig, role: str, task: sqlite3.Row
    ) -> tuple[list[dict[str, Any]], sqlite3.Row | None]:
        """Every candidate with its drop reasons, and the first eligible one in routing order."""
        kind = config.routing.task_kinds.get(task["kind"])
        if kind is None:
            raise UnknownTaskKind(f"task kind {task['kind']!r} has no routing rules", {"kind": task["kind"]})
        tier = task["risk_tier"]
        never_to = set(kind.never_to.get(tier, []))
        portable = bool(kind.portable.get(tier, False))
        pool = config.pools.pools.get(role_cfg.pool, [])
        now = format_ts(self._clock.now())
        counts = _open_counts(tx)
        reasons: list[dict[str, Any]] = []
        eligible: list[tuple[int, int, str, sqlite3.Row]] = []
        for row in _candidate_rows(tx, role):
            open_tasks = counts.get(str(row["node_id"]), 0)
            dropped: list[str] = []
            if is_blocked(read_status(tx, row["provider"]), now):
                dropped.append("provider_unavailable")
            if row["provider"] in never_to:
                dropped.append("never_to_tier")
            if open_tasks >= role_cfg.max_open_tasks:
                dropped.append("max_open_tasks")
            if task["owner_node"] == row["node_id"]:
                dropped.append("already_owner")
            elif (
                task["owner_node"] is not None and task["owner_provider"] != row["provider"] and not portable
            ):
                dropped.append("not_portable")
            reasons.append(
                {
                    "agent": row["identity"],
                    "provider": row["provider"],
                    "profile": row["profile"],
                    "open_tasks": open_tasks,
                    "eligible": not dropped,
                    "dropped": dropped,
                }
            )
            if not dropped:
                rank = pool.index(row["profile"]) if row["profile"] in pool else _NOT_RANKED
                eligible.append((rank, open_tasks, str(row["identity"]), row))
        if not eligible:
            return reasons, None
        eligible.sort(key=lambda item: item[:3])
        return reasons, eligible[0][3]
