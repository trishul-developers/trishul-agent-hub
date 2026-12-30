"""Portable locking, private files and data location."""

import ast
import os
import stat
import subprocess
from pathlib import Path

import pytest

from trishul_agent_hub.platform import default_home, exclusive_lock, write_secret_file


def test_platform_imports_are_isolated() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "trishul_agent_hub"
    for path in root.rglob("*.py"):
        if path.name == "platform.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name not in {"fcntl", "msvcrt"} for alias in node.names), path
            if isinstance(node, ast.ImportFrom):
                assert node.module not in {"fcntl", "msvcrt"}, path


def test_exclusive_lock_refuses_second_holder(tmp_path: Path) -> None:
    with (
        exclusive_lock(tmp_path / "lock", blocking=False),
        pytest.raises(BlockingIOError),
        exclusive_lock(tmp_path / "lock", blocking=False),
    ):
        raise AssertionError("lock was acquired twice")


def test_secret_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    write_secret_file(path, b"secret")
    assert path.read_bytes() == b"secret"
    if os.name == "nt":
        result = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True)
        assert "(F)" in result.stdout
        assert "(I)" not in result.stdout
    else:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_default_home_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_HUB_HOME", str(tmp_path))
    assert default_home() == tmp_path
