"""REST routes for the catalog (PLAN_V2 section 4.3). Same operations and shapes as the MCP tools."""

from typing import Any

from fastapi import APIRouter, Depends, Header, Query, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import current_actor, get_catalog_service
from trishul_agent_hub.domain.catalog import CatalogService

router = APIRouter(prefix="/catalog", tags=["catalog"])


class CatalogFilesRequest(BaseModel):
    files: dict[str, str | None]


class CatalogApplyRequest(BaseModel):
    files: dict[str, str | None]
    expected_sha256: str
    note: str = ""


@router.get("")
def get_catalog(
    file: str | None = Query(default=None),
    actor: str = Depends(current_actor),
    svc: CatalogService = Depends(get_catalog_service),
) -> dict[str, Any]:
    return svc.get(actor, file)


@router.post("/validate")
def validate_catalog(
    body: CatalogFilesRequest,
    actor: str = Depends(current_actor),
    svc: CatalogService = Depends(get_catalog_service),
) -> dict[str, Any]:
    return svc.validate(actor, body.files)


@router.post("/apply", status_code=status.HTTP_200_OK)
def apply_catalog(
    body: CatalogApplyRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: CatalogService = Depends(get_catalog_service),
) -> dict[str, Any]:
    return svc.apply(actor, body.files, body.expected_sha256, body.note, idempotency_key=idempotency_key)
