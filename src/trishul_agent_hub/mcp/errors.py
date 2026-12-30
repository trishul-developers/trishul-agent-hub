"""Domain errors as MCP tool errors: the text is the REST error body (H1.09 / H2.09)."""

import json
from typing import Any

from mcp_types import CallToolResult, TextContent

from trishul_agent_hub.errors import (
    ArtifactCorrupt,
    ArtifactTooLarge,
    AttemptLimitReached,
    CatalogInUse,
    CatalogInvalid,
    DependencyCycle,
    DependencyNotAccepted,
    DetailedError,
    DomainError,
    Forbidden,
    GateNotSatisfied,
    GuardFailed,
    IdempotencyConflict,
    IllegalState,
    IllegalTransition,
    NotFound,
    OwnerApprovalRequired,
    StaleClaim,
    StaleRevision,
    VersionConflict,
)


def _details(exc: DomainError) -> dict[str, Any]:
    """The ``details`` object the REST layer returns for ``exc``."""
    if isinstance(exc, NotFound):
        return {"entity": exc.entity, "entity_id": exc.entity_id}
    if isinstance(exc, VersionConflict):
        return {
            "entity": exc.entity,
            "entity_id": exc.entity_id,
            "expected": exc.expected,
            "actual": exc.actual,
        }
    if isinstance(exc, IllegalTransition):
        return {"from_status": exc.from_status, "to_status": exc.to_status}
    if isinstance(exc, DependencyNotAccepted):
        return {"guard": exc.guard, "unaccepted": list(exc.unaccepted)}
    if isinstance(exc, GuardFailed):
        return {"guard": exc.guard}
    if isinstance(exc, DependencyCycle):
        return {"path": list(exc.path)}
    if isinstance(exc, IdempotencyConflict):
        return {"operation": exc.operation, "key": exc.key}
    if isinstance(exc, AttemptLimitReached):
        return {
            "task_id": exc.task_id,
            "failed": exc.failed,
            "limit": exc.limit,
            "escalation_id": exc.escalation_id,
        }
    if isinstance(exc, IllegalState):
        return {"task_id": exc.task_id, "status": exc.status, "required": exc.required}
    if isinstance(exc, StaleRevision):
        return {"task_id": exc.task_id, "revision": exc.revision, "latest_revision": exc.latest}
    if isinstance(exc, GateNotSatisfied):
        return exc.details
    if isinstance(exc, StaleClaim):
        return {"delivery_id": exc.delivery_id}
    if isinstance(exc, ArtifactTooLarge):
        return {"size": exc.size, "limit": exc.limit}
    if isinstance(exc, ArtifactCorrupt):
        return {"artifact_id": exc.artifact_id}
    if isinstance(exc, CatalogInvalid):
        return {
            "errors": [{"file": i.file, "location": i.location, "message": i.message} for i in exc.issues]
        }
    if isinstance(exc, CatalogInUse):
        return {"reason": exc.reason, "holders": exc.holders}
    if isinstance(exc, OwnerApprovalRequired):
        return {"fields": exc.fields, "escalation_id": exc.escalation_id}
    if isinstance(exc, Forbidden):
        return {"operation": exc.operation, "reason": exc.reason}
    if isinstance(exc, DetailedError):
        return exc.details
    return {}


def error_body(exc: DomainError) -> dict[str, Any]:
    """``{"error", "message", "details"}`` exactly as the REST layer renders ``exc``."""
    return {"error": exc.code, "message": exc.message, "details": _details(exc)}


def error_result(exc: DomainError) -> CallToolResult:
    """A tool error whose text is the REST error body."""
    return CallToolResult(content=[TextContent(text=json.dumps(error_body(exc)))], is_error=True)


def ok_result(value: Any) -> CallToolResult:
    """A successful tool result whose text is the JSON of ``value``."""
    return CallToolResult(content=[TextContent(text=json.dumps(value))])
