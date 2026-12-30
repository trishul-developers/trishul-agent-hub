"""Runner-facing runs (PLAN_V2 sections 5.2 and 5.5).

A runtime node (the runner) says hello, polls for work, starts one run per agent turn, reports
that the process started and finally how it ended. The hub never starts a process; it only
records the run, enforces the caps and keeps the claims of a failed run from turning into dead
letters. Caps are counted from run rows on UTC boundaries, never stored.

A run token is ``hubrun_`` plus ``HMAC-SHA256(seed, "run-token:" + run_id)``. The runner sends a
fresh 32-byte seed with the start request; the hub stores only the token's hash, so an
idempotent replay with the same key and seed rebuilds the same token and a lost response costs
no second run.
"""

import hashlib
import hmac
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.auth.tokens import hash_token
from trishul_agent_hub.clock import Clock, format_ts, parse_ts
from trishul_agent_hub.config.schemas import RoleConfig
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.agents import (
    ENTITY_SESSION,
    agent_target,
    load_agent,
    load_agent_by_node,
    run_summary,
)
from trishul_agent_hub.domain.catalog import CatalogProvider
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.paths import check_flavor, normalise
from trishul_agent_hub.domain.providers import is_blocked, read_status, status_list, write_status
from trishul_agent_hub.domain.task_states import TERMINAL
from trishul_agent_hub.errors import (
    DomainValidationError,
    GuardFailed,
    NotFound,
    RunRefused,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.escalations import create_escalation
from trishul_agent_hub.messaging.records import Writer, event_ref, require_text
from trishul_agent_hub.store.db import Store, Tx

ENTITY_RUN = "run"
ENTITY_RUNNER = "runner"
RUN_TOKEN_PREFIX = "hubrun_"
RUN_STATES = (
    "starting",
    "running",
    "succeeded",
    "failed",
    "limited",
    "timed_out",
    "spawn_failed",
    "lost",
    "abandoned",
)
FINISH_STATES = ("succeeded", "failed", "limited", "timed_out", "spawn_failed", "abandoned")
_ACTIVE = ("starting", "running")
_RELEASING = ("limited", "timed_out", "abandoned", "lost", "spawn_failed")
_EXPIRY_LEEWAY = timedelta(minutes=5)
_EXCERPT_MAX_BYTES = 2048
_LIMIT_QUESTION = (
    "Provider {provider} reported a usage limit (run {run_id}, agent {agent}). New runs and routing "
    "to it are blocked until {until}. Set the provider available again to resume sooner."
)
_ACTIVATION = (
    "You are `{identity}` (role `{role}`) on project `{project}`. Call the hub tool `whoami` first "
    "and follow the protocol it returns. Work only in your current directory. End the turn when "
    "your inbox is empty."
)
_PARTICIPANT_ACTIVATION = (
    "You are `{identity}` (role `{role}`) on project `{project}`.\n\n{instructions}"
    "Call the hub tool `whoami` first. Then call `inbox_receive`, do the work each message asks for, "
    "answer with `message_send` (pass `reply_to` the message id, so the answer goes back on the same "
    "thread; no task is needed) and only then acknowledge the delivery with `message_ack`. Work only in "
    "your current directory. End the turn when your inbox is empty."
)


def check_seed(seed: object) -> bytes:
    """The 32 seed bytes of a 64-character hexadecimal ``token_seed``, or a validation error."""
    message = "token_seed must be 32 bytes encoded as 64 hexadecimal characters"
    if not isinstance(seed, str) or len(seed) != 64:
        raise DomainValidationError(message)
    try:
        return bytes.fromhex(seed)
    except ValueError as exc:
        raise DomainValidationError(message) from exc


def derive_run_token(seed: bytes, run_id: str) -> str:
    """The run token for ``run_id``: ``hubrun_`` plus the HMAC-SHA256 of the run id under ``seed``."""
    mac = hmac.new(seed, f"run-token:{run_id}".encode(), hashlib.sha256).hexdigest()
    return RUN_TOKEN_PREFIX + mac


def _day_start(now: datetime) -> str:
    return format_ts(now.replace(hour=0, minute=0, second=0, microsecond=0))


def _hour_start(now: datetime) -> str:
    return format_ts(now.replace(minute=0, second=0, microsecond=0))


@dataclass(frozen=True)
class _RunSettings:
    """What a run of an agent needs besides its profile: approval, turn limit and session mode."""

    approval: str
    max_turn_minutes: int
    session: str  # ``fresh`` or ``per_task`` (catalog roles), ``fresh`` or ``resume`` (participants)
    participant: bool  # the settings come from the agent row, not from a catalog role


def _run_settings(agent: sqlite3.Row, role: RoleConfig | None) -> _RunSettings | None:
    """The agent row's own settings (a messenger participant), else the catalog role's, else None."""
    if (
        agent["approval"] is not None
        and agent["max_turn_minutes"] is not None
        and agent["session_policy"] is not None
    ):
        return _RunSettings(agent["approval"], agent["max_turn_minutes"], agent["session_policy"], True)
    if role is not None:
        return _RunSettings(role.approval, role.max_turn_minutes, role.session, False)
    return None


def _load_run(tx: Tx, run_id: str) -> sqlite3.Row:
    row = tx.fetchone("SELECT * FROM runs WHERE id = ?", (run_id,))
    if row is None:
        raise NotFound("run", run_id)
    return row


class RunService:
    """Runner hello, work, run start, started and finish."""

    def __init__(
        self,
        store: Store,
        clock: Clock,
        ids: IdFactory,
        catalog: CatalogProvider,
        limit_pause_minutes: int = 60,
    ) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._catalog = catalog
        self._limit_pause = timedelta(minutes=limit_pause_minutes)
        self._events = EventLog(clock, ids)
        self._writer = Writer(clock, ids)

    # ------------------------------------------------------------------ hello and work

    def hello(self, actor: str, path_flavor: str, workdir_roots: list[str]) -> dict[str, Any]:
        """``POST /v1/runner/hello``: upsert the runner's flavour and (normalised) workdir roots.

        A natural upsert with no idempotency key: repeating it only refreshes ``last_seen_at``.
        """
        flavor = check_flavor(path_flavor)
        if not isinstance(workdir_roots, list) or not workdir_roots:
            raise DomainValidationError("workdir_roots must be a non-empty list of absolute paths")
        roots = sorted({normalise(flavor, root) for root in workdir_roots})
        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.RUNNER_HELLO, Context())
            now = format_ts(self._clock.now())
            existing = tx.fetchone("SELECT version FROM runners WHERE node_id = ?", (actor,))
            if existing is None:
                tx.execute(
                    "INSERT INTO runners (node_id, path_flavor, workdir_roots, last_seen_at, version) "
                    "VALUES (?, ?, ?, ?, 1)",
                    (actor, flavor, json.dumps(roots), now),
                )
                version = 1
            else:
                version = int(existing["version"]) + 1
                tx.execute(
                    "UPDATE runners SET path_flavor = ?, workdir_roots = ?, last_seen_at = ?, version = ? "
                    "WHERE node_id = ?",
                    (flavor, json.dumps(roots), now, version, actor),
                )
            self._events.emit(
                tx,
                ENTITY_RUNNER,
                actor,
                ev.RUNNER_HELLO,
                actor,
                {"path_flavor": flavor, "workdir_roots": roots, "version": version},
            )
        return {"path_flavor": flavor, "workdir_roots": roots, "last_seen_at": now, "version": version}

    def work(self, actor: str) -> dict[str, Any]:
        """``GET /v1/runner/work``: the caller's headless agents that have mail, plus provider status.

        First marks the caller's overdue runs ``lost`` (lazy expiry, releasing their claims). Claims
        nothing. A delivery counts when it is ``PENDING`` or ``CLAIMED`` and visible now, with or
        without a task (messenger.md section 9, M3).
        """
        names = sorted(self._catalog.current().config.providers.providers)
        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.RUNNER_WORK, Context())
            now = format_ts(self._clock.now())
            self._expire(tx, actor, now, runner_node=actor)
            agents = tx.fetchall(
                "SELECT a.node_id AS node_id, a.profile AS profile, a.workdir AS workdir, "
                "n.identity AS identity, n.role AS role, n.provider AS provider "
                "FROM agents a JOIN nodes n ON n.id = a.node_id "
                "WHERE a.runner_node = ? AND a.mode = 'headless' AND a.status = 'active' ORDER BY n.identity",
                (actor,),
            )
            listed: list[dict[str, Any]] = []
            for agent in agents:
                pending = tx.fetchone(
                    "SELECT COUNT(*) AS n FROM deliveries d "
                    "WHERE d.recipient_node = ? AND d.state IN ('PENDING', 'CLAIMED') "
                    "AND d.visible_after <= ?",
                    (agent["node_id"], now),
                )
                assert pending is not None
                if pending["n"] > 0:
                    listed.append(
                        {
                            "agent": agent["identity"],
                            "role": agent["role"],
                            "provider": agent["provider"],
                            "profile": agent["profile"],
                            "workdir": agent["workdir"],
                            "pending_deliveries": pending["n"],
                        }
                    )
            providers = status_list(tx, names, now)
        return {"agents": listed, "providers": providers, "now": now}

    # ------------------------------------------------------------------ start

    def start(self, actor: str, agent: str, token_seed: str, *, idempotency_key: str) -> dict[str, Any]:
        """``POST /v1/runs``: refuse (with a stable code) or create a ``starting`` run and its token."""
        require_text(idempotency_key, "idempotency_key")
        require_text(agent, "agent")
        seed = check_seed(token_seed)
        request = {"agent": agent, "token_seed_sha256": hashlib.sha256(seed).hexdigest()}
        with self._store.write() as tx:
            row = load_agent(tx, agent)
            context = Context(target_runner_node=row["runner_node"])
            authorize(load_actor(tx, actor), Operation.RUN_START, context)
            # A refusal rolls its transaction back, so an overdue run of this agent is marked lost first.
            self._expire(tx, actor, format_ts(self._clock.now()), agent_node=row["node_id"])
        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.RUN_START, context)
            result = run_idempotent(
                tx,
                self._clock,
                actor,
                "run.start",
                idempotency_key,
                request,
                lambda t: self._start_once(t, actor, agent, seed),
            )
        return {**result, "token": derive_run_token(seed, result["run_id"])}

    def _start_once(self, tx: Tx, actor: str, identity: str, seed: bytes) -> dict[str, Any]:
        config = self._catalog.current().config
        agent = load_agent(tx, identity)
        now_dt = self._clock.now()
        now = format_ts(now_dt)
        if agent["status"] != "active" or agent["mode"] != "headless":
            raise RunRefused(
                "agent_inactive", f"agent {identity!r} is {agent['status']} in mode {agent['mode']}"
            )
        settings = _run_settings(agent, config.roles.roles.get(agent["role"] or ""))
        target = agent_target(config, agent)
        provider_cfg = config.providers.providers.get(agent["provider"] or "")
        if settings is None or target is None or provider_cfg is None:
            raise RunRefused(
                "agent_inactive",
                f"agent {identity!r} has settings, a profile or a provider missing from the catalog",
            )
        active = tx.fetchone(
            "SELECT 1 FROM runs WHERE agent_node = ? AND state IN ('starting', 'running')",
            (agent["node_id"],),
        )
        if active is not None:
            raise RunRefused("agent_busy", f"agent {identity!r} already has a run in progress")
        status = read_status(tx, agent["provider"])
        if status is not None and is_blocked(status, now):
            raise RunRefused(
                "provider_paused",
                f"provider {agent['provider']!r} is {status['state']}",
                {"provider": agent["provider"], "state": status["state"], "until": status["until"]},
            )
        self._check_caps(
            tx,
            agent,
            provider_cfg.concurrency,
            provider_cfg.daily_runs,
            provider_cfg.max_runs_per_agent_hour,
            now_dt,
        )
        session = self._select_session(tx, actor, agent, settings.session, now)
        run_id = self._ids.new()
        token = derive_run_token(seed, run_id)
        expires = format_ts(now_dt + timedelta(minutes=settings.max_turn_minutes) + _EXPIRY_LEEWAY)
        tx.execute(
            "INSERT INTO runs (id, agent_node, session_id, runner_node, provider, profile, state, "
            "token_sha256, expires_at, started_at, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, ?, ?, '{}')",
            (
                run_id,
                agent["node_id"],
                session["id"],
                agent["runner_node"],
                agent["provider"],
                agent["profile"],
                hash_token(token),
                expires,
                now,
            ),
        )
        tx.execute(
            "UPDATE sessions SET state = 'running', run_count = run_count + 1, last_run_at = ?, "
            "version = version + 1 WHERE id = ? AND version = ?",
            (now, session["id"], session["version"]),
        )
        self._events.emit(
            tx,
            ENTITY_SESSION,
            session["id"],
            ev.SESSION_UPDATED,
            actor,
            {"session_id": session["id"], "state": "running", "run_id": run_id},
        )
        self._events.emit(
            tx,
            ENTITY_RUN,
            run_id,
            ev.RUN_CREATED,
            actor,
            {
                "run_id": run_id,
                "agent": identity,
                "session_id": session["id"],
                "provider": agent["provider"],
                "profile": agent["profile"],
                "expires_at": expires,
            },
        )
        return {
            "run_id": run_id,
            "state": "starting",
            "agent": identity,
            "session_id": session["id"],
            "session_ref": session["provider_session_ref"],
            "provider": agent["provider"],
            "profile": agent["profile"],
            "model_id": provider_cfg.models[target.model].id,
            "effort": str(target.effort),
            "approval": settings.approval,
            "activation": self._activation(tx, agent, settings, config.project.name),
            "expires_at": expires,
        }

    @staticmethod
    def _activation(tx: Tx, agent: sqlite3.Row, settings: _RunSettings, catalog_project: str) -> str:
        """The first prompt of a run: a catalog-role agent keeps the old text, a participant gets its own."""
        if not settings.participant:
            return _ACTIVATION.format(identity=agent["identity"], role=agent["role"], project=catalog_project)
        row = tx.fetchone(
            "SELECT p.name AS project, r.instructions AS instructions FROM nodes n "
            "LEFT JOIN projects p ON p.id = n.project_id "
            "LEFT JOIN roles r ON r.project_id = n.project_id AND r.name = n.role WHERE n.id = ?",
            (agent["node_id"],),
        )
        project = row["project"] if row is not None and row["project"] is not None else catalog_project
        instructions = row["instructions"] if row is not None and row["instructions"] is not None else ""
        return _PARTICIPANT_ACTIVATION.format(
            identity=agent["identity"],
            role=agent["role"],
            project=project,
            instructions=f"Your role instructions:\n\n{instructions}\n\n" if instructions else "",
        )

    @staticmethod
    def _check_caps(
        tx: Tx,
        agent: sqlite3.Row,
        concurrency: int,
        daily_runs: int,
        per_hour: int,
        now_dt: datetime,
    ) -> None:
        """Refuse when the provider's concurrency, its daily runs or the agent's hourly runs are used up."""
        now = format_ts(now_dt)
        live = tx.fetchone(
            "SELECT COUNT(*) AS n FROM runs WHERE provider = ? AND state IN ('starting', 'running') "
            "AND expires_at > ?",
            (agent["provider"], now),
        )
        today = tx.fetchone(
            "SELECT COUNT(*) AS n FROM runs WHERE provider = ? AND started_at >= ? "
            "AND state <> 'spawn_failed'",
            (agent["provider"], _day_start(now_dt)),
        )
        hour = tx.fetchone(
            "SELECT COUNT(*) AS n FROM runs WHERE agent_node = ? AND started_at >= ? "
            "AND state <> 'spawn_failed'",
            (agent["node_id"], _hour_start(now_dt)),
        )
        assert live is not None and today is not None and hour is not None
        if live["n"] >= concurrency:
            raise RunRefused(
                "concurrency_full",
                f"provider {agent['provider']!r} already has {live['n']} runs in progress",
                {"provider": agent["provider"], "concurrency": concurrency},
            )
        if today["n"] >= daily_runs:
            raise RunRefused(
                "daily_cap",
                f"provider {agent['provider']!r} used its {daily_runs} runs for today (UTC)",
                {"provider": agent["provider"], "daily_runs": daily_runs},
            )
        if hour["n"] >= per_hour:
            raise RunRefused(
                "agent_rate",
                f"agent {agent['identity']!r} used its {per_hour} runs for this hour (UTC)",
                {"agent": agent["identity"], "max_runs_per_agent_hour": per_hour},
            )

    def _select_session(self, tx: Tx, actor: str, agent: sqlite3.Row, mode: str, now: str) -> sqlite3.Row:
        """The run session: the task session (per_task), the latest task-free one (resume) or a new one."""
        task_id: str | None = None
        session: sqlite3.Row | None = None
        if mode == "resume":
            session = tx.fetchone(
                "SELECT * FROM sessions WHERE agent_node = ? AND state = 'idle' AND task_id IS NULL "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (agent["node_id"],),
            )
        elif mode == "per_task":
            terminal = sorted(str(s) for s in TERMINAL)
            marks = ", ".join("?" for _ in terminal)
            task = tx.fetchone(
                f"SELECT id FROM tasks WHERE owner_node = ? AND status NOT IN ({marks}) "
                "ORDER BY priority, created_at, id LIMIT 1",
                (agent["node_id"], *terminal),
            )
            task_id = None if task is None else str(task["id"])
            session = tx.fetchone(
                "SELECT * FROM sessions WHERE agent_node = ? AND state = 'idle' AND task_id IS ? "
                "ORDER BY created_at, id LIMIT 1",
                (agent["node_id"], task_id),
            )
        if session is not None:
            return session
        session_id = self._ids.new()
        tx.execute(
            "INSERT INTO sessions (id, agent_node, task_id, provider_session_ref, state, run_count, "
            "last_run_at, version, created_at) VALUES (?, ?, ?, NULL, 'idle', 0, NULL, 1, ?)",
            (session_id, agent["node_id"], task_id, now),
        )
        self._events.emit(
            tx,
            ENTITY_SESSION,
            session_id,
            ev.SESSION_CREATED,
            actor,
            {"session_id": session_id, "agent_node": agent["node_id"], "task_id": task_id},
        )
        created = tx.fetchone("SELECT * FROM sessions WHERE id = ?", (session_id,))
        assert created is not None
        return created

    # ------------------------------------------------------------------ started and finish

    def started(self, actor: str, run_id: str, pid: int, *, idempotency_key: str) -> dict[str, Any]:
        """``POST /v1/runs/{id}/started``: ``starting`` becomes ``running`` and the pid is recorded."""
        require_text(idempotency_key, "idempotency_key")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid < 0:
            raise DomainValidationError("pid must be a non-negative integer")
        request = {"run_id": run_id, "pid": pid}

        def fn(tx: Tx) -> dict[str, Any]:
            run = _load_run(tx, run_id)
            if run["state"] != "starting":
                raise GuardFailed("run_state", f"run {run_id!r} is {run['state']}, not starting")
            updated = tx.execute(
                "UPDATE runs SET state = 'running', pid = ? WHERE id = ? AND state = 'starting'",
                (pid, run_id),
            )
            if updated != 1:
                raise VersionConflict("run", run_id, -1, -1)
            self._events.emit(tx, ENTITY_RUN, run_id, ev.RUN_RUNNING, actor, {"run_id": run_id, "pid": pid})
            return run_summary(_load_run(tx, run_id))

        with self._store.write() as tx:
            run = _load_run(tx, run_id)
            authorize(
                load_actor(tx, actor), Operation.RUN_FINISH, Context(target_runner_node=run["runner_node"])
            )
            return run_idempotent(tx, self._clock, actor, "run.started", idempotency_key, request, fn)

    def finish(
        self,
        actor: str,
        run_id: str,
        state: str,
        exit_code: int | None,
        provider_session_ref: str | None,
        limit: dict[str, Any] | None,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``POST /v1/runs/{id}/finish``: end the run, release its claims and handle a usage limit."""
        require_text(idempotency_key, "idempotency_key")
        if state not in FINISH_STATES:
            raise DomainValidationError(f"state must be one of {', '.join(FINISH_STATES)}")
        if exit_code is not None and (not isinstance(exit_code, int) or isinstance(exit_code, bool)):
            raise DomainValidationError("exit_code must be an integer")
        if provider_session_ref is not None:
            require_text(provider_session_ref, "provider_session_ref")
        excerpt, reset_at = self._check_limit(state, limit)
        request = {
            "run_id": run_id,
            "state": state,
            "exit_code": exit_code,
            "provider_session_ref": provider_session_ref,
            "limit": limit,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            run = _load_run(tx, run_id)
            if run["state"] not in _ACTIVE:
                raise GuardFailed("run_state", f"run {run_id!r} is already {run['state']}")
            now_dt = self._clock.now()
            now = format_ts(now_dt)
            detail: dict[str, Any] = {}
            release_at = now
            if state == "limited":
                detail["limit"] = {"excerpt": excerpt, "reset_at": reset_at}
                release_at = self._handle_limit(tx, actor, run, reset_at, now_dt)
            self._close(
                tx,
                actor,
                run,
                state,
                now,
                exit_code=exit_code,
                session_ref=provider_session_ref,
                detail=detail,
                release_at=release_at,
            )
            return run_summary(_load_run(tx, run_id))

        with self._store.write() as tx:
            run = _load_run(tx, run_id)
            authorize(
                load_actor(tx, actor), Operation.RUN_FINISH, Context(target_runner_node=run["runner_node"])
            )
            return run_idempotent(tx, self._clock, actor, "run.finish", idempotency_key, request, fn)

    @staticmethod
    def _check_limit(state: str, limit: dict[str, Any] | None) -> tuple[str | None, str | None]:
        """The ``(excerpt, reset_at)`` of a limit report, validated; only a ``limited`` finish has one."""
        if limit is None:
            return None, None
        if state != "limited":
            raise DomainValidationError("limit is only allowed when state is limited")
        excerpt = limit.get("excerpt", "")
        reset_at = limit.get("reset_at")
        if not isinstance(excerpt, str):
            raise DomainValidationError("limit.excerpt must be text")
        if reset_at is not None:
            if not isinstance(reset_at, str):
                raise DomainValidationError("limit.reset_at must be a timestamp")
            try:
                parse_ts(reset_at)
            except ValueError as exc:
                raise DomainValidationError(f"limit.reset_at: {exc}") from exc
        clipped = excerpt.encode("utf-8")[:_EXCERPT_MAX_BYTES].decode("utf-8", errors="ignore")
        return clipped, reset_at

    def _handle_limit(
        self, tx: Tx, actor: str, run: sqlite3.Row, reset_at: str | None, now_dt: datetime
    ) -> str:
        """Block the provider and raise one owner escalation; return when the released claims reappear."""
        now = format_ts(now_dt)
        provider = str(run["provider"])
        current = read_status(tx, provider)
        if current is not None and is_blocked(current, now):
            return str(current["until"]) if current["until"] is not None else now
        known = reset_at is not None and reset_at > now
        until = reset_at if known and reset_at is not None else format_ts(now_dt + self._limit_pause)
        write_status(
            tx,
            self._events,
            now,
            actor,
            provider,
            "exhausted" if known else "paused",
            until,
            "usage limit reported by a run",
            "runner",
        )
        agent = load_agent_by_node(tx, run["agent_node"])
        create_escalation(
            tx,
            self._writer,
            now=now,
            actor=actor,
            task_id=None,
            raised_by=actor,
            audience="owner",
            cause="provider_limit",
            question=_LIMIT_QUESTION.format(
                provider=provider, run_id=run["id"], agent=agent["identity"], until=until
            ),
            options=[],
            recommendation=None,
            source_message_id=None,
            notify=True,
        )
        return until

    # ------------------------------------------------------------------ closing runs

    def _expire(
        self,
        tx: Tx,
        actor: str,
        now: str,
        *,
        runner_node: str | None = None,
        agent_node: str | None = None,
    ) -> int:
        """Mark overdue ``starting``/``running`` runs ``lost`` (lazy expiry), releasing their claims."""
        clauses = ["state IN ('starting', 'running')", "expires_at <= ?"]
        params: list[str] = [now]
        for column, value in (("runner_node", runner_node), ("agent_node", agent_node)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        overdue = tx.fetchall(
            f"SELECT * FROM runs WHERE {' AND '.join(clauses)} ORDER BY started_at, id", params
        )
        for run in overdue:
            self._close(
                tx, actor, run, "lost", now, exit_code=None, session_ref=None, detail={}, release_at=now
            )
        return len(overdue)

    def _close(
        self,
        tx: Tx,
        actor: str,
        run: sqlite3.Row,
        state: str,
        now: str,
        *,
        exit_code: int | None,
        session_ref: str | None,
        detail: dict[str, Any],
        release_at: str,
    ) -> None:
        """End ``run`` in ``state``: record the outcome, idle its session, release claims if it failed."""
        mutations = tx.fetchone("SELECT COUNT(*) AS n FROM events WHERE run_id = ?", (run["id"],))
        assert mutations is not None
        updated = tx.execute(
            "UPDATE runs SET state = ?, exit_code = ?, hub_mutations = ?, ended_at = ?, detail = ? "
            "WHERE id = ? AND state IN ('starting', 'running')",
            (state, exit_code, mutations["n"], now, json.dumps(detail, sort_keys=True), run["id"]),
        )
        if updated != 1:
            raise VersionConflict("run", run["id"], -1, -1)
        session = tx.fetchone("SELECT * FROM sessions WHERE id = ?", (run["session_id"],))
        if session is not None and session["state"] == "running":
            tx.execute(
                "UPDATE sessions SET state = 'idle', "
                "provider_session_ref = COALESCE(?, provider_session_ref), version = version + 1 "
                "WHERE id = ? AND version = ?",
                (session_ref, session["id"], session["version"]),
            )
            self._events.emit(
                tx,
                ENTITY_SESSION,
                session["id"],
                ev.SESSION_UPDATED,
                actor,
                {"session_id": session["id"], "state": "idle", "run_id": run["id"]},
            )
        released = self._release_claims(tx, actor, run["id"], release_at) if state in _RELEASING else 0
        self._events.emit(
            tx,
            ENTITY_RUN,
            run["id"],
            ev.RUN_LOST if state == "lost" else ev.RUN_FINISHED,
            actor,
            {
                "run_id": run["id"],
                "state": state,
                "exit_code": exit_code,
                "hub_mutations": mutations["n"],
                "released_claims": released,
            },
        )

    def _release_claims(self, tx: Tx, actor: str, run_id: str, visible_after: str) -> int:
        """Return the run's still-``CLAIMED`` deliveries to ``PENDING`` without spending an attempt."""
        claimed = tx.fetchall(
            "SELECT d.id AS id, d.message_id AS message_id, d.attempts AS attempts, d.version AS version, "
            "m.task_id AS task_id FROM deliveries d JOIN messages m ON m.id = d.message_id "
            "WHERE d.claimed_by_run = ? AND d.state = 'CLAIMED' ORDER BY d.id",
            (run_id,),
        )
        for row in claimed:
            attempts = max(0, int(row["attempts"]) - 1)
            updated = tx.execute(
                "UPDATE deliveries SET state = 'PENDING', claim_token = NULL, claimed_by_run = NULL, "
                "attempts = ?, visible_after = ?, version = version + 1 WHERE id = ? AND version = ?",
                (attempts, visible_after, row["id"], row["version"]),
            )
            if updated != 1:
                raise VersionConflict("delivery", row["id"], row["version"], -1)
            entity, entity_id = event_ref(row["task_id"], row["message_id"])
            self._events.emit(
                tx,
                entity,
                entity_id,
                ev.DELIVERY_RELEASED,
                actor,
                {
                    "delivery_id": row["id"],
                    "message_id": row["message_id"],
                    "attempts": attempts,
                    "visible_after": visible_after,
                    "run_id": run_id,
                },
            )
        return len(claimed)

    # ------------------------------------------------------------------ reads

    def list_runs(self, actor: str, states: list[str] | None = None) -> list[dict[str, Any]]:
        """``GET /v1/runs``: the caller's own runs, newest first, optionally only in some states."""
        wanted = states or []
        unknown = [s for s in wanted if s not in RUN_STATES]
        if unknown:
            raise DomainValidationError(f"unknown run state {unknown[0]!r}")
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.RUN_LIST, Context())
            clauses = ["runner_node = ?"]
            params: list[str] = [actor]
            if wanted:
                clauses.append(f"state IN ({', '.join('?' for _ in wanted)})")
                params.extend(wanted)
            rows = rx.fetchall(
                f"SELECT * FROM runs WHERE {' AND '.join(clauses)} ORDER BY started_at DESC, id DESC", params
            )
        return [run_summary(r) for r in rows]
