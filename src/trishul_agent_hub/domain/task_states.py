"""Task state machine (H1.04): pure transition and guard checks, no storage."""

from dataclasses import dataclass
from enum import StrEnum

from trishul_agent_hub.errors import DependencyNotAccepted, GuardFailed, IllegalTransition


class TaskStatus(StrEnum):
    """Task lifecycle states."""

    DRAFT = "DRAFT"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    INTEGRATING = "INTEGRATING"
    VERIFYING = "VERIFYING"
    BLOCKED = "BLOCKED"
    ACCEPTED = "ACCEPTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


S = TaskStatus

TERMINAL = frozenset({S.ACCEPTED, S.FAILED, S.CANCELLED})

REASON_CHANGES_REQUESTED = "changes_requested"
REASON_CONFLICT_RESOLUTION = "conflict_resolution_changed_code"
REASON_VERIFICATION_FAILED = "verification_failed"

_EDGES = frozenset(
    {
        (S.DRAFT, S.READY),
        (S.READY, S.ASSIGNED),
        (S.ASSIGNED, S.RUNNING),
        (S.ASSIGNED, S.READY),
        (S.RUNNING, S.AWAITING_REVIEW),
        (S.AWAITING_REVIEW, S.RUNNING),
        (S.AWAITING_REVIEW, S.INTEGRATING),
        (S.INTEGRATING, S.VERIFYING),
        (S.INTEGRATING, S.AWAITING_REVIEW),
        (S.VERIFYING, S.ACCEPTED),
        (S.VERIFYING, S.RUNNING),
    }
)

# Edges whose reason must be exactly this value.
_FIXED_REASONS: dict[tuple[S, S], str] = {
    (S.AWAITING_REVIEW, S.RUNNING): REASON_CHANGES_REQUESTED,
    (S.INTEGRATING, S.AWAITING_REVIEW): REASON_CONFLICT_RESOLUTION,
    (S.VERIFYING, S.RUNNING): REASON_VERIFICATION_FAILED,
}

# Targets reachable from any non-terminal state (except themselves), each needing a reason.
_ANY_TARGETS = frozenset({S.BLOCKED, S.FAILED, S.CANCELLED})


@dataclass(frozen=True)
class TransitionContext:
    """Facts the guards need; the task service fills them inside the write transaction."""

    prerequisites_unaccepted: tuple[str, ...] = ()
    owner_node: str | None = None
    candidate_recorded: bool = False
    reason: str | None = None
    blocked_from: TaskStatus | None = None


def _is_legal(current: TaskStatus, to: TaskStatus, blocked_from: TaskStatus | None) -> bool:
    if current in TERMINAL or current is to:
        return False
    if current is S.BLOCKED:
        return to in (S.FAILED, S.CANCELLED) or (blocked_from is not None and to is blocked_from)
    return (current, to) in _EDGES or to in _ANY_TARGETS


def check_transition(current: TaskStatus, to: TaskStatus, ctx: TransitionContext) -> None:
    """Raise ``IllegalTransition`` for an edge outside the table, ``GuardFailed`` for a guard."""
    if not _is_legal(current, to, ctx.blocked_from):
        raise IllegalTransition(current, to)
    if to in _ANY_TARGETS:
        if ctx.reason is None or not ctx.reason.strip():
            raise GuardFailed("reason_required", f"a reason is required to move to {to}")
        return
    required_reason = _FIXED_REASONS.get((current, to))
    if required_reason is not None and ctx.reason != required_reason:
        raise GuardFailed("reason", f"{current} -> {to} requires reason {required_reason!r}")
    if current is S.DRAFT and to is S.READY and ctx.prerequisites_unaccepted:
        raise DependencyNotAccepted(ctx.prerequisites_unaccepted)
    if current is S.READY and to is S.ASSIGNED and ctx.owner_node is None:
        raise GuardFailed("owner_required", "assigning a task requires an owner node")
    if current is S.RUNNING and to is S.AWAITING_REVIEW and not ctx.candidate_recorded:
        raise GuardFailed("candidate_required", "a candidate attempt must be recorded in the same operation")
