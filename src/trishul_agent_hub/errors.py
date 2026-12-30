"""Typed errors for Trishul Agent Hub."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ConfigIssue:
    """An issue identified during configuration loading or validation."""

    file: str
    location: str
    message: str

    def format(self) -> str:
        """Format issue as file:location: message."""
        return f"{self.file}:{self.location}: {self.message}"


class ConfigError(Exception):
    """Raised when one or more configuration issues are detected."""

    def __init__(self, issues: list[ConfigIssue]) -> None:
        self.issues = issues
        summary = "; ".join(issue.format() for issue in issues)
        super().__init__(f"Configuration errors ({len(issues)} issues): {summary}")


class SettingsError(Exception):
    """Raised when process settings are invalid or unsafe."""


class ClaimKeyError(Exception):
    """Raised when the hub's claim key file is unusable (wrong length)."""


class NestedTransactionError(Exception):
    """Raised when a write transaction is opened inside one in the same thread."""


class StoreClosedError(Exception):
    """Raised when a closed store, or a transaction handle after its block, is used."""


class MigrationError(Exception):
    """Base class for migration discovery, integrity and application failures."""


class MigrationIntegrityError(MigrationError):
    """Raised when an applied migration's recorded SHA-256 differs from its file."""


class SchemaTooNewError(MigrationError):
    """Raised when the database holds a migration version the code has no file for."""


class MigrationDiscoveryError(MigrationError):
    """Raised when migration files are malformed, duplicated or have gaps."""


class MigrationFailedError(MigrationError):
    """Raised when applying a migration fails; that migration was rolled back."""


class DomainError(Exception):
    """Base class for domain rule violations; ``code`` is the stable snake_case error code."""

    code = "domain_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class NotFound(DomainError):
    """Raised when a referenced entity does not exist."""

    code = "not_found"

    def __init__(self, entity: str, entity_id: str) -> None:
        super().__init__(f"{entity} {entity_id!r} not found")
        self.entity = entity
        self.entity_id = entity_id


class DomainValidationError(DomainError):
    """Raised when a request is malformed or violates a field rule."""

    code = "validation_error"


class VersionConflict(DomainError):
    """Raised when ``expected_version`` differs from the stored version."""

    code = "version_conflict"

    def __init__(self, entity: str, entity_id: str, expected: int, actual: int) -> None:
        super().__init__(f"{entity} {entity_id!r} is at version {actual}, expected {expected}")
        self.entity = entity
        self.entity_id = entity_id
        self.expected = expected
        self.actual = actual


class IllegalTransition(DomainError):
    """Raised when a status change is not in the task state machine."""

    code = "illegal_transition"

    def __init__(self, from_status: str, to_status: str) -> None:
        super().__init__(f"illegal transition {from_status} -> {to_status}")
        self.from_status = from_status
        self.to_status = to_status


class GuardFailed(DomainError):
    """Raised when a legal transition's guard is not satisfied."""

    code = "guard_failed"

    def __init__(self, guard: str, message: str) -> None:
        super().__init__(message)
        self.guard = guard


class DependencyNotAccepted(GuardFailed):
    """Raised when a task leaves ``DRAFT`` while a prerequisite is not ``ACCEPTED``."""

    code = "dependency_not_accepted"

    def __init__(self, unaccepted: tuple[str, ...]) -> None:
        super().__init__("dependencies_accepted", f"prerequisites not accepted: {', '.join(unaccepted)}")
        self.unaccepted = unaccepted


class DependencyCycle(DomainError):
    """Raised when a new dependency edge would close a cycle; ``path`` shows the cycle."""

    code = "dependency_cycle"

    def __init__(self, path: tuple[str, ...]) -> None:
        super().__init__(f"dependency cycle: {' -> '.join(path)}")
        self.path = path


class IdempotencyConflict(DomainError):
    """Raised when an idempotency key is reused with a different request."""

    code = "idempotency_conflict"

    def __init__(self, operation: str, key: str) -> None:
        super().__init__(f"idempotency key {key!r} for {operation!r} was used with a different request")
        self.operation = operation
        self.key = key


class AttemptLimitReached(DomainError):
    """Raised when a new attempt would exceed the task's failed-attempt limit."""

    code = "attempt_limit_reached"

    def __init__(self, task_id: str, failed: int, limit: int, escalation_id: str | None = None) -> None:
        super().__init__(f"task {task_id!r} has {failed} failed attempts (limit {limit})")
        self.task_id = task_id
        self.failed = failed
        self.limit = limit
        self.escalation_id = escalation_id


class IllegalState(DomainError):
    """Raised when a task is not in the status an operation requires."""

    code = "illegal_state"

    def __init__(self, task_id: str, status: str, required: str) -> None:
        super().__init__(f"task {task_id!r} is {status}, this operation requires {required}")
        self.task_id = task_id
        self.status = status
        self.required = required


class StaleRevision(DomainError):
    """Raised when an operation names a revision that is not the task's latest candidate."""

    code = "stale_revision"

    def __init__(self, task_id: str, revision: str, latest: str | None) -> None:
        super().__init__(
            f"revision {revision!r} is not the latest candidate of task {task_id!r} ({latest!r})"
        )
        self.task_id = task_id
        self.revision = revision
        self.latest = latest


class GateNotSatisfied(DomainError):
    """Raised when the acceptance gate is not met; ``details`` carries the reason code."""

    code = "gate_not_satisfied"

    def __init__(self, reason: str, message: str, details: dict[str, object]) -> None:
        super().__init__(message)
        self.details = {"reason": reason, **details}


class StaleClaim(DomainError):
    """Raised when a delivery claim token is not the delivery's current claim."""

    code = "stale_claim"

    def __init__(self, delivery_id: str) -> None:
        super().__init__(f"delivery {delivery_id!r} is not claimed with that token")
        self.delivery_id = delivery_id


class ArtifactError(DomainError):
    """Base class for artifact store errors."""


class ArtifactCorrupt(ArtifactError):
    """Raised when an artifact file is missing, size-mismatched or hash-mismatched."""

    code = "artifact_corrupt"

    def __init__(self, artifact_id: str, message: str = "artifact file is corrupt") -> None:
        super().__init__(f"artifact {artifact_id!r} is corrupt: {message}")
        self.artifact_id = artifact_id


class ArtifactTooLarge(ArtifactError):
    """Raised when an artifact exceeds max_artifact_bytes."""

    code = "artifact_too_large"

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"artifact size {size} exceeds limit of {limit} bytes")
        self.size = size
        self.limit = limit


class Unauthenticated(DomainError):
    """Raised when a credential is missing, unknown or revoked."""

    code = "unauthenticated"


class Forbidden(DomainError):
    """Raised when the permission matrix denies an operation to the acting node."""

    code = "forbidden"

    def __init__(self, operation: str, reason: str) -> None:
        super().__init__(f"{operation} is not permitted: {reason}")
        self.operation = operation
        self.reason = reason


class CatalogVersionConflict(VersionConflict):
    """An apply whose ``expected_sha256`` is not the live catalog's (``version_conflict``)."""

    def __init__(self, expected_sha256: str, live_version: int, live_sha256: str) -> None:
        super().__init__("catalog", str(live_version), 0, live_version)
        self.message = (
            f"catalog version {live_version} has sha256 {live_sha256}, expected {expected_sha256}; "
            "re-read the catalog and resubmit"
        )
        self.expected_sha256 = expected_sha256
        self.live_sha256 = live_sha256


class CatalogInvalid(DomainValidationError):
    """A replacement catalog failed validation; ``issues`` locates every error."""

    code = "validation_error"

    def __init__(self, issues: list[ConfigIssue]) -> None:
        summary = "; ".join(issue.format() for issue in issues)
        super().__init__(f"catalog is invalid ({len(issues)} issues): {summary}")
        self.issues = issues


class CatalogTooLarge(DomainValidationError):
    """The files of one catalog replacement exceed the size limit (R-P6a-3)."""

    code = "catalog_too_large"

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"catalog files total {size} bytes; the limit is {limit} bytes")


class CatalogInUse(DomainError):
    """A removal or narrowing would break a role, pool or profile that is held (``catalog_in_use``)."""

    code = "catalog_in_use"

    def __init__(self, reason: str, holders: list[str]) -> None:
        super().__init__(f"catalog change refused: {reason}")
        self.reason = reason
        self.holders = holders


class OwnerApprovalRequired(DomainError):
    """A non-owner apply touched an owner-only field; an escalation to the owner was raised."""

    code = "owner_approval_required"

    def __init__(self, fields: list[str], escalation_id: str | None) -> None:
        super().__init__(f"owner approval is required for: {', '.join(fields)}")
        self.fields = fields
        self.escalation_id = escalation_id


class DetailedError(DomainError):
    """A domain error that carries its own ``details`` object and HTTP status (agents, runs, routing)."""

    http_status = 409

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = details or {}


class ProviderChangeForbidden(DetailedError):
    """An agent update names a profile on another provider than the agent's node."""

    code = "provider_change_forbidden"


class WorkdirInvalid(DetailedError):
    """A workdir is not an absolute path under one of the runner's roots."""

    code = "workdir_invalid"
    http_status = 422


class WorkdirInUse(DetailedError):
    """Another non-retired agent already uses this workdir on the same runner."""

    code = "workdir_in_use"


class NoEligibleAgent(DetailedError):
    """Routing found no candidate; ``details['reasons']`` explains every dropped agent."""

    code = "no_eligible_agent"


class UnknownTaskKind(DetailedError):
    """The task's kind has no entry in the catalog's routing table."""

    code = "unknown_task_kind"
    http_status = 422


class RunRefused(DetailedError):
    """A run may not start now; ``code`` is one of the PLAN_V2 section 5.5 refusal codes."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, details)
        self.code = code


class RecipientNotAddressable(DetailedError):
    """An address names no active participant (unknown, retired, or a software node)."""

    code = "recipient_not_addressable"
    http_status = 404


class ReplyToNotYours(DetailedError):
    """``reply_to`` names a message that was not delivered to the caller (or does not exist)."""

    code = "reply_to_not_yours"
    http_status = 403


class ProjectNameTaken(DetailedError):
    """A second root asks for a project name another root already holds."""

    code = "project_name_taken"


class ProjectRootTaken(DetailedError):
    """A project update names a root another project already holds."""

    code = "project_root_taken"


class ProjectInUse(DetailedError):
    """A project cannot be retired while it has live participants or open tasks; ``details`` lists them."""

    code = "project_in_use"


class ProjectNotRegistered(DetailedError):
    """A directory belongs to no registered project (register it first)."""

    code = "project_not_registered"
    http_status = 404


class RoleUnknown(DetailedError):
    """A project has no role of this name."""

    code = "role_unknown"
    http_status = 404


class RoleMismatch(DetailedError):
    """A participant that already exists has another role than the join asked for."""

    code = "role_mismatch"


class ParticipantIsHeadless(DetailedError):
    """A headless participant is run by the runner; a chat cannot join as it."""

    code = "participant_is_headless"


class ParticipantInUse(DetailedError):
    """The participant has an open binding (use ``replace`` to take it over)."""

    code = "participant_in_use"


class SessionEnded(DetailedError):
    """The session handle names a binding that has ended (left, replaced or ended by the owner)."""

    code = "session_ended"
    http_status = 403


class SessionInvalid(DetailedError):
    """The session handle is malformed, forged, or belongs to another app credential."""

    code = "session_invalid"
    http_status = 403


class NotJoined(DetailedError):
    """A call with an app credential needs a session; the chat has not joined yet."""

    code = "not_joined"
    http_status = 403


class SessionNotApplicable(DetailedError):
    """``session`` was passed with a node or run token, which already names its participant."""

    code = "session_not_applicable"
    http_status = 422


class NotSender(Forbidden):
    """``message_status`` is for the sender of the message only."""

    code = "not_sender"
