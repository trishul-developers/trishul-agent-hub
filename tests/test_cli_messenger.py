"""`thub project list`, `thub participants` and `thub node create --project` (M1)."""

import os
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from tests.token_files import read_bootstrap_tokens
from trishul_agent_hub.cli import _request, hubctl_main
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.platform import default_home, normalise_path

TRISHUL_DIR = Path(__file__).resolve().parent.parent / "examples" / "trishul"


@pytest.fixture(autouse=True)
def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("HUB_"):
            monkeypatch.delenv(key, raising=False)


def _run(args: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    code = hubctl_main(args)
    out = capsys.readouterr()
    return code, out.out, out.err


def test_project_list_participant_create_list_and_token_issue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    data_dir = tmp_path / "data"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    port = hub_server(data_dir)
    owner_token = read_bootstrap_tokens()["owner"]
    monkeypatch.setenv("HUB_TOKEN", owner_token)
    project = load_project(TRISHUL_DIR).project.name

    code, out, err = _run(["project", "list", "--data-dir", str(data_dir)], capsys)
    assert code == 0, err
    repo_path = load_project(TRISHUL_DIR).project.repo_path
    assert out.splitlines() == [
        f"{project} v1 active {normalise_path(repo_path)}"
    ]  # the catalog project has a root

    # a participant needs a role of the project, which the owner defines first
    _request(
        port,
        owner_token,
        "PUT",
        f"/projects/{project}/roles/dev",
        {"instructions": "Do the work.", "manage": False},
        uuid4().hex,
    )
    code, out, err = _run(
        [
            "node",
            "create",
            "--project",
            project,
            "--name",
            "worker",
            "--role",
            "dev",
            "--data-dir",
            str(data_dir),
        ],
        capsys,
    )
    assert code == 0, err
    assert out.strip() == f"created participant {project}/worker (specialist)"

    code, out, err = _run(["participants", "--project", project, "--data-dir", str(data_dir)], capsys)
    assert code == 0, err
    assert f"{project}/worker dev specialist interactive active pending=0" in out

    code, out, err = _run(
        ["token", "issue", "--identity", f"{project}/worker", "--data-dir", str(data_dir)], capsys
    )
    assert code == 0, err
    token_file = data_dir / "tokens" / f"{project}__worker.token"
    assert token_file.read_text(encoding="utf-8").strip() and str(token_file) in out


def test_node_create_needs_identity_and_kind_or_a_complete_participant(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HUB_TOKEN", "unused")
    data_dir = tmp_path / "data"
    for args in (
        ["node", "create"],
        ["node", "create", "--identity", "a"],
        ["node", "create", "--project", "p", "--name", "x"],
        ["node", "create", "--project", "p", "--name", "x", "--role", "r", "--identity", "i"],
    ):
        code, _, err = _run([*args, "--data-dir", str(data_dir)], capsys)
        assert code == 2 and "error:" in err


def test_project_list_and_participants_need_a_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    code, _, err = _run(["project", "list", "--data-dir", str(data_dir)], capsys)
    assert code == 2 and "HUB_TOKEN" in err
    code, _, err = _run(["participants", "--project", "p", "--data-dir", str(data_dir)], capsys)
    assert code == 2 and "HUB_TOKEN" in err


def test_project_update_and_remove_by_the_owner_without_hub_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], hub_server: Callable[[Path], int]
) -> None:
    """The owner token file that `thub init` wrote is enough: HUB_TOKEN is not set here."""
    data_dir = default_home() / "hub"  # the real layout: the token folder is the hub folder's sibling
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    port = hub_server(data_dir)
    owner_token = read_bootstrap_tokens()["owner"]
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    _request(
        port,
        owner_token,
        "POST",
        "/projects",
        {"project_dir": str(tmp_path / "first"), "name": "mine"},
        uuid4().hex,
    )
    base = ["--data-dir", str(data_dir)]

    code, out, err = _run(["project", "list", *base], capsys)
    assert code == 0, err
    assert f"mine v1 active {normalise_path(tmp_path / 'first')}" in out.splitlines()

    code, _, err = _run(["project", "update", "mine", "--expected-version", "1", *base], capsys)
    assert code == 2  # --project-dir is required
    args = ["project", "update", "mine", "--project-dir", str(tmp_path / "second"), "--expected-version"]
    code, out, err = _run([*args, "9", *base], capsys)
    assert code == 2 and "version" in err
    code, out, err = _run([*args, "1", *base], capsys)
    assert code == 0, err
    assert out.strip() == f"moved: mine v2 {normalise_path(tmp_path / 'second')}"
    code, out, err = _run([*args, "2", *base], capsys)
    assert code == 0 and out.startswith("unchanged: mine v2")

    code, out, err = _run(["project", "remove", "mine", "--expected-version", "2", *base], capsys)
    assert code == 0, err
    assert out.startswith("retired project mine (now mine~") and "v3)" in out
    code, out, err = _run(["project", "list", *base], capsys)
    assert "mine" not in out
    code, out, err = _run(["project", "list", "--include-retired", *base], capsys)
    assert any(line.startswith("mine~") and " v3 retired " in line for line in out.splitlines())


def test_project_commands_use_the_data_homes_settings_from_any_working_directory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    hub_server: Callable[[Path], int],
) -> None:
    """A hub on a non-default port, recorded in hub/hub.toml, is found from an unrelated folder."""
    data_dir = default_home() / "hub"
    assert hubctl_main(["init", "--data-dir", str(data_dir)]) == 0
    capsys.readouterr()
    port = hub_server(data_dir)
    assert port != 8765
    monkeypatch.delenv("HUB_PORT")
    (data_dir / "hub.toml").write_text(f"port = {port}\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # no hub.toml here: the default port 8765 would be tried
    (tmp_path / "proj").mkdir()
    _request(
        port,
        read_bootstrap_tokens()["owner"],
        "POST",
        "/projects",
        {"project_dir": str(tmp_path / "proj"), "name": "far"},
        uuid4().hex,
    )

    code, out, err = _run(["project", "list"], capsys)
    assert code == 0, err
    assert "far v1 active" in out
    code, out, err = _run(["project", "remove", "far", "--expected-version", "1"], capsys)
    assert code == 0, err
    assert out.startswith("retired project far (now far~")
