"""Tool error text equals the REST error body for every domain error class."""

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from trishul_agent_hub.api.errors import register_error_handlers
from trishul_agent_hub.errors import (
    ArtifactCorrupt,
    ArtifactTooLarge,
    AttemptLimitReached,
    DependencyCycle,
    DependencyNotAccepted,
    DomainError,
    DomainValidationError,
    Forbidden,
    GateNotSatisfied,
    GuardFailed,
    IdempotencyConflict,
    IllegalState,
    IllegalTransition,
    NotFound,
    StaleClaim,
    StaleRevision,
    Unauthenticated,
    VersionConflict,
)
from trishul_agent_hub.mcp.errors import error_result

ERRORS: list[DomainError] = [
    NotFound("task", "t1"),
    VersionConflict("task", "t1", 1, 2),
    IllegalTransition("DRAFT", "ACCEPTED"),
    DependencyNotAccepted(("a", "b")),
    GuardFailed("g", "guard failed"),
    DependencyCycle(("a", "b", "a")),
    IdempotencyConflict("op", "k"),
    AttemptLimitReached("t1", 2, 2, "esc1"),
    StaleClaim("d1"),
    DomainValidationError("bad"),
    ArtifactTooLarge(10, 5),
    ArtifactCorrupt("a1"),
    Unauthenticated("no"),
    Forbidden("task.accept", "nope"),
    StaleRevision("t1", "rev1", "rev2"),
    StaleRevision("t1", "rev1", None),
    IllegalState("t1", "RUNNING", "AWAITING_REVIEW"),
    GateNotSatisfied("no_approval", "no approval at rev1", {"revision": "rev1"}),
    DomainError("generic"),
]


def test_error_text_matches_rest_body() -> None:
    app = FastAPI()
    register_error_handlers(app)
    current: list[DomainError] = []

    @app.get("/boom")
    def boom() -> None:
        raise current[0]

    client = TestClient(app)
    for exc in ERRORS:
        current[:] = [exc]
        rest = client.get("/boom").json()
        result = error_result(exc)
        assert result.is_error is True
        (content,) = result.content
        assert json.loads(content.text) == rest, type(exc).__name__
