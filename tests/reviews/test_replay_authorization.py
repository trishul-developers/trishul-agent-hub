"""Current authorization is required even when a result is cached."""

import pytest

from tests.reviews.conftest import RevEnv
from trishul_agent_hub.errors import Forbidden, IdempotencyConflict


def snapshot(env: RevEnv) -> tuple[int, ...]:
    return tuple(env.count(table) for table in ("events", "idempotency_records", "messages", "reviews"))


def test_review_replay_rechecks_participation(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    result = env.review(env.reviewer, task, "changes_requested", key="review")
    assert env.review(env.reviewer, task, "changes_requested", key="review") == result
    current = env.current(task)
    env.tasks.set_participants(env.controller, task.id, [], current.version, idempotency_key="remove")
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.review(env.reviewer, task, "changes_requested", key="review")
    assert snapshot(env) == before


def test_accept_replay_rechecks_actor_and_override(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    result = env.reviews.accept_task(
        env.owner, task.id, "rev1", task.version, override_reason="ok", idempotency_key="accept"
    )
    assert (
        env.reviews.accept_task(
            env.owner, task.id, "rev1", task.version, override_reason="ok", idempotency_key="accept"
        )
        == result
    )
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'controller' WHERE id = ?", (env.owner,))
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.reviews.accept_task(
            env.owner, task.id, "rev1", task.version, override_reason="ok", idempotency_key="accept"
        )
    assert snapshot(env) == before
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'owner' WHERE id = ?", (env.owner,))
    with pytest.raises(IdempotencyConflict):
        env.reviews.accept_task(
            env.owner, task.id, "rev1", task.version, override_reason="different", idempotency_key="accept"
        )


def test_accept_replay_rechecks_acceptor(rev_env: RevEnv) -> None:
    env = rev_env
    task = env.awaiting()
    env.review(env.reviewer, task)
    result = env.reviews.accept_task(env.controller, task.id, "rev1", task.version, idempotency_key="accept")
    assert (
        env.reviews.accept_task(env.controller, task.id, "rev1", task.version, idempotency_key="accept")
        == result
    )
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'specialist' WHERE id = ?", (env.controller,))
    before = snapshot(env)
    with pytest.raises(Forbidden):
        env.reviews.accept_task(env.controller, task.id, "rev1", task.version, idempotency_key="accept")
    assert snapshot(env) == before
