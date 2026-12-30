"""REST router for task operations (H1.09)."""

from typing import Any

from fastapi import APIRouter, Depends, Header, status
from pydantic import BaseModel

from trishul_agent_hub.api.dependencies import (
    current_actor,
    get_active_project,
    get_escalation_service,
    get_task_service,
)
from trishul_agent_hub.domain.tasks import TaskFields, TaskFilter, TaskService
from trishul_agent_hub.errors import AttemptLimitReached
from trishul_agent_hub.messaging.escalations import EscalationService

router = APIRouter(prefix="/tasks", tags=["tasks"])


class CreateTaskRequest(BaseModel):
    kind: str
    title: str
    objective: str
    acceptance: Any
    risk_tier: str
    priority: int = 100
    project_id: str | None = None
    parent_id: str | None = None
    base_revision: str | None = None
    branch: str | None = None
    worktree: str | None = None
    portable: bool = False
    attempt_limit: int = 2


class AddDependencyRequest(BaseModel):
    prerequisite_id: str
    expected_version: int


class TransitionTaskRequest(BaseModel):
    to: str
    expected_version: int
    reason: str | None = None


class SetParticipantsRequest(BaseModel):
    node_ids: list[str]
    expected_version: int


class AssignTaskRequest(BaseModel):
    owner_node: str
    owner_provider: str
    expected_version: int


class StartAttemptRequest(BaseModel):
    expected_version: int
    session_id: str | None = None


class SubmitCandidateRequest(BaseModel):
    revision: str
    expected_version: int


class FailAttemptRequest(BaseModel):
    reason: str
    expected_version: int


@router.post("", status_code=status.HTTP_201_CREATED)
def create_task(
    body: CreateTaskRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    active_project: str = Depends(get_active_project),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    project = body.project_id if body.project_id is not None else active_project
    fields = TaskFields(
        kind=body.kind,
        title=body.title,
        objective=body.objective,
        acceptance=body.acceptance,
        risk_tier=body.risk_tier,
        priority=body.priority,
        parent_id=body.parent_id,
        base_revision=body.base_revision,
        branch=body.branch,
        worktree=body.worktree,
        portable=body.portable,
        attempt_limit=body.attempt_limit,
    )
    task = svc.create_task(actor, project, fields, idempotency_key=idempotency_key)
    return task.to_dict()


@router.get("/{task_id}")
def get_task(
    task_id: str,
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    task = svc.get_task_for(actor, task_id)
    return task.to_dict()


@router.get("")
def list_tasks(
    status: str | None = None,
    owner: str | None = None,
    kind: str | None = None,
    project: str | None = None,
    ready_candidates: bool = False,
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> list[dict[str, Any]]:
    task_filter = TaskFilter(
        status=status,
        owner=owner,
        project=project,
        kind=kind,
        ready_candidates=ready_candidates,
    )
    tasks = svc.list_tasks_for(actor, task_filter)
    return [task.to_dict() for task in tasks]


@router.post("/{task_id}/dependencies")
def add_dependency(
    task_id: str,
    body: AddDependencyRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    task = svc.add_dependency(
        actor=actor,
        task_id=task_id,
        prerequisite_id=body.prerequisite_id,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
    )
    return task.to_dict()


@router.post("/{task_id}/participants")
def set_participants(
    task_id: str,
    body: SetParticipantsRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    task = svc.set_participants(
        actor=actor,
        task_id=task_id,
        node_ids=body.node_ids,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
    )
    return task.to_dict()


@router.post("/{task_id}/transition")
def transition_task(
    task_id: str,
    body: TransitionTaskRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    task = svc.transition(
        actor=actor,
        task_id=task_id,
        to=body.to,
        expected_version=body.expected_version,
        reason=body.reason,
        idempotency_key=idempotency_key,
    )
    return task.to_dict()


@router.post("/{task_id}/assign")
def assign_task(
    task_id: str,
    body: AssignTaskRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    task = svc.assign(
        actor=actor,
        task_id=task_id,
        owner_node=body.owner_node,
        owner_provider=body.owner_provider,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
    )
    return task.to_dict()


@router.post("/{task_id}/attempts")
def start_attempt(
    task_id: str,
    body: StartAttemptRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
    escalations: EscalationService = Depends(get_escalation_service),
) -> dict[str, Any]:
    try:
        res = svc.start_attempt(
            actor=actor,
            task_id=task_id,
            session_id=body.session_id,
            expected_version=body.expected_version,
            idempotency_key=idempotency_key,
        )
    except AttemptLimitReached as exc:
        # The failed operation has rolled back; the escalation is its own transaction (H2.08).
        escalation = escalations.raise_for_attempt_limit(actor, exc.task_id, exc.failed, exc.limit)
        raise AttemptLimitReached(exc.task_id, exc.failed, exc.limit, escalation.id) from exc
    return res.to_dict()


@router.post("/{task_id}/attempts/{attempt_id}/candidate")
def submit_candidate(
    task_id: str,
    attempt_id: str,
    body: SubmitCandidateRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    res = svc.submit_candidate(
        actor=actor,
        task_id=task_id,
        attempt_id=attempt_id,
        revision=body.revision,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
    )
    return res.to_dict()


@router.post("/{task_id}/attempts/{attempt_id}/fail")
def fail_attempt(
    task_id: str,
    attempt_id: str,
    body: FailAttemptRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    actor: str = Depends(current_actor),
    svc: TaskService = Depends(get_task_service),
) -> dict[str, Any]:
    res = svc.fail_attempt(
        actor=actor,
        task_id=task_id,
        attempt_id=attempt_id,
        reason=body.reason,
        expected_version=body.expected_version,
        idempotency_key=idempotency_key,
    )
    return res.to_dict()
