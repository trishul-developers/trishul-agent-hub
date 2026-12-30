"""Reviews and acceptance (PLAN 3.2): verdicts bound to a candidate revision, and the accept gate.

Every operation is one write transaction that changes rows, sends its message and emits its
events together (hard rules 2 and 3), is authorised in the domain layer (rule 1) and runs under
an idempotency key (rule 5). The actor is always the authenticated node (rule 7).
"""

import json
import sqlite3
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.domain.task_states import REASON_CHANGES_REQUESTED, TaskStatus
from trishul_agent_hub.domain.tasks import Task, TaskService
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    GateNotSatisfied,
    GuardFailed,
    IllegalState,
    NotFound,
    StaleRevision,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import ENTITY_TASK, Writer, dump_json, node_by_id, require_text
from trishul_agent_hub.store.db import Store, Tx

VERDICTS = ("approve", "changes_requested")
_BLOCKING_SEVERITIES = frozenset({"blocking", "major"})
_OP_SUBMIT = "review.submit"
_OP_ACCEPT = "task.accept"
_REVIEW_FINDINGS = "review_findings"
_STATUS_NOTICE = "status_notice"


class Finding(BaseModel):
    """One review finding."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["blocking", "major", "minor", "nit"]
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    text: str = Field(min_length=1)


_FINDINGS = TypeAdapter(list[Finding])


def _validate_findings(findings: Sequence[Any]) -> list[dict[str, Any]]:
    try:
        parsed = _FINDINGS.validate_python(list(findings), strict=True)
    except ValidationError as exc:
        raise DomainValidationError(
            f"findings are invalid: {exc.errors(include_url=False)[0]['msg']}"
        ) from exc
    if any(not finding.text.strip() for finding in parsed):
        raise DomainValidationError("findings are invalid: text must not be blank")
    return [finding.model_dump(exclude_none=True) for finding in parsed]


@dataclass(frozen=True)
class Review:
    """A ``reviews`` row."""

    id: str
    task_id: str
    reviewer_node: str
    revision: str
    verdict: str
    summary: str
    findings: list[dict[str, Any]]
    created_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Review:
        """Build a review from a ``reviews`` row."""
        return cls(
            id=row["id"],
            task_id=row["task_id"],
            reviewer_node=row["reviewer_node"],
            revision=row["revision"],
            verdict=row["verdict"],
            summary=row["summary"],
            findings=json.loads(row["findings"]),
            created_at=row["created_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form."""
        return asdict(self)


@dataclass(frozen=True)
class ReviewResult:
    """The stored review and the task after the review was applied."""

    review: Review
    task: Task

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form (also the stored idempotent result)."""
        return {"review": self.review.to_dict(), "task": self.task.to_dict()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewResult:
        """Inverse of ``to_dict``."""
        return cls(Review(**data["review"]), Task.from_dict(data["task"]))


def _load_task(db: Tx, task_id: str) -> sqlite3.Row:
    row = db.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
    if row is None:
        raise NotFound("task", task_id)
    return row


def _latest_candidate(tx: Tx, task_id: str) -> str | None:
    """The revision of the task's latest candidate attempt."""
    row = tx.fetchone(
        "SELECT candidate_revision FROM task_attempts "
        "WHERE task_id = ? AND outcome = 'candidate' ORDER BY n DESC LIMIT 1",
        (task_id,),
    )
    return None if row is None else str(row["candidate_revision"])


def _require_awaiting_review(row: sqlite3.Row) -> None:
    if row["status"] != TaskStatus.AWAITING_REVIEW:
        raise IllegalState(row["id"], row["status"], str(TaskStatus.AWAITING_REVIEW))


def _require_latest_revision(tx: Tx, row: sqlite3.Row, revision: str) -> None:
    latest = _latest_candidate(tx, row["id"])
    if revision != latest:
        raise StaleRevision(row["id"], revision, latest)


class ReviewService:
    """Submit and list reviews, and accept a reviewed candidate."""

    def __init__(
        self,
        store: Store,
        clock: Clock,
        ids: IdFactory,
        tasks: TaskService,
        cross_provider_tiers: Collection[str],
    ) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._tasks = tasks
        self._events = EventLog(clock, ids)
        self._writer = Writer(clock, ids)
        self._cross_provider_tiers = frozenset(cross_provider_tiers) | {"tier1", "tier2"}

    # ------------------------------------------------------------------ submit

    def submit_review(
        self,
        actor: str,
        task_id: str,
        revision: str,
        verdict: str,
        summary: str,
        findings: Sequence[Any],
        expected_version: int,
        idempotency_key: str,
    ) -> ReviewResult:
        """Record a verdict on the task's latest candidate and tell the task owner.

        The reviewer must take part in the task without owning it, the task must be
        ``AWAITING_REVIEW`` and ``revision`` must be its latest candidate revision. A
        ``changes_requested`` verdict moves the task back to ``RUNNING`` in the same transaction,
        recorded under the ``policy`` node.
        """
        require_text(idempotency_key, "idempotency_key")
        require_text(revision, "revision")
        require_text(summary, "summary")
        if verdict not in VERDICTS:
            raise DomainValidationError(f"verdict must be one of {', '.join(VERDICTS)}")
        stored_findings = _validate_findings(findings)
        request = {
            "task_id": task_id,
            "revision": revision,
            "verdict": verdict,
            "summary": summary,
            "findings": stored_findings,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = _load_task(tx, task_id)
            if row["version"] != expected_version:
                raise VersionConflict("task", task_id, expected_version, row["version"])
            _require_awaiting_review(row)
            _require_latest_revision(tx, row, revision)
            now = format_ts(self._clock.now())
            review_id = self._ids.new()
            tx.execute(
                "INSERT INTO reviews (id, task_id, reviewer_node, revision, verdict, summary, findings, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    review_id,
                    task_id,
                    actor,
                    revision,
                    verdict,
                    summary,
                    dump_json(stored_findings, "findings"),
                    now,
                ),
            )
            self._events.emit(
                tx,
                ENTITY_TASK,
                task_id,
                ev.REVIEW_SUBMITTED,
                actor,
                {
                    "review_id": review_id,
                    "reviewer_node": actor,
                    "revision": revision,
                    "verdict": verdict,
                    "findings": len(stored_findings),
                },
            )
            self._writer.post_message(
                tx,
                now=now,
                actor=actor,
                sender=actor,
                recipient=node_by_id(tx, row["owner_node"]),
                type=_REVIEW_FINDINGS,
                task_id=task_id,
                correlation_id=f"review-{review_id}",
                revision=revision,
                expected_response="action" if verdict == "changes_requested" else "none",
                respond_by=None,
                body_json=dump_json(
                    {
                        "review_id": review_id,
                        "verdict": verdict,
                        "summary": summary,
                        "findings": stored_findings,
                    },
                    "body",
                ),
            )
            if verdict == "changes_requested":
                task = self._tasks.change_status_in_tx(
                    tx,
                    self._policy_node(tx),
                    task_id,
                    TaskStatus.RUNNING,
                    reason=REASON_CHANGES_REQUESTED,
                    details={"reviewer_node": actor, "review_id": review_id},
                )
            else:
                task = Task.from_row(_load_task(tx, task_id))
                self._notify_controller_ready(tx, now, actor, task_id, revision, review_id)
            created = tx.fetchone("SELECT * FROM reviews WHERE id = ?", (review_id,))
            assert created is not None
            return ReviewResult(Review.from_row(created), task).to_dict()

        with self._store.write() as tx:
            row = _load_task(tx, task_id)
            authorize(load_actor(tx, actor), Operation.REVIEW_SUBMIT, Context.for_task(row))
            return ReviewResult.from_dict(
                run_idempotent(tx, self._clock, actor, _OP_SUBMIT, idempotency_key, request, fn)
            )

    def _notify_controller_ready(
        self, tx: Tx, now: str, actor: str, task_id: str, revision: str, review_id: str
    ) -> None:
        """Tell the controller node that the latest revision is approved (PLAN_V2 section 5.6).

        This is how a headless controller is woken for acceptance. A hub without a controller node
        has nobody to tell, so it sends nothing.
        """
        controller = tx.fetchone(
            "SELECT * FROM nodes WHERE kind = 'controller' ORDER BY created_at, id LIMIT 1"
        )
        if controller is None:
            return
        self._writer.post_message(
            tx,
            now=now,
            actor=actor,
            sender=actor,
            recipient=controller,
            type=_STATUS_NOTICE,
            task_id=task_id,
            correlation_id=f"review-{review_id}-ready",
            revision=revision,
            expected_response="action",
            respond_by=None,
            body_json=dump_json(
                {
                    "notice": "ready_to_accept",
                    "task_id": task_id,
                    "revision": revision,
                    "review_id": review_id,
                },
                "body",
            ),
        )

    @staticmethod
    def _policy_node(tx: Tx) -> str:
        row = tx.fetchone("SELECT id FROM nodes WHERE kind = 'policy' ORDER BY created_at, id LIMIT 1")
        if row is None:
            raise GuardFailed("no_policy_node", "no policy node exists to record the transition")
        return str(row["id"])

    # ------------------------------------------------------------------ read

    def list_reviews(self, actor: str, task_id: str) -> list[Review]:
        """``review.read``: the task's reviews, oldest first, if ``actor`` may see the task."""
        with self._store.read() as rx:
            row = rx.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
            if row is None:
                raise NotFound("task", task_id)
            authorize(load_actor(rx, actor), Operation.REVIEW_READ, Context.for_task(row))
            rows = rx.fetchall("SELECT * FROM reviews WHERE task_id = ? ORDER BY created_at, id", (task_id,))
        return [Review.from_row(r) for r in rows]

    # ------------------------------------------------------------------ accept

    def accept_task(
        self,
        actor: str,
        task_id: str,
        revision: str,
        expected_version: int,
        merged_revision: str | None = None,
        override_reason: str | None = None,
        *,
        idempotency_key: str,
    ) -> Task:
        """Accept the reviewed candidate ``revision`` (owner or controller).

        The gate needs an ``approve`` review at ``revision`` without ``blocking`` or ``major``
        findings; for the configured cross-provider tiers its reviewer must be of another provider
        than the task owner. Only the ``owner`` node may bypass the gate, with ``override_reason``.
        One transaction walks ``AWAITING_REVIEW`` to ``ACCEPTED`` through ``INTEGRATING`` and
        ``VERIFYING`` and emits ``task.accepted``.
        """
        require_text(idempotency_key, "idempotency_key")
        require_text(revision, "revision")
        if override_reason is not None:
            require_text(override_reason, "override_reason")
        request = {
            "task_id": task_id,
            "revision": revision,
            "expected_version": expected_version,
            "merged_revision": merged_revision,
            "override_reason": override_reason,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            row = _load_task(tx, task_id)
            if row["version"] != expected_version:
                raise VersionConflict("task", task_id, expected_version, row["version"])
            _require_awaiting_review(row)
            _require_latest_revision(tx, row, revision)
            failure = self._gate_failure(tx, row, revision)
            if failure is not None and override_reason is None:
                raise failure
            task: Task | None = None
            for step in (TaskStatus.INTEGRATING, TaskStatus.VERIFYING, TaskStatus.ACCEPTED):
                task = self._tasks.change_status_in_tx(tx, actor, task_id, step, reason=None)
            assert task is not None
            self._events.emit(
                tx,
                ENTITY_TASK,
                task_id,
                ev.TASK_ACCEPTED,
                actor,
                {
                    "revision": revision,
                    "merged_revision": merged_revision,
                    "override_reason": override_reason,
                    "gate_bypassed": failure is not None,
                },
            )
            return task.to_dict()

        with self._store.write() as tx:
            row = _load_task(tx, task_id)
            acting = load_actor(tx, actor)
            authorize(acting, Operation.TASK_ACCEPT, Context.for_task(row))
            if override_reason is not None and acting.kind != "owner":
                raise Forbidden(Operation.TASK_ACCEPT.value, "only the owner may override the review gate")
            return Task.from_dict(
                run_idempotent(tx, self._clock, actor, _OP_ACCEPT, idempotency_key, request, fn)
            )

    def _gate_failure(self, tx: Tx, task: sqlite3.Row, revision: str) -> GateNotSatisfied | None:
        """Why the accept gate is not met at ``revision``, or None when it is."""
        owner = tx.fetchone("SELECT provider FROM nodes WHERE id = ?", (task["owner_node"],))
        if owner is None or not owner["provider"] or task["owner_provider"] != owner["provider"]:
            return GateNotSatisfied(
                "owner_provider_invalid",
                "task owner provider is missing or inconsistent",
                {"revision": revision, "risk_tier": task["risk_tier"]},
            )
        approvals = tx.fetchall(
            "SELECT r.findings, n.provider FROM reviews r JOIN nodes n ON n.id = r.reviewer_node "
            "WHERE r.task_id = ? AND r.revision = ? AND r.verdict = 'approve' ORDER BY r.created_at, r.id",
            (task["id"], revision),
        )
        context: dict[str, object] = {"revision": revision, "risk_tier": task["risk_tier"]}
        if not approvals:
            return GateNotSatisfied("no_approval", f"no approval at revision {revision!r}", context)
        clean = [
            a
            for a in approvals
            if not any(f["severity"] in _BLOCKING_SEVERITIES for f in json.loads(a["findings"]))
        ]
        if not clean:
            return GateNotSatisfied(
                "blocking_findings",
                f"every approval at revision {revision!r} has blocking or major findings",
                context,
            )
        if task["risk_tier"] in self._cross_provider_tiers:
            owner_provider = task["owner_provider"]
            if not any(
                a["provider"] is not None and owner_provider is not None and a["provider"] != owner_provider
                for a in clean
            ):
                return GateNotSatisfied(
                    "cross_provider_required",
                    f"risk tier {task['risk_tier']!r} needs an approval from a provider other than the "
                    "task owner's",
                    {**context, "owner_provider": owner_provider},
                )
        return None
