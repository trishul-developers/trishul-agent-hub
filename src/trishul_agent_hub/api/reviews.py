"""REST routes for reviews and acceptance (PLAN 3.2)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import current_actor, get_review_service
from trishul_agent_hub.domain.reviews import ReviewService

router = APIRouter(prefix="/tasks", tags=["reviews"])


class SubmitReviewRequest(BaseModel):
    revision: str
    verdict: str
    summary: str
    expected_version: int
    findings: list[Any] = []


class AcceptTaskRequest(BaseModel):
    revision: str
    expected_version: int
    merged_revision: str | None = None
    override_reason: str | None = None


@router.post("/{task_id}/reviews", status_code=status.HTTP_201_CREATED)
def submit_review(
    task_id: str,
    body: SubmitReviewRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ReviewService = Depends(get_review_service),
) -> dict[str, Any]:
    result = svc.submit_review(
        actor,
        task_id,
        body.revision,
        body.verdict,
        body.summary,
        body.findings,
        body.expected_version,
        idempotency_key,
    )
    return result.to_dict()


@router.get("/{task_id}/reviews")
def list_reviews(
    task_id: str,
    actor: str = Depends(current_actor),
    svc: ReviewService = Depends(get_review_service),
) -> list[dict[str, Any]]:
    return [review.to_dict() for review in svc.list_reviews(actor, task_id)]


@router.post("/{task_id}/accept")
def accept_task(
    task_id: str,
    body: AcceptTaskRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ReviewService = Depends(get_review_service),
) -> dict[str, Any]:
    task = svc.accept_task(
        actor,
        task_id,
        body.revision,
        body.expected_version,
        body.merged_revision,
        body.override_reason,
        idempotency_key=idempotency_key,
    )
    return task.to_dict()
