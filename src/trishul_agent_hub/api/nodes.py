"""REST router for node and token management (H2.02); owner only."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import current_actor, get_node_service, get_token_service
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService

router = APIRouter(prefix="/nodes", tags=["nodes"])


class CreateNodeRequest(BaseModel):
    identity: str
    kind: str
    provider: str | None = None
    role: str | None = None


@router.post("", status_code=status.HTTP_201_CREATED)
def create_node(
    body: CreateNodeRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: NodeService = Depends(get_node_service),
) -> dict[str, Any]:
    node = svc.create_node(
        actor, body.identity, body.kind, body.provider, body.role, idempotency_key=idempotency_key
    )
    return node.to_dict()


@router.get("")
def list_nodes(
    actor: str = Depends(current_actor),
    svc: NodeService = Depends(get_node_service),
) -> list[dict[str, Any]]:
    return [node.to_dict() for node in svc.list_nodes(actor)]


class IssueTokenRequest(BaseModel):
    verifier: str


@router.post("/{node_id}/token")
def issue_token(
    node_id: str,
    body: IssueTokenRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TokenService = Depends(get_token_service),
) -> dict[str, Any]:
    """Issue (or rotate) the node token from a client-supplied SHA-256 verifier.

    The hub never sees the plaintext token; the response carries public metadata only.
    """
    issued = svc.issue_token(actor, node_id, body.verifier, idempotency_key)
    return {"node_id": issued.node_id, "identity": issued.identity}


@router.delete("/{node_id}/token")
def revoke_token(
    node_id: str,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TokenService = Depends(get_token_service),
) -> dict[str, Any]:
    svc.revoke(actor, node_id, idempotency_key)
    return {"node_id": node_id, "revoked": True}
