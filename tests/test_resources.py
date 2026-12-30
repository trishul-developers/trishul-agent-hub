"""Files shipped in the package: templates match the examples copies, the loaders use them, and the
default project configuration the hub serves without a project directory matches the minimal example."""

import filecmp
from pathlib import Path

import pytest

from tests.conftest import TRISHUL_DIR
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.connect import load_targets
from trishul_agent_hub.resources import packaged_default_project, packaged_text
from trishul_agent_hub.store.migrate import discover_migrations

ROOT = TRISHUL_DIR.parents[1]
MINIMAL_DIR = ROOT / "examples" / "minimal"


@pytest.mark.parametrize(
    ("packaged", "example"),
    [("runner.yaml", "runner/runner.yaml"), ("connect-targets.yaml", "connect/targets.yaml")],
)
def test_packaged_template_matches_examples_copy(packaged: str, example: str) -> None:
    assert packaged_text(packaged) == (ROOT / "examples" / example).read_text(encoding="utf-8")


def test_default_targets_come_from_the_package() -> None:
    targets = load_targets()
    assert set(targets) == {"claude-code", "codex", "antigravity"}
    assert load_targets(Path(ROOT / "examples" / "connect" / "targets.yaml")).keys() == targets.keys()


def test_version_comes_from_the_project_metadata() -> None:
    import trishul_agent_hub

    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{trishul_agent_hub.__version__}"' in pyproject


def _relative_files(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())


def test_the_packaged_default_is_the_minimal_example_and_loads() -> None:
    with packaged_default_project() as folder:
        assert _relative_files(folder) == _relative_files(MINIMAL_DIR)
        for name in _relative_files(folder):
            assert filecmp.cmp(folder / name, MINIMAL_DIR / name, shallow=False), name
        assert load_project(folder).project.name == "minimal-project"


def test_templates_and_migrations_ship_with_the_package() -> None:
    assert "targets:" in packaged_text("connect-targets.yaml")
    assert "hub_url" in packaged_text("runner.yaml")
    assert discover_migrations(), "the migrations must be found from the package"


def test_the_trishul_example_stays_an_explicit_override() -> None:
    assert load_project(TRISHUL_DIR).project.name == "example-engineering-project"
