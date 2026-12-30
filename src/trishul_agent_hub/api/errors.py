"""Error handling and mapping for REST API (H1.09)."""

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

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
    DomainValidationError,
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
    Unauthenticated,
    VersionConflict,
)


def _error_response(code: str, message: str, details: dict[str, Any], status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": code, "message": message, "details": details},
    )


def register_error_handlers(app: FastAPI) -> None:
    """Register domain and validation error handlers on the FastAPI application."""

    @app.exception_handler(NotFound)
    async def not_found_handler(request: Request, exc: NotFound) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"entity": exc.entity, "entity_id": exc.entity_id},
            status.HTTP_404_NOT_FOUND,
        )

    @app.exception_handler(VersionConflict)
    async def version_conflict_handler(request: Request, exc: VersionConflict) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {
                "entity": exc.entity,
                "entity_id": exc.entity_id,
                "expected": exc.expected,
                "actual": exc.actual,
            },
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(IllegalTransition)
    async def illegal_transition_handler(request: Request, exc: IllegalTransition) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"from_status": exc.from_status, "to_status": exc.to_status},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(DependencyNotAccepted)
    async def dep_not_accepted_handler(request: Request, exc: DependencyNotAccepted) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"guard": exc.guard, "unaccepted": list(exc.unaccepted)},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(GuardFailed)
    async def guard_failed_handler(request: Request, exc: GuardFailed) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"guard": exc.guard},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(DependencyCycle)
    async def dep_cycle_handler(request: Request, exc: DependencyCycle) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"path": list(exc.path)},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(IdempotencyConflict)
    async def idempotency_conflict_handler(request: Request, exc: IdempotencyConflict) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"operation": exc.operation, "key": exc.key},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(AttemptLimitReached)
    async def attempt_limit_handler(request: Request, exc: AttemptLimitReached) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {
                "task_id": exc.task_id,
                "failed": exc.failed,
                "limit": exc.limit,
                "escalation_id": exc.escalation_id,
            },
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(StaleClaim)
    async def stale_claim_handler(request: Request, exc: StaleClaim) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"delivery_id": exc.delivery_id},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(IllegalState)
    async def illegal_state_handler(request: Request, exc: IllegalState) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"task_id": exc.task_id, "status": exc.status, "required": exc.required},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(StaleRevision)
    async def stale_revision_handler(request: Request, exc: StaleRevision) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"task_id": exc.task_id, "revision": exc.revision, "latest_revision": exc.latest},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(GateNotSatisfied)
    async def gate_not_satisfied_handler(request: Request, exc: GateNotSatisfied) -> JSONResponse:
        return _error_response(exc.code, exc.message, exc.details, status.HTTP_409_CONFLICT)

    @app.exception_handler(DomainValidationError)
    async def domain_validation_handler(request: Request, exc: DomainValidationError) -> JSONResponse:
        details: dict[str, Any] = {}
        if isinstance(exc, CatalogInvalid):
            details = {
                "errors": [{"file": i.file, "location": i.location, "message": i.message} for i in exc.issues]
            }
        return _error_response(
            exc.code,
            exc.message,
            details,
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )

    @app.exception_handler(CatalogInUse)
    async def catalog_in_use_handler(request: Request, exc: CatalogInUse) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"reason": exc.reason, "holders": exc.holders},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(OwnerApprovalRequired)
    async def owner_approval_handler(request: Request, exc: OwnerApprovalRequired) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"fields": exc.fields, "escalation_id": exc.escalation_id},
            status.HTTP_403_FORBIDDEN,
        )

    @app.exception_handler(ArtifactTooLarge)
    async def artifact_too_large_handler(request: Request, exc: ArtifactTooLarge) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"size": exc.size, "limit": exc.limit},
            status.HTTP_413_CONTENT_TOO_LARGE,
        )

    @app.exception_handler(ArtifactCorrupt)
    async def artifact_corrupt_handler(request: Request, exc: ArtifactCorrupt) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"artifact_id": exc.artifact_id},
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    @app.exception_handler(Unauthenticated)
    async def unauthenticated_handler(request: Request, exc: Unauthenticated) -> JSONResponse:
        response = _error_response(exc.code, exc.message, {}, status.HTTP_401_UNAUTHORIZED)
        response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.exception_handler(Forbidden)
    async def forbidden_handler(request: Request, exc: Forbidden) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {"operation": exc.operation, "reason": exc.reason},
            status.HTTP_403_FORBIDDEN,
        )

    @app.exception_handler(DetailedError)
    async def detailed_error_handler(request: Request, exc: DetailedError) -> JSONResponse:
        return _error_response(exc.code, exc.message, exc.details, exc.http_status)

    @app.exception_handler(DomainError)
    async def generic_domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        return _error_response(
            exc.code,
            exc.message,
            {},
            status.HTTP_409_CONFLICT,
        )

    @app.exception_handler(RequestValidationError)
    async def request_validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error_response(
            "validation_error",
            "request validation failed",
            {"errors": exc.errors()},
            status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
