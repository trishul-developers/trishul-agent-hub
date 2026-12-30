"""A1.1: the task state machine, exhaustively over every from x to pair (H1.04)."""

import itertools

import pytest

from trishul_agent_hub.domain.task_states import (
    TERMINAL,
    TaskStatus,
    TransitionContext,
    check_transition,
)
from trishul_agent_hub.errors import DependencyNotAccepted, GuardFailed, IllegalTransition

S = TaskStatus

_FIXED_REASON: dict[tuple[S, S], str] = {
    (S.AWAITING_REVIEW, S.RUNNING): "changes_requested",
    (S.INTEGRATING, S.AWAITING_REVIEW): "conflict_resolution_changed_code",
    (S.VERIFYING, S.RUNNING): "verification_failed",
}

_PLAIN_EDGES = {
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
_NON_TERMINAL = [s for s in S if s not in TERMINAL]
_ANY_EDGES = {(f, t) for f in _NON_TERMINAL for t in (S.BLOCKED, S.FAILED, S.CANCELLED) if f != t}


def _legal(frm: S, to: S, blocked_from: S | None) -> bool:
    if frm is S.BLOCKED:
        return to in (S.FAILED, S.CANCELLED) or (blocked_from is not None and to is blocked_from)
    return (frm, to) in _PLAIN_EDGES or (frm, to) in _ANY_EDGES


def _satisfied(frm: S, to: S, blocked_from: S | None) -> TransitionContext:
    reason: str | None = _FIXED_REASON.get((frm, to))
    if to in (S.BLOCKED, S.FAILED, S.CANCELLED):
        reason = "because"
    return TransitionContext(
        prerequisites_unaccepted=(),
        owner_node="node-1",
        candidate_recorded=True,
        reason=reason,
        blocked_from=blocked_from,
    )


def test_terminal_set() -> None:
    assert {S.ACCEPTED, S.FAILED, S.CANCELLED} == TERMINAL


@pytest.mark.parametrize(("frm", "to"), list(itertools.product(S, S)))
def test_every_pair_matches_the_spec_table(frm: S, to: S) -> None:
    blocked_from = S.RUNNING if frm is S.BLOCKED else None
    ctx = _satisfied(frm, to, blocked_from)
    if _legal(frm, to, blocked_from):
        check_transition(frm, to, ctx)
    else:
        with pytest.raises(IllegalTransition) as exc:
            check_transition(frm, to, ctx)
        assert exc.value.from_status == frm
        assert exc.value.to_status == to


@pytest.mark.parametrize("blocked_from", [s for s in S if s not in TERMINAL and s is not S.BLOCKED])
@pytest.mark.parametrize("to", list(S))
def test_blocked_returns_only_to_blocked_from(blocked_from: S, to: S) -> None:
    ctx = _satisfied(S.BLOCKED, to, blocked_from)
    if to in (S.FAILED, S.CANCELLED) or to is blocked_from:
        check_transition(S.BLOCKED, to, ctx)
    else:
        with pytest.raises(IllegalTransition):
            check_transition(S.BLOCKED, to, ctx)


def test_blocked_without_blocked_from_only_fails_or_cancels() -> None:
    ctx = TransitionContext(reason="x")
    for to in S:
        if to in (S.FAILED, S.CANCELLED):
            check_transition(S.BLOCKED, to, ctx)
        else:
            with pytest.raises(IllegalTransition):
                check_transition(S.BLOCKED, to, ctx)


def test_draft_to_ready_guard_lists_unaccepted_prerequisites() -> None:
    ctx = TransitionContext(prerequisites_unaccepted=("a", "b"))
    with pytest.raises(DependencyNotAccepted) as exc:
        check_transition(S.DRAFT, S.READY, ctx)
    assert exc.value.unaccepted == ("a", "b")
    check_transition(S.DRAFT, S.READY, TransitionContext())


def test_ready_to_assigned_requires_owner() -> None:
    with pytest.raises(GuardFailed) as exc:
        check_transition(S.READY, S.ASSIGNED, TransitionContext(owner_node=None))
    assert exc.value.guard == "owner_required"
    check_transition(S.READY, S.ASSIGNED, TransitionContext(owner_node="n"))


def test_running_to_awaiting_review_requires_recorded_candidate() -> None:
    with pytest.raises(GuardFailed) as exc:
        check_transition(S.RUNNING, S.AWAITING_REVIEW, TransitionContext(candidate_recorded=False))
    assert exc.value.guard == "candidate_required"
    check_transition(S.RUNNING, S.AWAITING_REVIEW, TransitionContext(candidate_recorded=True))


@pytest.mark.parametrize(("pair", "reason"), list(_FIXED_REASON.items()))
def test_fixed_reasons_are_enforced(pair: tuple[S, S], reason: str) -> None:
    frm, to = pair
    for bad in (None, "", "other"):
        with pytest.raises(GuardFailed) as exc:
            check_transition(frm, to, TransitionContext(reason=bad))
        assert exc.value.guard == "reason"
    check_transition(frm, to, TransitionContext(reason=reason))


@pytest.mark.parametrize("to", [S.BLOCKED, S.FAILED, S.CANCELLED])
@pytest.mark.parametrize("frm", _NON_TERMINAL)
def test_reason_required_for_blocked_failed_cancelled(frm: S, to: S) -> None:
    if frm is to:
        return
    for bad in (None, "", "   "):
        with pytest.raises(GuardFailed) as exc:
            check_transition(frm, to, TransitionContext(reason=bad, blocked_from=S.READY))
        assert exc.value.guard == "reason_required"
    check_transition(frm, to, TransitionContext(reason="why", blocked_from=S.READY))


def test_self_transitions_are_illegal() -> None:
    for s in S:
        with pytest.raises(IllegalTransition):
            check_transition(s, s, _satisfied(s, s, S.RUNNING))
