"""REST routes of the messenger (messenger.md section 11.2): projects, roles, participants, message status."""

from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import (
    current_actor,
    get_app_credential_service,
    get_message_service,
    get_node_service,
    get_participant_service,
    get_project_service,
    get_role_service,
    get_session_service,
    get_token_service,
)
from trishul_agent_hub.auth.app_credentials import AppCredentialService
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService
from trishul_agent_hub.domain.participants import ParticipantService
from trishul_agent_hub.domain.projects import ProjectService
from trishul_agent_hub.domain.roles import RoleService
from trishul_agent_hub.domain.sessions_join import SessionService
from trishul_agent_hub.errors import Unauthenticated
from trishul_agent_hub.messaging.messages import MessageService

router = APIRouter(tags=["messenger"])


class IssueAppCredentialRequest(BaseModel):
    app: str
    provider: str
    verifier: str


class EndBindingRequest(BaseModel):
    address: str


@router.post("/app-credentials", status_code=status.HTTP_201_CREATED)
def issue_app_credential(
    body: IssueAppCredentialRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AppCredentialService = Depends(get_app_credential_service),
) -> dict[str, Any]:
    return svc.issue(actor, body.app, body.provider, body.verifier, idempotency_key=idempotency_key)


@router.post("/app-credentials/{app}/revoke")
def revoke_app_credential(
    app: str,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AppCredentialService = Depends(get_app_credential_service),
) -> dict[str, Any]:
    return svc.revoke(actor, app, idempotency_key=idempotency_key)


# Outside the guarded router: every guarded /v1 route refuses app credentials (REST is for owners).
identity_router = APIRouter(tags=["messenger"])


@identity_router.get("/app-credentials/self")
def app_credential_self(
    request: Request, tokens: TokenService = Depends(get_token_service)
) -> dict[str, Any]:
    """The identity behind the request's token, so an app can confirm which credential it holds.

    Unlike the other REST routes this accepts app credentials as well: it reveals only the caller's
    own identity, and a revoked or unknown token gets 401 like everywhere else.
    """
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credentials.strip():
        raise Unauthenticated("a bearer token is required")
    actor = tokens.authenticate(credentials.strip())
    return {
        "identity": actor.identity,
        "kind": actor.kind,
        "app_credential": actor.app_credential_id is not None,
    }


@router.get("/bindings")
def list_bindings(
    actor: str = Depends(current_actor), svc: SessionService = Depends(get_session_service)
) -> list[dict[str, Any]]:
    return svc.list_bindings(actor)


@router.post("/bindings/end")
def end_binding(
    body: EndBindingRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: SessionService = Depends(get_session_service),
) -> dict[str, Any]:
    return svc.end_by_address(actor, body.address, idempotency_key=idempotency_key)


class RegisterProjectRequest(BaseModel):
    project_dir: str
    name: str | None = None


class UpdateProjectRequest(BaseModel):
    project_dir: str
    expected_version: int


class DefineRoleRequest(BaseModel):
    instructions: str
    manage: bool = False
    expected_version: int | None = None


class CreateParticipantRequest(BaseModel):
    project: str
    name: str
    role: str
    provider: str | None = None
    kind: str = "specialist"


@router.post("/projects")
def register_project(
    body: RegisterProjectRequest,
    response: Response,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ProjectService = Depends(get_project_service),
) -> dict[str, Any]:
    project = svc.register(actor, body.project_dir, body.name, idempotency_key=idempotency_key)
    response.status_code = status.HTTP_201_CREATED if project["created"] else status.HTTP_200_OK
    return project


@router.get("/projects")
def list_projects(
    include_retired: bool = Query(default=False),
    actor: str = Depends(current_actor),
    svc: ProjectService = Depends(get_project_service),
) -> list[dict[str, Any]]:
    return svc.list_projects(actor, include_retired=include_retired)


@router.put("/projects/{project}")
def update_project(
    project: str,
    body: UpdateProjectRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ProjectService = Depends(get_project_service),
) -> dict[str, Any]:
    return svc.update(
        actor, project, body.project_dir, body.expected_version, idempotency_key=idempotency_key
    )


@router.delete("/projects/{project}")
def remove_project(
    project: str,
    expected_version: int = Query(ge=1),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ProjectService = Depends(get_project_service),
) -> dict[str, Any]:
    return svc.remove(actor, project, expected_version, idempotency_key=idempotency_key)


@router.get("/projects/{project}/roles")
def list_roles(
    project: str, actor: str = Depends(current_actor), svc: RoleService = Depends(get_role_service)
) -> list[dict[str, Any]]:
    return svc.list_roles(actor, project)


@router.put("/projects/{project}/roles/{role}")
def define_role(
    project: str,
    role: str,
    body: DefineRoleRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: RoleService = Depends(get_role_service),
) -> dict[str, Any]:
    return svc.define(
        actor,
        project,
        role,
        body.instructions,
        body.manage,
        body.expected_version,
        idempotency_key=idempotency_key,
    )


@router.get("/participants")
def list_participants(
    project: str,
    include_retired: bool = False,
    actor: str = Depends(current_actor),
    svc: ParticipantService = Depends(get_participant_service),
) -> list[dict[str, Any]]:
    return svc.list_participants(actor, project, include_retired)


@router.post("/participants", status_code=status.HTTP_201_CREATED)
def create_participant(
    body: CreateParticipantRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: NodeService = Depends(get_node_service),
) -> dict[str, Any]:
    node = svc.create_participant(
        actor,
        body.project,
        body.name,
        body.role,
        body.provider,
        idempotency_key,
        kind=body.kind,
    )
    return node.to_dict()


@router.delete("/participants/{project}/{name}")
def remove_participant(
    project: str,
    name: str,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    expected_version: int | None = Query(default=None, ge=0),
    actor: str = Depends(current_actor),
    svc: ParticipantService = Depends(get_participant_service),
) -> dict[str, Any]:
    return svc.remove(
        actor,
        f"{project}/{name}",
        idempotency_key=idempotency_key,
        expected_version=expected_version,
    )


@router.get("/messages/{message_id}/status")
def message_status(
    message_id: str,
    actor: str = Depends(current_actor),
    svc: MessageService = Depends(get_message_service),
) -> dict[str, Any]:
    return svc.message_status(actor, message_id)
