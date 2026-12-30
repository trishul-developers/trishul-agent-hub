"""Acceptance checks for the P6g package and command names."""

import ast
import tomllib
from pathlib import Path


def test_distribution_uses_the_portable_package_and_one_command() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert (root / "src" / "trishul_agent_hub").is_dir()
    assert not (root / "src" / "agent_hub").exists()
    assert project["project"]["scripts"] == {"thub": "trishul_agent_hub.cli:main"}


def test_cli_entry_point_exists() -> None:
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "src" / "trishul_agent_hub" / "cli.py").read_text(encoding="utf-8"))
    assert any(isinstance(node, ast.FunctionDef) and node.name == "main" for node in tree.body)


def test_python_floor_is_314() -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["requires-python"] == ">=3.14"
    assert project["tool"]["ruff"]["target-version"] == "py314"
    assert project["tool"]["mypy"]["python_version"] == "3.14"
