"""Tests for `hubctl artifacts gc` (H1.08)."""

from pathlib import Path

import pytest

from trishul_agent_hub.cli import hubctl_main


def _run(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = hubctl_main(args)
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HUB_DATA_DIR", raising=False)


def test_cli_artifacts_gc_no_orphans(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    _run(["db", "migrate", "--data-dir", str(data)], capsys)

    code, out, err = _run(["artifacts", "gc", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert "no orphan artifacts found" in out


def test_cli_artifacts_gc_removes_orphan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    _run(["db", "migrate", "--data-dir", str(data)], capsys)

    # Place an orphan file
    orphan_sha = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    orphan_file = data / "artifacts" / orphan_sha[:2] / orphan_sha
    orphan_file.parent.mkdir(parents=True, exist_ok=True)
    orphan_file.write_bytes(b"orphan")

    code, out, err = _run(["artifacts", "gc", "--data-dir", str(data)], capsys)
    assert (code, err) == (0, "")
    assert f"removed {orphan_file}" in out
    assert not orphan_file.exists()


def test_cli_artifacts_gc_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = tmp_path / "data"
    code, _out, err = _run(["artifacts", "gc", "--data-dir", str(data)], capsys)
    assert code == 2
    assert "database does not exist" in err


def test_cli_gc_uses_read_only_database_connection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    data = tmp_path / "data"
    _run(["db", "migrate", "--data-dir", str(data)], capsys)
    connect = sqlite3.connect
    observed: list[tuple[object, bool]] = []

    def tracking_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
        observed.append((database, kwargs.get("uri") is True))
        return connect(database, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    code, _, _ = _run(["artifacts", "gc", "--data-dir", str(data)], capsys)
    assert code == 0
    assert len(observed) == 1
    assert str(observed[0][0]).endswith("?mode=ro") and observed[0][1]
