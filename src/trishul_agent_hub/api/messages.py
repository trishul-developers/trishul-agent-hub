"""REST routes for messages, the inbox and deliveries (H2.09)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel, Field

from trishul_agent_hub.api.dependencies import current_actor, get_delivery_service, get_message_service
from trishul_agent_hub.errors import DomainValidationError
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.messages import MessageService

router = APIRouter(tags=["messages"])


class SendMessageRequest(BaseModel):
    body: dict[str, Any]
    to: str | None = None
    recipient_identity: str | None = None  # alias of `to` for existing clients
    type: str = "message"
    task_id: str | None = None
    correlation_id: str | None = None
    reply_to: str | None = None
    expected_response: str = "answer"
    revision: str | None = None
    respond_by: str | None = None


class ReceiveRequest(BaseModel):
    max: int = Field(default=10)
    visibility_seconds: int = Field(default=300)
    claim_seed: str | None = None


class AckRequest(BaseModel):
    claim_token: str
    expected_version: int


class ExtendRequest(BaseModel):
    claim_token: str
    seconds: int
    expected_version: int


class ClaimStatusRequest(BaseModel):
    claim_token: str


@router.post("/messages", status_code=status.HTTP_201_CREATED)
def send_message(
    body: SendMessageRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: MessageService = Depends(get_message_service),
) -> dict[str, Any]:
    if body.to is not None and body.recipient_identity is not None and body.to != body.recipient_identity:
        raise DomainValidationError("give `to` or `recipient_identity`, not two different values")
    result = svc.send(
        actor,
        body.to if body.to is not None else body.recipient_identity,
        body.type,
        body.task_id,
        body.correlation_id,
        body.revision,
        body.body,
        body.expected_response,
        respond_by=body.respond_by,
        reply_to=body.reply_to,
        idempotency_key=idempotency_key,
    )
    return result.to_dict()


@router.post("/inbox/receive")
def receive(
    body: ReceiveRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: DeliveryService = Depends(get_delivery_service),
) -> dict[str, Any]:
    claimed = svc.receive(
        actor,
        max=body.max,
        visibility_seconds=body.visibility_seconds,
        idempotency_key=idempotency_key,
        claim_seed=body.claim_seed,
    )
    return {"deliveries": [item.to_dict() for item in claimed]}


@router.post("/deliveries/{delivery_id}/ack")
def ack_delivery(
    delivery_id: str,
    body: AckRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: DeliveryService = Depends(get_delivery_service),
) -> dict[str, Any]:
    return svc.ack(actor, delivery_id, body.claim_token, body.expected_version, idempotency_key).to_dict()


@router.post("/deliveries/{delivery_id}/extend")
def extend_delivery(
    delivery_id: str,
    body: ExtendRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: DeliveryService = Depends(get_delivery_service),
) -> dict[str, Any]:
    return svc.extend(
        actor, delivery_id, body.claim_token, body.seconds, body.expected_version, idempotency_key
    ).to_dict()


@router.post("/deliveries/{delivery_id}/claim-status")
def claim_status(
    delivery_id: str,
    body: ClaimStatusRequest,
    actor: str = Depends(current_actor),
    svc: DeliveryService = Depends(get_delivery_service),
) -> dict[str, Any]:
    return svc.claim_status(actor, delivery_id, body.claim_token)
