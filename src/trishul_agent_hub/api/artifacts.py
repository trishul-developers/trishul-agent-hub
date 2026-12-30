"""REST router for artifact operations (H1.09)."""

import json
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, UploadFile, status
from fastapi.responses import StreamingResponse

from trishul_agent_hub.api.dependencies import current_actor, get_artifact_service
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.errors import DomainValidationError

router = APIRouter(prefix="/artifacts", tags=["artifacts"])


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload_artifact(
    file: UploadFile = File(...),
    kind: str = Form(...),
    task_id: str | None = Form(None),
    attempt_id: str | None = Form(None),
    revision: str | None = Form(None),
    meta: str | None = Form(None),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ArtifactService = Depends(get_artifact_service),
) -> dict[str, Any]:
    meta_dict: dict[str, Any] | None = None
    if meta is not None and meta.strip():
        try:
            parsed = json.loads(meta)
            if not isinstance(parsed, dict):
                raise DomainValidationError("meta form field must be a valid JSON object")
            meta_dict = parsed
        except json.JSONDecodeError as exc:
            raise DomainValidationError(f"meta form field is invalid JSON: {exc}") from exc

    artifact = svc.put(
        actor=actor,
        stream_or_bytes=file.file,
        kind=kind,
        meta=meta_dict,
        task_id=task_id,
        attempt_id=attempt_id,
        revision=revision,
        idempotency_key=idempotency_key,
    )
    return artifact.to_dict()


@router.get("/{artifact_id}")
def get_artifact(
    artifact_id: str,
    actor: str = Depends(current_actor),
    svc: ArtifactService = Depends(get_artifact_service),
) -> dict[str, Any]:
    art = svc.get_for(actor, artifact_id)
    return art.to_dict()


@router.get("/{artifact_id}/content")
def get_artifact_content(
    artifact_id: str,
    actor: str = Depends(current_actor),
    svc: ArtifactService = Depends(get_artifact_service),
) -> StreamingResponse:
    content_stream = svc.open_for(actor, artifact_id)
    return StreamingResponse(
        content_stream,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{artifact_id}"'},
    )
