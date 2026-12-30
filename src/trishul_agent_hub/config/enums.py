"""Enumerations for agent-hub configuration."""

from enum import StrEnum


class RiskTier(StrEnum):
    """Risk tier classifications."""

    TIER1 = "tier1"
    TIER2 = "tier2"
    TIER3 = "tier3"


class QuotaWindow(StrEnum):
    """Quota window types."""

    ROLLING_5H = "rolling_5h"
    DAILY = "daily"
    WEEKLY = "weekly"
    UNKNOWN = "unknown"


class Effort(StrEnum):
    """Agent effort levels."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class RoleOutput(StrEnum):
    """Expected output contract from a role."""

    CANDIDATE_WITH_EVIDENCE = "candidate_with_evidence"
    REVIEW = "review"
    REPORT = "report"
    NONE = "none"


class GateType(StrEnum):
    """Types of acceptance gates."""

    REVIEW = "review"
    CHECK = "check"
    ARTIFACT = "artifact"
    FINDING_CLEAR = "finding_clear"
    OWNER_APPROVAL = "owner_approval"


class ResourceKind(StrEnum):
    """Resource kind for exclusive locks."""

    EXCLUSIVE = "exclusive"


class FindingSeverity(StrEnum):
    """Review finding severity levels."""

    BLOCKING = "blocking"
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"
