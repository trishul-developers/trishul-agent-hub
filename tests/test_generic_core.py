"""P6d acceptance checks for generic source and both example catalogs."""

from pathlib import Path

from trishul_agent_hub.config.loader import load_project

ROOT = Path(__file__).resolve().parents[1]


def test_trishul_and_minimal_catalogs_validate() -> None:
    """AV.16: both the existing consumer example and generic starter catalog load as v2."""
    trishul = load_project(ROOT / "examples" / "trishul")
    minimal = load_project(ROOT / "examples" / "minimal")

    assert trishul.project.catalog_version == minimal.project.catalog_version == 2
    assert minimal.project.name == "minimal-project"
    assert set(minimal.roles.roles) == {"implementor"}


def test_core_source_has_no_project_or_adapter_literals() -> None:
    """Core behavior is generic; configured provider names and projects stay in catalog data."""
    source_root = ROOT / "src" / "trishul_agent_hub"
    python_sources = sorted(source_root.rglob("*.py"))
    provider_names = set(load_project(ROOT / "examples" / "trishul").providers.providers)
    forbidden = {"unity", "example-unrelated-project", *provider_names}
    violations: list[str] = []

    for path in python_sources:
        source = path.read_text(encoding="utf-8").casefold()
        for literal in forbidden:
            if literal in source:
                violations.append(f"{path.relative_to(ROOT)} contains {literal!r}")

    assert not violations, "core source contains project or provider literals:\n" + "\n".join(violations)
