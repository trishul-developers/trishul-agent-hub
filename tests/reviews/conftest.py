"""Fixtures for review tests: the messaging team plus a ReviewService and task helpers."""

from collections.abc import Iterator
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.messaging.conftest import MsgEnv, build_env
from trishul_agent_hub.domain.reviews import Review, ReviewResult, ReviewService
from trishul_agent_hub.domain.tasks import Task, TaskFields


@dataclass
class RevEnv(MsgEnv):
    """``MsgEnv`` (controller, codex engineer, claude reviewer, codex outsider) plus reviews."""

    reviews: ReviewService
    codex_reviewer: str

    def awaiting(
        self,
        risk_tier: str = "tier2",
        participants: list[str] | None = None,
        revision: str = "rev1",
    ) -> Task:
        """A fresh task owned by the codex engineer, with a candidate at ``revision`` awaiting review."""
        task = self.tasks.create_task(
            self.controller,
            self.row("SELECT id FROM projects")["id"],
            TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier=risk_tier),
            idempotency_key=uuid4().hex,
        )
        task = self.tasks.transition(
            self.controller, task.id, "READY", task.version, idempotency_key=uuid4().hex
        )
        task = self.tasks.assign(
            self.controller,
            task.id,
            self.engineer,
            "codex",
            task.version,
            idempotency_key=uuid4().hex,
        )
        task = self.tasks.set_participants(
            self.controller,
            task.id,
            participants if participants is not None else [self.reviewer],
            task.version,
            idempotency_key=uuid4().hex,
        )
        return self.candidate(task, revision)

    def candidate(self, task: Task, revision: str) -> Task:
        """The engineer starts an attempt on ``task`` and submits ``revision``."""
        started = self.tasks.start_attempt(
            self.engineer, task.id, None, task.version, idempotency_key=uuid4().hex
        )
        return self.tasks.submit_candidate(
            self.engineer,
            task.id,
            started.attempt.id,
            revision,
            started.task.version,
            idempotency_key=uuid4().hex,
        ).task

    def review(
        self,
        actor: str,
        task: Task,
        verdict: str = "approve",
        revision: str | None = None,
        findings: list[dict[str, Any]] | None = None,
        key: str | None = None,
    ) -> ReviewResult:
        return self.reviews.submit_review(
            actor,
            task.id,
            revision if revision is not None else self.latest_revision(task),
            verdict,
            "summary",
            findings if findings is not None else [],
            task.version,
            idempotency_key=key if key is not None else self.ids.new(),
        )

    def latest_revision(self, task: Task) -> str:
        row = self.row(
            "SELECT candidate_revision FROM task_attempts WHERE task_id = ? AND outcome = 'candidate' "
            "ORDER BY n DESC LIMIT 1",
            (task.id,),
        )
        return str(row["candidate_revision"])

    def current(self, task: Task) -> Task:
        return self.tasks.get_task(task.id)

    def stored_reviews(self, task: Task) -> list[Review]:
        return self.reviews.list_reviews(self.controller, task.id)


def _build(m: MsgEnv) -> RevEnv:
    reviewer2 = m.nodes.create_node(
        m.owner, "agent.codex-reviewer.1", "specialist", "codex", "cross-reviewer", "reviewer2"
    ).id
    reviews = ReviewService(
        m.store,
        m.clock,
        m.ids,
        m.tasks,
        cross_provider_tiers=m.config.routing.review_rules.cross_provider_required,
    )
    return RevEnv(
        **{f.name: getattr(m, f.name) for f in fields(m)}, reviews=reviews, codex_reviewer=reviewer2
    )


@pytest.fixture
def rev_env(tmp_path: Path) -> Iterator[RevEnv]:
    for m in build_env(tmp_path):
        yield _build(m)
