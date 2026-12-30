"""AV.1: a v1 catalog is rejected with the convert hint, and conversion yields a valid v2 catalog."""

import shutil
from pathlib import Path

import pytest
import yaml

from trishul_agent_hub.config.convert import convert_v1_catalog
from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.errors import ConfigError

V1_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "catalog_v1" / "trishul"
EXAMPLE_DIR = Path(__file__).resolve().parents[2] / "examples" / "trishul"


def test_av1_v1_catalog_is_rejected_with_the_convert_hint() -> None:
    with pytest.raises(ConfigError) as info:
        load_project(V1_DIR)
    messages = [issue.message for issue in info.value.issues]
    assert any(
        "catalog version 1 is not supported" in message and "thub catalog convert" in message
        for message in messages
    )


def test_av1_convert_produces_the_valid_v2_example(tmp_path: Path) -> None:
    project_dir = tmp_path / "trishul"
    shutil.copytree(V1_DIR, project_dir)

    convert_v1_catalog(project_dir)

    converted = load_project(project_dir)
    assert converted.project.name == "example-engineering-project"
    # P7 added catalog entries that a v1 catalog cannot express: profiles no role derives, and the
    # Terra model. The conversion must equal the example without those additions.
    baseline_dir = tmp_path / "example-before-p7"
    shutil.copytree(EXAMPLE_DIR, baseline_dir)
    profiles_path = baseline_dir / "profiles.yaml"
    profiles = yaml.safe_load(profiles_path.read_text(encoding="utf-8"))
    del profiles["profiles"]["claude-haiku-5.5-high"]
    del profiles["profiles"]["codex-terra-6.1-high"]
    profiles_path.write_text(yaml.safe_dump(profiles), encoding="utf-8")
    # The two P7 profiles are also pool members (pools.yaml); a pool may only name a defined profile.
    pools_path = baseline_dir / "pools.yaml"
    pools = yaml.safe_load(pools_path.read_text(encoding="utf-8"))
    p7_profiles = {"claude-haiku-5.5-high", "codex-terra-6.1-high"}
    for members in pools["pools"].values():
        members[:] = [member for member in members if member not in p7_profiles]
    pools_path.write_text(yaml.safe_dump(pools), encoding="utf-8")
    providers_path = baseline_dir / "providers.yaml"
    providers = yaml.safe_load(providers_path.read_text(encoding="utf-8"))
    del providers["providers"]["codex"]["models"]["terra-6.1"]
    providers["providers"]["claude"]["models"]["haiku-5.5"]["efforts"] = ["low"]
    # P10 added the safe wait of an app provider; a v1 catalog has no such field
    for provider in ("claude", "codex"):
        del providers["providers"][provider]["safe_wait_seconds"]
    providers_path.write_text(yaml.safe_dump(providers), encoding="utf-8")
    assert compute_config_hash(converted) == compute_config_hash(load_project(baseline_dir))
