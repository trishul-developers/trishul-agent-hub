"""Process settings: bind address, port, data and project directories."""

import ipaddress
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from trishul_agent_hub.errors import SettingsError
from trishul_agent_hub.platform import default_home, restrict_to_owner

_FIELDS = (
    "host",
    "port",
    "data_dir",
    "project_dir",
    "allow_non_loopback",
    "max_artifact_bytes",
    "max_delivery_attempts",
    "exchange_limit",
    "limit_pause_minutes",
    "inbox_wait_max_seconds",
)
_DEFAULT_MAX_ARTIFACT_BYTES = 50 * 1024 * 1024


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class HubSettings(BaseModel):
    """Validated process settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    data_dir: Path = Field(default_factory=lambda: default_home() / "hub")
    project_dir: Path | None = None
    allow_non_loopback: bool = False
    max_artifact_bytes: int = Field(default=_DEFAULT_MAX_ARTIFACT_BYTES, ge=1)
    max_delivery_attempts: int = Field(default=5, ge=1)
    exchange_limit: int = Field(default=3, ge=1)
    # How long a provider is paused after a run reports a limit without a reset time (PLAN_V2 5.5).
    limit_pause_minutes: int = Field(default=60, ge=1, le=24 * 60)
    # The longest one inbox_wait call may block (messenger.md section 8). Owner decision 2026-11-04:
    # default 900 s, ceiling 3600 s. Each app's tool timeout must be raised to this cap plus a margin.
    inbox_wait_max_seconds: int = Field(default=900, ge=1, le=3600)

    @field_validator("data_dir", "project_dir")
    @classmethod
    def _expand(cls, value: Path | None) -> Path | None:
        return None if value is None else value.expanduser().absolute()

    def validate_bind(self) -> None:
        """Keep the trusted-local service on loopback, even with legacy opt-in settings."""
        if not _is_loopback(self.host):
            raise SettingsError(
                f"host {self.host!r} is not a loopback address; network exposure is unsupported"
            )

    def prepare_data_dir(self) -> None:
        """Create the data directory if missing."""
        if not self.data_dir.exists():
            self.data_dir.mkdir(mode=0o700, parents=True)
            restrict_to_owner(self.data_dir)


def _read_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise SettingsError(f"cannot read {path}: {exc}") from exc


def load_settings(
    cli: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
    home: Path | None = None,
) -> HubSettings:
    """Merge defaults < hub.toml (in cwd) < HUB_* env vars < CLI flags (None = not given).

    `env`, `cwd` and `home` are injectable for tests; they default to the process values.
    """
    if env is None:
        env = os.environ
    values: dict[str, Any] = {"data_dir": default_home(env=env, home=home) / "hub"}
    values.update(_read_toml((cwd or Path.cwd()) / "hub.toml"))
    for name in _FIELDS:
        raw = env.get(f"HUB_{name.upper()}")
        if raw is not None:
            values[name] = raw
    for name, value in (cli or {}).items():
        if value is not None:
            values[name] = value
    if home is not None:
        for name in ("data_dir", "project_dir"):
            text = values.get(name)
            if isinstance(text, str) and (text == "~" or text.startswith("~/")):
                values[name] = home / text[2:]
    try:
        return HubSettings(**values)
    except ValidationError as exc:
        details = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise SettingsError(f"invalid settings: {details}") from exc
