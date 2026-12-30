"""Tests for configuration schemas (H0.02, A0.3)."""

import shutil
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from trishul_agent_hub.config.enums import Effort, GateType, QuotaWindow, ResourceKind, RiskTier, RoleOutput
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.config.schemas import (
    ArtifactGate,
    CheckGate,
    GatesFile,
    GitHubConfig,
    ModelConfig,
    PoolsFile,
    ProfileFile,
    ProfileTarget,
    ProjectFile,
    ProviderConfig,
    ProvidersFile,
    QuotaConfig,
    ResourceConfig,
    ResourcesFile,
    ReviewGate,
    ReviewRulesConfig,
    RiskTierDef,
    RoleConfig,
    RolesFile,
    RoutingFile,
    TaskKindRouting,
)
from trishul_agent_hub.errors import ConfigError


def test_extra_keys_rejected() -> None:
    """A0.3: Unknown keys anywhere are rejected (extra='forbid')."""
    # ProjectFile
    with pytest.raises(ValidationError, match="extra"):
        ProjectFile(
            name="test-project",
            catalog_version=2,
            repo_path="/path/to/repo",
            base_branch="main",
            worktree_root="/path/to/worktrees",
            risk_tiers=[RiskTierDef(tier=RiskTier.TIER1, description="desc")],
            unknown_key="not_allowed",  # type: ignore[call-arg]
        )

    # GitHubConfig
    with pytest.raises(ValidationError, match="extra"):
        GitHubConfig(repo="owner/repo", bridge_enabled=True, extra_field="bad")  # type: ignore[call-arg]

    # ProvidersFile / ProviderConfig
    with pytest.raises(ValidationError, match="extra"):
        ProviderConfig(
            adapter="test_adapter",
            concurrency=1,
            quota=QuotaConfig(window=QuotaWindow.DAILY, weekly_cap=100),
            models={"m": ModelConfig(id="m1", efforts=[Effort.HIGH])},
            bogus="extra",  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError, match="extra"):
        ProvidersFile(
            providers={},
            bogus="extra",  # type: ignore[call-arg]
        )

    # ModelConfig
    with pytest.raises(ValidationError, match="extra"):
        ModelConfig(id="m1", efforts=[Effort.HIGH], invalid=True)  # type: ignore[call-arg]

    # QuotaConfig
    with pytest.raises(ValidationError, match="extra"):
        QuotaConfig(window=QuotaWindow.DAILY, weekly_cap=100, unknown="field")  # type: ignore[call-arg]

    # RolesFile / RoleConfig
    with pytest.raises(ValidationError, match="extra"):
        RoleConfig(
            task_kinds=["implement"],
            paths_allow=["docs/**"],
            paths_deny=[],
            tools=["git"],
            card="cards/test.md",
            output=RoleOutput.REPORT,
            pool="architect",
            unexpected=123,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError, match="extra"):
        RolesFile(roles={}, extra_key="nope")  # type: ignore[call-arg]

    # ProfileTarget / ProfileFile / PoolsFile (v2: flat profiles, pools of profile names)
    with pytest.raises(ValidationError, match="extra"):
        ProfileTarget(provider="p", model="m", effort=Effort.LOW, extra=1)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        ProfileFile(profiles={}, extra_field="nope")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        PoolsFile(pools={}, extra_field="nope")  # type: ignore[call-arg]

    # GatesFile / GateSpec
    with pytest.raises(ValidationError, match="extra"):
        ReviewGate(type=GateType.REVIEW, count=1, cross_provider=True, extra_field=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        CheckGate(type=GateType.CHECK, name="fast_compile", extra_field=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        GatesFile(gates={}, extra_field=True)  # type: ignore[call-arg]

    # ResourcesFile / ResourceConfig
    with pytest.raises(ValidationError, match="extra"):
        ResourceConfig(kind=ResourceKind.EXCLUSIVE, ttl_seconds=300, invalid=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        ResourcesFile(resources={}, invalid=True)  # type: ignore[call-arg]

    # RoutingFile / TaskKindRouting / ReviewRulesConfig
    with pytest.raises(ValidationError, match="extra"):
        TaskKindRouting(
            portable={"tier1": True},
            gate_set={"tier1": "tier1_gates"},
            extra=True,  # type: ignore[call-arg]
        )

    with pytest.raises(ValidationError, match="extra"):
        ReviewRulesConfig(cross_provider_required=["tier1"], extra=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="extra"):
        RoutingFile(
            task_kinds={},
            review_rules=ReviewRulesConfig(cross_provider_required=[]),
            extra=True,  # type: ignore[call-arg]
        )


def test_load_project_rejects_unknown_yaml_key(tmp_path: Path) -> None:
    """A0.3: load_project rejects unknown YAML keys across files."""
    example_path = Path(__file__).parents[2] / "examples" / "trishul"
    project_copy = tmp_path / "unknown_key_proj"
    shutil.copytree(example_path, project_copy)

    # Inject unknown key into project.yaml
    proj_yaml = project_copy / "project.yaml"
    with open(proj_yaml, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data["unexpected_top_level_field"] = "malicious"
    with open(proj_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert any(i.file == "project.yaml" and "unexpected_top_level_field" in i.location for i in issues)


def test_models_are_frozen() -> None:
    """Models must be immutable (frozen=True)."""
    proj = ProjectFile(
        name="test-project",
        catalog_version=2,
        repo_path="/path",
        base_branch="main",
        worktree_root="/worktrees",
        risk_tiers=[RiskTierDef(tier=RiskTier.TIER1, description="d")],
    )
    with pytest.raises(ValidationError):
        proj.name = "changed"

    role = RoleConfig(
        task_kinds=["implement"],
        paths_allow=["docs/**"],
        paths_deny=[],
        tools=["git"],
        card="cards/test.md",
        output=RoleOutput.REPORT,
        pool="architect",
    )
    with pytest.raises(ValidationError):
        role.output = RoleOutput.REVIEW


def test_duplicate_risk_tiers_rejected() -> None:
    """Duplicate risk tiers in project.yaml risk_tiers are rejected."""
    with pytest.raises(ValidationError, match="Duplicate risk tier 'tier1'"):
        ProjectFile(
            name="test-project",
            catalog_version=2,
            repo_path="/path",
            base_branch="main",
            worktree_root="/worktrees",
            risk_tiers=[
                RiskTierDef(tier=RiskTier.TIER1, description="first"),
                RiskTierDef(tier=RiskTier.TIER1, description="duplicate"),
            ],
        )


def test_project_name_slug_validation() -> None:
    """Project name must be a slug: [a-z0-9-]+."""
    p1 = ProjectFile(
        name="valid-slug-123",
        catalog_version=2,
        repo_path="/path",
        base_branch="main",
        worktree_root="/worktrees",
        risk_tiers=[RiskTierDef(tier=RiskTier.TIER1, description="d")],
    )
    assert p1.name == "valid-slug-123"

    invalid_names = [
        "InvalidSlug",
        "invalid slug",
        "invalid_slug",
        "-starts-with-dash",
        "ends-with-dash-",
        "",
    ]
    for bad_name in invalid_names:
        with pytest.raises(ValidationError):
            ProjectFile(
                name=bad_name,
                catalog_version=2,
                repo_path="/path",
                base_branch="main",
                worktree_root="/worktrees",
                risk_tiers=[RiskTierDef(tier=RiskTier.TIER1, description="d")],
            )


def test_concurrency_ge_1() -> None:
    """Provider concurrency must be >= 1."""
    with pytest.raises(ValidationError):
        ProviderConfig(
            adapter="test",
            concurrency=0,
            quota=QuotaConfig(window=QuotaWindow.DAILY, weekly_cap=100),
            models={"m": ModelConfig(id="m1", efforts=[Effort.LOW])},
        )


def test_ttl_seconds_gt_0() -> None:
    """Resource ttl_seconds must be > 0."""
    with pytest.raises(ValidationError):
        ResourceConfig(kind=ResourceKind.EXCLUSIVE, ttl_seconds=0)

    with pytest.raises(ValidationError):
        ResourceConfig(kind=ResourceKind.EXCLUSIVE, ttl_seconds=-10)


def test_non_empty_lists() -> None:
    """task_kinds and model efforts must be non-empty."""
    with pytest.raises(ValidationError):
        RoleConfig(
            task_kinds=[],
            paths_allow=[],
            paths_deny=[],
            tools=[],
            card="cards/test.md",
            output=RoleOutput.REPORT,
        )

    with pytest.raises(ValidationError):
        ModelConfig(id="m1", efforts=[])


def test_artifact_gate_kind_valid_slugs() -> None:
    """FU3 / R-H0-2: ArtifactGate kind allows valid slugs."""
    gate1 = ArtifactGate(kind="review_evidence")
    assert gate1.kind == "review_evidence"

    gate2 = ArtifactGate(kind="test_results")
    assert gate2.kind == "test_results"


def test_artifact_gate_kind_invalid_slugs() -> None:
    """FU3 / R-H0-2: ArtifactGate kind rejects invalid slugs and empty strings."""
    with pytest.raises(ValidationError):
        ArtifactGate(kind="Review-Evidence")

    with pytest.raises(ValidationError):
        ArtifactGate(kind="")

    with pytest.raises(ValidationError):
        ArtifactGate(kind="invalid slug")

    with pytest.raises(ValidationError):
        ArtifactGate(kind="invalid-slug")


def test_artifact_gate_kind_validation_in_gates_file(tmp_path: Path) -> None:
    """FU3 / R-H0-2: Invalid artifact kind in gates.yaml surfaces as ConfigError with issue."""
    example_path = Path(__file__).parents[2] / "examples" / "trishul"
    project_copy = tmp_path / "bad_artifact_kind_proj"
    shutil.copytree(example_path, project_copy)

    gates_yaml = project_copy / "gates.yaml"
    with open(gates_yaml, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    tier1 = data["gates"]["tier1_gates"]
    artifact_gate_idx = next(i for i, g in enumerate(tier1) if g.get("type") == "artifact")
    tier1[artifact_gate_idx]["kind"] = "Review-Evidence"

    with open(gates_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert len(issues) == 1
    assert issues[0].file == "gates.yaml"
    assert issues[0].location == f"gates.tier1_gates.{artifact_gate_idx}.artifact.kind"


def test_artifact_gate_empty_kind_in_gates_file(tmp_path: Path) -> None:
    """FU3 / R-H0-2: Empty artifact kind in gates.yaml surfaces as ConfigError."""
    example_path = Path(__file__).parents[2] / "examples" / "trishul"
    project_copy = tmp_path / "empty_artifact_kind_proj"
    shutil.copytree(example_path, project_copy)

    gates_yaml = project_copy / "gates.yaml"
    with open(gates_yaml, encoding="utf-8") as f:
        data = yaml.safe_load(f)

    tier1 = data["gates"]["tier1_gates"]
    artifact_gate_idx = next(i for i, g in enumerate(tier1) if g.get("type") == "artifact")
    tier1[artifact_gate_idx]["kind"] = ""

    with open(gates_yaml, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert len(issues) == 1
    assert issues[0].file == "gates.yaml"
    assert issues[0].location == f"gates.tier1_gates.{artifact_gate_idx}.artifact.kind"
