"""REST routes for agents, sessions, provider status and task routing (PLAN_V2 section 5.3)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel, ConfigDict

from trishul_agent_hub.api.dependencies import (
    current_actor,
    get_agent_service,
    get_provider_service,
    get_routing_service,
)
from trishul_agent_hub.domain.agents import AgentService
from trishul_agent_hub.domain.providers import ProviderService
from trishul_agent_hub.domain.routing import RoutingService

router = APIRouter(tags=["agents"])


class CreateAgentRequest(BaseModel):
    identity: str
    role: str
    profile: str
    mode: str
    runner: str | None = None
    workdir: str | None = None


class BindAgentRequest(BaseModel):
    identity: str
    profile: str
    mode: str
    runner: str | None = None
    workdir: str | None = None
    role: str | None = None


class AddParticipantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project: str
    name: str
    role: str
    profile: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    runner: str
    workdir: str
    approval: str = "workspace"
    max_turn_minutes: int = 30
    session_policy: str = "fresh"


class UpdateAgentRequest(BaseModel):
    expected_version: int
    role: str | None = None
    profile: str | None = None
    mode: str | None = None
    runner: str | None = None
    workdir: str | None = None


class VersionedRequest(BaseModel):
    expected_version: int


class SetProviderRequest(BaseModel):
    state: str
    reason: str = ""
    until: str | None = None
    expected_version: int


class RouteTaskRequest(BaseModel):
    role: str
    expected_version: int


@router.post("/agents", status_code=status.HTTP_201_CREATED)
def create_agent(
    body: CreateAgentRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.create(
        actor,
        body.identity,
        body.role,
        body.profile,
        body.mode,
        body.runner,
        body.workdir,
        idempotency_key=idempotency_key,
    )


@router.post("/agents/bind", status_code=status.HTTP_201_CREATED)
def bind_agent(
    body: BindAgentRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.bind(
        actor,
        body.identity,
        body.profile,
        body.mode,
        body.runner,
        body.workdir,
        body.role,
        idempotency_key=idempotency_key,
    )


@router.post("/participants/headless", status_code=status.HTTP_201_CREATED)
def add_participant(
    body: AddParticipantRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.add_participant(
        actor,
        body.project,
        body.name,
        body.role,
        body.profile,
        body.runner,
        body.workdir,
        body.approval,
        body.max_turn_minutes,
        body.session_policy,
        provider=body.provider,
        model=body.model,
        effort=body.effort,
        idempotency_key=idempotency_key,
    )


@router.get("/agents")
def list_agents(
    role: str | None = None,
    provider: str | None = None,
    agent_status: str | None = None,
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> list[dict[str, Any]]:
    return svc.list_agents(actor, role, provider, agent_status)


@router.get("/agents/{identity}")
def get_agent(
    identity: str,
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.get(actor, identity)


@router.patch("/agents/{identity}")
def update_agent(
    identity: str,
    body: UpdateAgentRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.update(
        actor,
        identity,
        body.expected_version,
        role=body.role,
        profile=body.profile,
        mode=body.mode,
        runner=body.runner,
        workdir=body.workdir,
        idempotency_key=idempotency_key,
    )


@router.post("/agents/{identity}/pause")
def pause_agent(
    identity: str,
    body: VersionedRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.pause(actor, identity, body.expected_version, idempotency_key=idempotency_key)


@router.post("/agents/{identity}/resume")
def resume_agent(
    identity: str,
    body: VersionedRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.resume(actor, identity, body.expected_version, idempotency_key=idempotency_key)


@router.post("/agents/{identity}/retire")
def retire_agent(
    identity: str,
    body: VersionedRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.retire(actor, identity, body.expected_version, idempotency_key=idempotency_key)


@router.get("/sessions")
def list_sessions(
    agent: str | None = None,
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> list[dict[str, Any]]:
    return svc.list_sessions(actor, agent)


@router.post("/sessions/{session_id}/archive")
def archive_session(
    session_id: str,
    body: VersionedRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: AgentService = Depends(get_agent_service),
) -> dict[str, Any]:
    return svc.archive_session(actor, session_id, body.expected_version, idempotency_key=idempotency_key)


@router.get("/providers")
def provider_status(
    actor: str = Depends(current_actor),
    svc: ProviderService = Depends(get_provider_service),
) -> list[dict[str, Any]]:
    return svc.status(actor)


@router.put("/providers/{provider}")
def set_provider(
    provider: str,
    body: SetProviderRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: ProviderService = Depends(get_provider_service),
) -> dict[str, Any]:
    return svc.set(
        actor,
        provider,
        body.state,
        body.until,
        body.reason,
        body.expected_version,
        idempotency_key=idempotency_key,
    )


@router.post("/tasks/{task_id}/route")
def route_task(
    task_id: str,
    body: RouteTaskRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: RoutingService = Depends(get_routing_service),
) -> dict[str, Any]:
    return svc.route(actor, task_id, body.role, body.expected_version, idempotency_key=idempotency_key)
