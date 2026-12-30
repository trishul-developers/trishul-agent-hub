"""Pydantic v2 schemas for the catalog (catalog v2, PLAN_V2 section 4)."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from trishul_agent_hub.config.enums import (
    Effort,
    FindingSeverity,
    GateType,
    QuotaWindow,
    ResourceKind,
    RiskTier,
    RoleOutput,
)

CATALOG_VERSION = 2


class BaseFrozenModel(BaseModel):
    """Base model forbidding extra fields and enforcing immutability."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class RiskTierDef(BaseFrozenModel):
    """Definition of a risk tier."""

    tier: RiskTier
    description: str


class GitHubConfig(BaseFrozenModel):
    """Optional GitHub bridge configuration."""

    repo: str = Field(pattern=r"^[^/\s]+/[^/\s]+$")
    bridge_enabled: bool = False


class ProjectFile(BaseFrozenModel):
    """Schema for project.yaml."""

    catalog_version: Literal[2]
    name: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    repo_path: str
    base_branch: str
    worktree_root: str
    risk_tiers: list[RiskTierDef]
    github: GitHubConfig | None = None

    @field_validator("risk_tiers")
    @classmethod
    def validate_unique_risk_tiers(cls, v: list[RiskTierDef]) -> list[RiskTierDef]:
        """Ensure risk tiers are unique within the project definition."""
        seen: set[str] = set()
        for item in v:
            key = item.tier.value if hasattr(item.tier, "value") else str(item.tier)
            if key in seen:
                raise ValueError(f"Duplicate risk tier '{key}' in risk_tiers")
            seen.add(key)
        return v


class QuotaConfig(BaseFrozenModel):
    """Provider quota configuration."""

    window: QuotaWindow
    weekly_cap: int | Literal["unknown"]


class ModelConfig(BaseFrozenModel):
    """Provider model configuration."""

    id: str
    efforts: list[Effort] = Field(min_length=1)


class ProviderConfig(BaseFrozenModel):
    """Configuration for a single provider."""

    adapter: str
    concurrency: int = Field(ge=1)
    quota: QuotaConfig
    daily_runs: int = Field(default=40, ge=1)
    max_runs_per_agent_hour: int = Field(default=6, ge=1)
    # the longest single wait (seconds) an app session of this provider survives; None = no known limit
    safe_wait_seconds: int | None = Field(default=None, ge=1, le=3600)
    models: dict[str, ModelConfig]


class ProvidersFile(BaseFrozenModel):
    """Schema for providers.yaml."""

    providers: dict[str, ProviderConfig]


class ProfileTarget(BaseFrozenModel):
    """A provider, model and effort binding."""

    provider: str
    model: str
    effort: Effort


class ProfileFile(BaseFrozenModel):
    """Schema for profiles.yaml: name -> provider, model and effort (flat)."""

    profiles: dict[str, ProfileTarget]


class PoolsFile(BaseFrozenModel):
    """Schema for pools.yaml: name -> ordered profile names (priority 1, 2, 3 ...)."""

    pools: dict[str, list[str]]


class RoleConfig(BaseFrozenModel):
    """Configuration for a single role."""

    task_kinds: list[str] = Field(min_length=1)
    paths_allow: list[str]
    paths_deny: list[str]
    tools: list[str]
    leases: list[str] = Field(default_factory=list)
    card: str
    output: RoleOutput
    pool: str
    session: Literal["fresh", "per_task"] = "per_task"
    approval: Literal["read_only", "workspace", "full"] = "workspace"
    max_open_tasks: int = Field(default=1, ge=1)
    max_turn_minutes: int = Field(default=30, ge=1)
    orchestrator_may_manage: bool = False


class RolesFile(BaseFrozenModel):
    """Schema for roles.yaml."""

    roles: dict[str, RoleConfig]


class ReviewGate(BaseFrozenModel):
    """Gate requiring reviewer approvals."""

    type: Literal[GateType.REVIEW] = GateType.REVIEW
    count: int = Field(ge=1)
    cross_provider: bool
    role: str | None = None


class CheckGate(BaseFrozenModel):
    """Gate requiring an automated check or CI job to pass."""

    type: Literal[GateType.CHECK] = GateType.CHECK
    name: str


class ArtifactGate(BaseFrozenModel):
    """Gate requiring an artifact of a specific kind."""

    type: Literal[GateType.ARTIFACT] = GateType.ARTIFACT
    kind: str = Field(pattern=r"^[a-z0-9_]+$")


class FindingClearGate(BaseFrozenModel):
    """Gate requiring all findings of given severities to be resolved."""

    type: Literal[GateType.FINDING_CLEAR] = GateType.FINDING_CLEAR
    severities: list[FindingSeverity]


class OwnerApprovalGate(BaseFrozenModel):
    """Gate requiring explicit owner approval."""

    type: Literal[GateType.OWNER_APPROVAL] = GateType.OWNER_APPROVAL


GateSpec = Annotated[
    ReviewGate | CheckGate | ArtifactGate | FindingClearGate | OwnerApprovalGate,
    Field(discriminator="type"),
]


class GatesFile(BaseFrozenModel):
    """Schema for gates.yaml."""

    gates: dict[str, list[GateSpec]]


class ResourceConfig(BaseFrozenModel):
    """Configuration for a shared single-instance resource."""

    kind: ResourceKind = ResourceKind.EXCLUSIVE
    ttl_seconds: int = Field(gt=0)
    excludes: list[str] = Field(default_factory=list)


class ResourcesFile(BaseFrozenModel):
    """Schema for resources.yaml."""

    resources: dict[str, ResourceConfig]


class TaskKindRouting(BaseFrozenModel):
    """Routing rules for a single task kind."""

    portable: dict[str, bool]
    never_to: dict[str, list[str]] = Field(default_factory=dict)
    gate_set: dict[str, str]


class ReviewRulesConfig(BaseFrozenModel):
    """Global review routing rules."""

    cross_provider_required: list[str] = Field(default_factory=list)


class RoutingFile(BaseFrozenModel):
    """Schema for routing.yaml."""

    task_kinds: dict[str, TaskKindRouting]
    review_rules: ReviewRulesConfig


# The eight fixed catalog files, in the order the canonical body and exports use.
YAML_FILES: tuple[str, ...] = (
    "project.yaml",
    "providers.yaml",
    "pools.yaml",
    "profiles.yaml",
    "roles.yaml",
    "routing.yaml",
    "gates.yaml",
    "resources.yaml",
)


class ProjectConfig(BaseFrozenModel):
    """A validated catalog: the eight files as parsed models plus the role cards.

    ``cards`` maps ``cards/<name>`` to the card text. The whole object is what the
    catalog body stores (``trishul_agent_hub.config.catalog``), so it has no filesystem paths.
    """

    project: ProjectFile
    providers: ProvidersFile
    pools: PoolsFile
    profiles: ProfileFile
    roles: RolesFile
    gates: GatesFile
    resources: ResourcesFile
    routing: RoutingFile
    cards: dict[str, str]
