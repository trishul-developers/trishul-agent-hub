"""Tests for configuration loader and cross-file validation (H0.03, A0.1, A0.2, A0.4)."""

import shutil
from pathlib import Path

import pytest
import yaml

from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.errors import ConfigError


@pytest.fixture
def trishul_example_path() -> Path:
    return Path(__file__).parents[2] / "examples" / "trishul"


def test_example_valid_and_hash_stable(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.1: examples/trishul validates and hash is stable across loads and key reordering."""
    config1 = load_project(trishul_example_path)
    hash1 = compute_config_hash(config1)

    config2 = load_project(trishul_example_path)
    hash2 = compute_config_hash(config2)

    assert hash1 == hash2
    assert isinstance(hash1, str)
    assert len(hash1) == 64  # SHA-256 hex string

    # Copy project and reorder keys at top and nested levels across multiple files
    reordered_dir = tmp_path / "reordered"
    shutil.copytree(trishul_example_path, reordered_dir)

    # Reorder project.yaml keys
    proj_path = reordered_dir / "project.yaml"
    with open(proj_path, encoding="utf-8") as f:
        proj_data = yaml.safe_load(f)
    proj_reordered = {k: proj_data[k] for k in reversed(list(proj_data.keys()))}
    with open(proj_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(proj_reordered, f, sort_keys=False)

    # Reorder providers.yaml nested keys (models map and provider fields)
    prov_path = reordered_dir / "providers.yaml"
    with open(prov_path, encoding="utf-8") as f:
        prov_data = yaml.safe_load(f)
    # Reverse models in claude provider
    claude_models = prov_data["providers"]["claude"]["models"]
    reversed_models = {k: claude_models[k] for k in reversed(list(claude_models.keys()))}
    prov_data["providers"]["claude"]["models"] = reversed_models
    with open(prov_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(prov_data, f, sort_keys=False)

    config_reordered = load_project(reordered_dir)
    hash_reordered = compute_config_hash(config_reordered)

    assert hash_reordered == hash1

    # Assert a changed configuration value changes the hash
    modified_dir = tmp_path / "modified"
    shutil.copytree(trishul_example_path, modified_dir)
    mod_proj = modified_dir / "project.yaml"
    with open(mod_proj, encoding="utf-8") as f:
        mod_data = yaml.safe_load(f)
    mod_data["base_branch"] = "develop"
    with open(mod_proj, "w", encoding="utf-8") as f:
        yaml.safe_dump(mod_data, f)

    config_mod = load_project(modified_dir)
    hash_mod = compute_config_hash(config_mod)

    assert hash_mod != hash1


def test_cross_rules_1_profile_role_exists(trishul_example_path: Path, tmp_path: Path) -> None:
    """Catalog v2 Rule 1: every pool member is a profile defined in profiles.yaml.

    (v1 keyed profiles by role; v2 keys them by name and roles reach them through pools.)
    """
    project_copy = tmp_path / "p1"
    shutil.copytree(trishul_example_path, project_copy)

    pools_file = project_copy / "pools.yaml"
    with open(pools_file, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data["pools"]["architect"].append("ghost-profile")
    with open(pools_file, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert len(issues) == 1
    assert issues[0].file == "pools.yaml"
    assert issues[0].location == "pools.architect[1]"
    assert "ghost-profile" in issues[0].message


def test_cross_rules_2_provider_model_effort(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2 Rule 2 (v2 layout): every profile's provider and model exist, effort is in the model's efforts."""
    # 2a. Unknown provider
    p2a = tmp_path / "p2a"
    shutil.copytree(trishul_example_path, p2a)
    with open(p2a / "profiles.yaml", encoding="utf-8") as f:
        d2a = yaml.safe_load(f)
    d2a["profiles"]["claude-opus-5.5-high"]["provider"] = "unknown_provider"
    with open(p2a / "profiles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d2a, f)
    with pytest.raises(ConfigError) as exc_2a:
        load_project(p2a)
    assert len(exc_2a.value.issues) == 1
    assert exc_2a.value.issues[0].file == "profiles.yaml"
    assert exc_2a.value.issues[0].location == "profiles.claude-opus-5.5-high.provider"

    # 2b. Unknown model
    p2b = tmp_path / "p2b"
    shutil.copytree(trishul_example_path, p2b)
    with open(p2b / "profiles.yaml", encoding="utf-8") as f:
        d2b = yaml.safe_load(f)
    d2b["profiles"]["claude-sonnet-5.5-medium"]["model"] = "unknown_model"
    with open(p2b / "profiles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d2b, f)
    with pytest.raises(ConfigError) as exc_2b:
        load_project(p2b)
    assert len(exc_2b.value.issues) == 1
    assert exc_2b.value.issues[0].file == "profiles.yaml"
    assert exc_2b.value.issues[0].location == "profiles.claude-sonnet-5.5-medium.model"

    # 2c. Unsupported effort (luna-6.1 only allows medium effort in trishul config)
    p2c = tmp_path / "p2c"
    shutil.copytree(trishul_example_path, p2c)
    with open(p2c / "profiles.yaml", encoding="utf-8") as f:
        d2c = yaml.safe_load(f)
    d2c["profiles"]["codex-luna-6.1-medium"]["effort"] = "high"
    with open(p2c / "profiles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d2c, f)
    with pytest.raises(ConfigError) as exc_2c:
        load_project(p2c)
    assert len(exc_2c.value.issues) == 1
    assert exc_2c.value.issues[0].file == "profiles.yaml"
    assert exc_2c.value.issues[0].location == "profiles.codex-luna-6.1-medium.effort"


def test_cross_rules_3_card_file_exists(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2 Rule 3: Every role card file exists relative to the project directory."""
    project_copy = tmp_path / "p3"
    shutil.copytree(trishul_example_path, project_copy)

    roles_file = project_copy / "roles.yaml"
    with open(roles_file, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data["roles"]["architect"]["card"] = "cards/non_existent.md"
    with open(roles_file, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert len(issues) == 1
    assert issues[0].file == "roles.yaml"
    assert issues[0].location == "roles.architect.card"
    assert "non_existent.md" in issues[0].message


def test_cross_rules_4_leases_and_symmetric_excludes(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2 Rule 4: Leases exist in resources; excludes exist and are symmetric."""
    # 4a. Unknown lease
    p4a = tmp_path / "p4a"
    shutil.copytree(trishul_example_path, p4a)
    with open(p4a / "roles.yaml", encoding="utf-8") as f:
        r_data = yaml.safe_load(f)
    r_data["roles"]["unity-operator"]["leases"] = ["non-existent-resource"]
    with open(p4a / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(r_data, f)
    with pytest.raises(ConfigError) as exc_4a:
        load_project(p4a)
    assert len(exc_4a.value.issues) == 1
    assert exc_4a.value.issues[0].file == "roles.yaml"
    assert exc_4a.value.issues[0].location == "roles.unity-operator.leases"

    # 4b. Asymmetric excludes
    p4b = tmp_path / "p4b"
    shutil.copytree(trishul_example_path, p4b)
    with open(p4b / "resources.yaml", encoding="utf-8") as f:
        res_data = yaml.safe_load(f)
    # Remove unity-editor from unity-batch excludes, making unity-editor's exclusion asymmetric
    res_data["resources"]["unity-batch"]["excludes"] = []
    with open(p4b / "resources.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(res_data, f)
    with pytest.raises(ConfigError) as exc_4b:
        load_project(p4b)
    assert len(exc_4b.value.issues) == 1
    assert exc_4b.value.issues[0].file == "resources.yaml"
    assert exc_4b.value.issues[0].location == "resources.unity-editor.excludes"
    assert "symmetric" in exc_4b.value.issues[0].message.lower()


def test_cross_rules_5_routing_providers_gate_sets_tiers(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2 Rule 5: Providers in never_to exist; gate_set references exist; tier keys within risk_tiers."""
    # 5a. Unknown provider in never_to
    p5a = tmp_path / "p5a"
    shutil.copytree(trishul_example_path, p5a)
    with open(p5a / "routing.yaml", encoding="utf-8") as f:
        d5a = yaml.safe_load(f)
    d5a["task_kinds"]["implement"]["never_to"]["tier1"] = ["unknown_provider"]
    with open(p5a / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5a, f)
    with pytest.raises(ConfigError) as exc_5a:
        load_project(p5a)
    assert len(exc_5a.value.issues) == 1
    assert exc_5a.value.issues[0].file == "routing.yaml"
    assert exc_5a.value.issues[0].location == "task_kinds.implement.never_to.tier1"
    assert "unknown_provider" in exc_5a.value.issues[0].message

    # 5b. Unknown gate_set
    p5b = tmp_path / "p5b"
    shutil.copytree(trishul_example_path, p5b)
    with open(p5b / "routing.yaml", encoding="utf-8") as f:
        d5b = yaml.safe_load(f)
    d5b["task_kinds"]["implement"]["gate_set"]["tier1"] = "non_existent_gate_set"
    with open(p5b / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5b, f)
    with pytest.raises(ConfigError) as exc_5b:
        load_project(p5b)
    assert len(exc_5b.value.issues) == 1
    assert exc_5b.value.issues[0].file == "routing.yaml"
    assert exc_5b.value.issues[0].location == "task_kinds.implement.gate_set.tier1"
    assert "non_existent_gate_set" in exc_5b.value.issues[0].message

    # 5c. Unknown tier key in portable
    p5c = tmp_path / "p5c"
    shutil.copytree(trishul_example_path, p5c)
    with open(p5c / "routing.yaml", encoding="utf-8") as f:
        d5c = yaml.safe_load(f)
    d5c["task_kinds"]["implement"]["portable"]["tier99"] = True
    with open(p5c / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5c, f)
    with pytest.raises(ConfigError) as exc_5c:
        load_project(p5c)
    assert len(exc_5c.value.issues) == 1
    assert exc_5c.value.issues[0].file == "routing.yaml"
    assert exc_5c.value.issues[0].location == "task_kinds.implement.portable.tier99"
    assert "tier99" in exc_5c.value.issues[0].message

    # 5d. Unknown tier key in review_rules.cross_provider_required
    p5d = tmp_path / "p5d"
    shutil.copytree(trishul_example_path, p5d)
    with open(p5d / "routing.yaml", encoding="utf-8") as f:
        d5d = yaml.safe_load(f)
    d5d["review_rules"]["cross_provider_required"].append("tier99")
    with open(p5d / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5d, f)
    with pytest.raises(ConfigError) as exc_5d:
        load_project(p5d)
    assert len(exc_5d.value.issues) == 1
    assert exc_5d.value.issues[0].file == "routing.yaml"
    assert exc_5d.value.issues[0].location == "review_rules.cross_provider_required"
    assert "tier99" in exc_5d.value.issues[0].message

    # 5e. Unknown tier key in never_to
    p5e = tmp_path / "p5e"
    shutil.copytree(trishul_example_path, p5e)
    with open(p5e / "routing.yaml", encoding="utf-8") as f:
        d5e = yaml.safe_load(f)
    d5e["task_kinds"]["implement"]["never_to"]["tier99"] = ["antigravity"]
    with open(p5e / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5e, f)
    with pytest.raises(ConfigError) as exc_5e:
        load_project(p5e)
    assert len(exc_5e.value.issues) == 1
    assert exc_5e.value.issues[0].file == "routing.yaml"
    assert exc_5e.value.issues[0].location == "task_kinds.implement.never_to.tier99"
    assert "tier99" in exc_5e.value.issues[0].message

    # 5f. Unknown tier key in gate_set
    p5f = tmp_path / "p5f"
    shutil.copytree(trishul_example_path, p5f)
    with open(p5f / "routing.yaml", encoding="utf-8") as f:
        d5f = yaml.safe_load(f)
    d5f["task_kinds"]["implement"]["gate_set"]["tier99"] = "tier1_gates"
    with open(p5f / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d5f, f)
    with pytest.raises(ConfigError) as exc_5f:
        load_project(p5f)
    assert len(exc_5f.value.issues) == 1
    assert exc_5f.value.issues[0].file == "routing.yaml"
    assert exc_5f.value.issues[0].location == "task_kinds.implement.gate_set.tier99"
    assert "tier99" in exc_5f.value.issues[0].message


def test_cross_rules_6_glob_semantics(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2 Rule 6: Glob strings compile with PurePosixPath semantics (reject empty, absolute, ..)."""
    # 6a. Empty glob
    p6a = tmp_path / "p6a"
    shutil.copytree(trishul_example_path, p6a)
    with open(p6a / "roles.yaml", encoding="utf-8") as f:
        d6a = yaml.safe_load(f)
    d6a["roles"]["core-engineer"]["paths_allow"] = [""]
    with open(p6a / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d6a, f)
    with pytest.raises(ConfigError) as exc_6a:
        load_project(p6a)
    assert len(exc_6a.value.issues) == 1
    assert exc_6a.value.issues[0].file == "roles.yaml"
    assert exc_6a.value.issues[0].location == "roles.core-engineer.paths_allow"
    assert "empty" in exc_6a.value.issues[0].message.lower()

    # 6b. POSIX-absolute glob
    p6b = tmp_path / "p6b"
    shutil.copytree(trishul_example_path, p6b)
    with open(p6b / "roles.yaml", encoding="utf-8") as f:
        d6b = yaml.safe_load(f)
    d6b["roles"]["core-engineer"]["paths_allow"] = ["/absolute/path/**"]
    with open(p6b / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d6b, f)
    with pytest.raises(ConfigError) as exc_6b:
        load_project(p6b)
    assert len(exc_6b.value.issues) == 1
    assert exc_6b.value.issues[0].file == "roles.yaml"
    assert exc_6b.value.issues[0].location == "roles.core-engineer.paths_allow"
    assert "absolute" in exc_6b.value.issues[0].message.lower()

    # 6c. Windows-absolute glob (C:/... or C:\...)
    p6c = tmp_path / "p6c"
    shutil.copytree(trishul_example_path, p6c)
    with open(p6c / "roles.yaml", encoding="utf-8") as f:
        d6c = yaml.safe_load(f)
    d6c["roles"]["core-engineer"]["paths_allow"] = ["C:/Users/**"]
    with open(p6c / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d6c, f)
    with pytest.raises(ConfigError) as exc_6c:
        load_project(p6c)
    assert len(exc_6c.value.issues) == 1
    assert exc_6c.value.issues[0].file == "roles.yaml"
    assert exc_6c.value.issues[0].location == "roles.core-engineer.paths_allow"
    assert "absolute" in exc_6c.value.issues[0].message.lower()

    # 6d. '..' segment in glob
    p6d = tmp_path / "p6d"
    shutil.copytree(trishul_example_path, p6d)
    with open(p6d / "roles.yaml", encoding="utf-8") as f:
        d6d = yaml.safe_load(f)
    d6d["roles"]["core-engineer"]["paths_allow"] = ["Assets/../../Scripts/**"]
    with open(p6d / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d6d, f)
    with pytest.raises(ConfigError) as exc_6d:
        load_project(p6d)
    assert len(exc_6d.value.issues) == 1
    assert exc_6d.value.issues[0].file == "roles.yaml"
    assert exc_6d.value.issues[0].location == "roles.core-engineer.paths_allow"
    assert ".." in exc_6d.value.issues[0].message


def test_card_path_security(trishul_example_path: Path, tmp_path: Path) -> None:
    """Card paths must be relative and cannot resolve outside the project directory."""
    # Absolute path
    p_abs = tmp_path / "p_card_abs"
    shutil.copytree(trishul_example_path, p_abs)
    with open(p_abs / "roles.yaml", encoding="utf-8") as f:
        d_abs = yaml.safe_load(f)
    d_abs["roles"]["architect"]["card"] = "/etc/passwd"
    with open(p_abs / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d_abs, f)
    with pytest.raises(ConfigError) as exc_abs:
        load_project(p_abs)
    assert len(exc_abs.value.issues) == 1
    assert exc_abs.value.issues[0].file == "roles.yaml"
    assert exc_abs.value.issues[0].location == "roles.architect.card"
    assert exc_abs.value.issues[0].message == "Card path '/etc/passwd' must be a file inside cards/"

    # Outside traversal
    p_trav = tmp_path / "p_card_trav"
    shutil.copytree(trishul_example_path, p_trav)
    (tmp_path / "outside.md").write_text("# Outside", encoding="utf-8")
    with open(p_trav / "roles.yaml", encoding="utf-8") as f:
        d_trav = yaml.safe_load(f)
    d_trav["roles"]["architect"]["card"] = "../outside.md"
    with open(p_trav / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(d_trav, f)
    with pytest.raises(ConfigError) as exc_trav:
        load_project(p_trav)
    assert len(exc_trav.value.issues) == 1
    assert exc_trav.value.issues[0].file == "roles.yaml"
    assert exc_trav.value.issues[0].location == "roles.architect.card"
    assert exc_trav.value.issues[0].message == "Card path '../outside.md' must be a file inside cards/"


def test_collects_all_issues(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.2: Several broken rules produce several issues in one error (collect all, don't stop)."""
    project_copy = tmp_path / "all_issues"
    shutil.copytree(trishul_example_path, project_copy)

    # Break Rule 1 (a pool member that is not a defined profile)
    with open(project_copy / "pools.yaml", encoding="utf-8") as f:
        p_data = yaml.safe_load(f)
    p_data["pools"]["architect"].append("ghost-profile")
    with open(project_copy / "pools.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(p_data, f)

    # Break Rule 3 (roles card missing)
    with open(project_copy / "roles.yaml", encoding="utf-8") as f:
        r_data = yaml.safe_load(f)
    r_data["roles"]["architect"]["card"] = "cards/missing_architect.md"

    # Break Rule 4 (roles lease missing)
    r_data["roles"]["unity-operator"]["leases"] = ["non_existent_lease"]

    # Break Rule 6 (roles glob absolute)
    r_data["roles"]["core-engineer"]["paths_allow"].append("/absolute/forbidden/**")
    with open(project_copy / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(r_data, f)

    # Break Rule 5 (routing gate_set missing)
    with open(project_copy / "routing.yaml", encoding="utf-8") as f:
        rout_data = yaml.safe_load(f)
    rout_data["task_kinds"]["implement"]["gate_set"]["tier1"] = "missing_gate_set"
    with open(project_copy / "routing.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(rout_data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    # We broke 5 rules across 3 different files
    expected_locations = {
        ("pools.yaml", "pools.architect[1]"),
        ("roles.yaml", "roles.architect.card"),
        ("roles.yaml", "roles.unity-operator.leases"),
        ("roles.yaml", "roles.core-engineer.paths_allow"),
        ("routing.yaml", "task_kinds.implement.gate_set.tier1"),
    }
    actual_locations = {(issue.file, issue.location) for issue in issues}
    assert actual_locations == expected_locations
    assert len(issues) == len(expected_locations)


def test_card_change_changes_hash(trishul_example_path: Path, tmp_path: Path) -> None:
    """A0.4: Changing a card file's bytes changes the config hash."""
    project_copy = tmp_path / "p_card"
    shutil.copytree(trishul_example_path, project_copy)

    config_orig = load_project(project_copy)
    hash_orig = compute_config_hash(config_orig)

    # Mutate one card file
    card_path = project_copy / "cards" / "core-engineer.md"
    card_content = card_path.read_text(encoding="utf-8")
    card_path.write_text(card_content + "\n# Extra instruction", encoding="utf-8")

    config_mod = load_project(project_copy)
    hash_mod = compute_config_hash(config_mod)

    assert hash_mod != hash_orig


def test_av2_review_role_with_full_approval_is_rejected(trishul_example_path: Path, tmp_path: Path) -> None:
    """AV.2: a role that takes review tasks may not hold approval 'full' (located in roles.yaml)."""
    project_copy = tmp_path / "p_review_full"
    shutil.copytree(trishul_example_path, project_copy)
    with open(project_copy / "roles.yaml", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    data["roles"]["cross-reviewer"]["approval"] = "full"
    with open(project_copy / "roles.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)

    with pytest.raises(ConfigError) as exc_info:
        load_project(project_copy)

    issues = exc_info.value.issues
    assert len(issues) == 1
    assert issues[0].file == "roles.yaml"
    assert issues[0].location == "roles.cross-reviewer.approval"
    assert "review" in issues[0].message and "full" in issues[0].message
