"""Runner-facing REST routes (PLAN_V2 section 5.5); runtime nodes only, enforced in the services."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import current_actor, get_run_service
from trishul_agent_hub.domain.runs import RunService

router = APIRouter(tags=["runner"])


class HelloRequest(BaseModel):
    path_flavor: str
    workdir_roots: list[str]


class StartRunRequest(BaseModel):
    agent: str
    token_seed: str


class StartedRequest(BaseModel):
    pid: int


class LimitReport(BaseModel):
    excerpt: str = ""
    reset_at: str | None = None


class FinishRequest(BaseModel):
    state: str
    exit_code: int | None = None
    provider_session_ref: str | None = None
    limit: LimitReport | None = None


@router.post("/runner/hello")
def hello(
    body: HelloRequest,
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> dict[str, Any]:
    return svc.hello(actor, body.path_flavor, body.workdir_roots)


@router.get("/runner/work")
def work(
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> dict[str, Any]:
    return svc.work(actor)


@router.post("/runs", status_code=status.HTTP_201_CREATED)
def start_run(
    body: StartRunRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> dict[str, Any]:
    return svc.start(actor, body.agent, body.token_seed, idempotency_key=idempotency_key)


@router.post("/runs/{run_id}/started")
def run_started(
    run_id: str,
    body: StartedRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> dict[str, Any]:
    return svc.started(actor, run_id, body.pid, idempotency_key=idempotency_key)


@router.post("/runs/{run_id}/finish")
def finish_run(
    run_id: str,
    body: FinishRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> dict[str, Any]:
    limit = None if body.limit is None else body.limit.model_dump()
    return svc.finish(
        actor,
        run_id,
        body.state,
        body.exit_code,
        body.provider_session_ref,
        limit,
        idempotency_key=idempotency_key,
    )


@router.get("/runs")
def list_runs(
    state: str | None = None,
    actor: str = Depends(current_actor),
    svc: RunService = Depends(get_run_service),
) -> list[dict[str, Any]]:
    states = [part for part in state.split(",") if part] if state else None
    return svc.list_runs(actor, states)
