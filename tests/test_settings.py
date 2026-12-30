"""Acceptance A0.5 and settings-source tests."""

import os
import subprocess
from pathlib import Path

import pytest

from trishul_agent_hub.errors import SettingsError
from trishul_agent_hub.settings import HubSettings, load_settings


def test_defaults(tmp_path: Path) -> None:
    s = load_settings(env={}, cwd=tmp_path, home=tmp_path / "home")
    assert s.host == "127.0.0.1"
    assert s.port == 8765
    assert s.allow_non_loopback is False
    assert s.project_dir is None
    assert s.data_dir == tmp_path / "home" / ".local/share/trishul-agent-hub/hub"


def test_precedence_cli_env_toml_defaults(tmp_path: Path) -> None:
    (tmp_path / "hub.toml").write_text('port = 1111\nhost = "localhost"\ndata_dir = "~/toml"\n')
    env = {"HUB_PORT": "2222", "HUB_HOST": "127.0.0.2"}
    s = load_settings(env=env, cwd=tmp_path, home=tmp_path / "h")
    assert s.port == 2222  # env beats toml
    assert s.host == "127.0.0.2"
    assert s.data_dir == tmp_path / "h" / "toml"  # toml beats default, ~ expanded
    s = load_settings(cli={"port": 3333, "host": None}, env=env, cwd=tmp_path, home=tmp_path / "h")
    assert s.port == 3333  # cli beats env
    assert s.host == "127.0.0.2"  # None cli value means "not given"


def test_toml_only_and_missing_toml(tmp_path: Path) -> None:
    assert load_settings(env={}, cwd=tmp_path, home=tmp_path).port == 8765
    (tmp_path / "hub.toml").write_text("port = 9000\n")
    assert load_settings(env={}, cwd=tmp_path, home=tmp_path).port == 9000


def test_invalid_values_raise_settings_error(tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        load_settings(env={"HUB_PORT": "notaport"}, cwd=tmp_path, home=tmp_path)
    with pytest.raises(SettingsError):
        load_settings(env={"HUB_PORT": "70000"}, cwd=tmp_path, home=tmp_path)
    (tmp_path / "hub.toml").write_text("bogus = 1\n")
    with pytest.raises(SettingsError):
        load_settings(env={}, cwd=tmp_path, home=tmp_path)
    (tmp_path / "hub.toml").write_text("port = [\n")
    with pytest.raises(SettingsError):
        load_settings(env={}, cwd=tmp_path, home=tmp_path)


def test_env_bool_and_project_dir(tmp_path: Path) -> None:
    env = {"HUB_ALLOW_NON_LOOPBACK": "true", "HUB_PROJECT_DIR": str(tmp_path / "p")}
    s = load_settings(env=env, cwd=tmp_path, home=tmp_path)
    assert s.allow_non_loopback is True
    assert s.project_dir == tmp_path / "p"


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.5", "::1"])
def test_loopback_hosts_accepted(host: str) -> None:
    HubSettings(host=host).validate_bind()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "example.com", "localhost"])
def test_non_loopback_refused_without_flag(host: str) -> None:
    with pytest.raises(SettingsError):
        HubSettings(host=host).validate_bind()


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "localhost"])
def test_non_loopback_refused_with_legacy_flag(host: str) -> None:
    with pytest.raises(SettingsError, match="not a loopback address"):
        HubSettings(host=host, allow_non_loopback=True).validate_bind()


def _assert_private_directory(path: Path) -> None:
    if os.name == "nt":
        acl = subprocess.run(["icacls", str(path)], check=True, capture_output=True, text=True).stdout
        assert "(F)" in acl and "(I)" not in acl
    else:
        assert (path.stat().st_mode & 0o777) == 0o700


def test_prepare_data_dir_creates_0700(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "a" / "data"
    HubSettings(data_dir=target).prepare_data_dir()
    assert target.is_dir()
    _assert_private_directory(target)
    assert capsys.readouterr().err == ""


def test_prepare_data_dir_existing_untouched(tmp_path: Path) -> None:
    target = tmp_path / "d"
    target.mkdir()
    target.chmod(0o755)
    before = target.stat().st_mode
    HubSettings(data_dir=target).prepare_data_dir()
    assert target.stat().st_mode == before


def test_mnt_data_dir_does_not_warn(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Path] = []
    monkeypatch.setattr(Path, "mkdir", lambda self, *a, **k: created.append(self))
    monkeypatch.setattr("trishul_agent_hub.settings.restrict_to_owner", lambda path: None)
    monkeypatch.setattr(Path, "exists", lambda self: False)
    HubSettings(data_dir=Path("/mnt/e/hubdata")).prepare_data_dir()
    err = capsys.readouterr().err
    assert err == ""
    assert created


@pytest.mark.parametrize("host", ["localhost.evil.com", "127.0.0.1.evil.com", "LOCALHOST"])
def test_hostname_confusion_refused_without_flag(host: str) -> None:
    with pytest.raises(SettingsError):
        HubSettings(host=host).validate_bind()


def test_ipv4_mapped_loopback_accepted() -> None:
    # Deliberate decision: an IPv4-mapped loopback address is loopback, so it is accepted.
    HubSettings(host="::ffff:127.0.0.1").validate_bind()


def test_prepare_data_dir_0700_under_restrictive_umask_existing_parent(tmp_path: Path) -> None:
    target = tmp_path / "data"
    old = os.umask(0o277)  # mkdir(mode=0o700) alone would yield 0o500
    try:
        HubSettings(data_dir=target).prepare_data_dir()
    finally:
        os.umask(old)
    _assert_private_directory(target)


def test_prepare_data_dir_0700_with_missing_parents(tmp_path: Path) -> None:
    target = tmp_path / "x" / "y" / "data"
    old = os.umask(0o077)  # an owner-restrictive umask would make the parents unusable
    try:
        HubSettings(data_dir=target).prepare_data_dir()
    finally:
        os.umask(old)
    _assert_private_directory(target)


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", "False"])
def test_env_bool_false(tmp_path: Path, raw: str) -> None:
    s = load_settings(env={"HUB_ALLOW_NON_LOOPBACK": raw}, cwd=tmp_path, home=tmp_path)
    assert s.allow_non_loopback is False


@pytest.mark.parametrize("raw", ["true", "1", "yes", "on"])
def test_env_bool_true(tmp_path: Path, raw: str) -> None:
    s = load_settings(env={"HUB_ALLOW_NON_LOOPBACK": raw}, cwd=tmp_path, home=tmp_path)
    assert s.allow_non_loopback is True


@pytest.mark.parametrize("raw", ["maybe", ""])
def test_env_bool_invalid(tmp_path: Path, raw: str) -> None:
    with pytest.raises(SettingsError):
        load_settings(env={"HUB_ALLOW_NON_LOOPBACK": raw}, cwd=tmp_path, home=tmp_path)


def test_hub_home_override_is_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    settings = load_settings(env={"AGENT_HUB_HOME": str(root)}, cwd=tmp_path, home=tmp_path)
    assert settings.data_dir == root / "hub"
