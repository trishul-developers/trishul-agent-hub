"""REST routes for escalations (H2.09)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import current_actor, get_escalation_service
from trishul_agent_hub.messaging.escalations import EscalationService

router = APIRouter(prefix="/escalations", tags=["escalations"])


class RaiseEscalationRequest(BaseModel):
    task_id: str
    audience: str
    question: str
    options: list[Any] | None = None
    recommendation: str | None = None


class ResolveEscalationRequest(BaseModel):
    resolution: str
    expected_version: int


@router.post("", status_code=status.HTTP_201_CREATED)
def raise_escalation(
    body: RaiseEscalationRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: EscalationService = Depends(get_escalation_service),
) -> dict[str, Any]:
    escalation = svc.raise_escalation(
        actor,
        body.task_id,
        body.audience,
        body.question,
        body.options,
        body.recommendation,
        idempotency_key=idempotency_key,
    )
    return escalation.to_dict()


@router.get("")
def list_escalations(
    state: str | None = None,
    audience: str | None = None,
    actor: str = Depends(current_actor),
    svc: EscalationService = Depends(get_escalation_service),
) -> list[dict[str, Any]]:
    return [e.to_dict() for e in svc.list_escalations(actor, state=state, audience=audience)]


@router.post("/{escalation_id}/resolve")
def resolve_escalation(
    escalation_id: str,
    body: ResolveEscalationRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: EscalationService = Depends(get_escalation_service),
) -> dict[str, Any]:
    escalation = svc.resolve(
        actor, escalation_id, body.resolution, body.expected_version, idempotency_key=idempotency_key
    )
    return escalation.to_dict()
