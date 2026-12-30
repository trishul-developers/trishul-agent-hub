"""One-way converter from a version 1 catalog to version 2 (PLAN_V2 section 4.1).

Mapping: each v1 role entry ``{primary, fallback, escalate}`` becomes pool ``<role>`` listing the
profiles ``[primary, *fallback]``; each distinct provider/model/effort triple becomes a profile
named ``<provider>-<model>-<effort>``; ``escalate`` is dropped; each role gains ``pool``. The
converted set is validated as a whole before anything is written, and the files are rewritten
in place.
"""

from pathlib import Path
from typing import Any

import yaml

from trishul_agent_hub.config.loader import build_catalog, read_catalog_dir
from trishul_agent_hub.config.schemas import CATALOG_VERSION, YAML_FILES
from trishul_agent_hub.errors import ConfigError, ConfigIssue


class ConvertError(Exception):
    """The directory is not a convertible version 1 catalog, or the converted result is invalid."""


# The files a version 1 catalog has: everything in v2 except pools.yaml, which the converter writes.
_V1_FILES = tuple(name for name in YAML_FILES if name != "pools.yaml")


def _profile_name(target: dict[str, Any]) -> str:
    return f"{target['provider']}-{target['model']}-{target['effort']}"


def convert_v1_catalog(project_dir: Path) -> list[str]:
    """Convert a v1 catalog directory in place; return the names of the files written."""
    sources, cards = read_catalog_dir(project_dir, required=_V1_FILES)
    project_raw = sources["project.yaml"]
    profiles_raw = sources["profiles.yaml"]
    roles_raw = sources["roles.yaml"]
    if project_raw is None or profiles_raw is None or roles_raw is None:
        raise ConvertError("project.yaml, profiles.yaml and roles.yaml must be present")
    if "catalog_version" in project_raw:
        raise ConvertError("the catalog is already version 2; nothing to convert")

    profiles: dict[str, Any] = {}
    pools: dict[str, list[str]] = {}
    for role_name, entry in (profiles_raw.get("profiles") or {}).items():
        targets = [entry["primary"], *(entry.get("fallback") or [])]
        members: list[str] = []
        for target in targets:
            name = _profile_name(target)
            profiles.setdefault(
                name, {"provider": target["provider"], "model": target["model"], "effort": target["effort"]}
            )
            if name not in members:
                members.append(name)
        pools[role_name] = members

    roles: dict[str, Any] = {}
    for role_name, role in (roles_raw.get("roles") or {}).items():
        if role_name not in pools:
            raise ConvertError(
                f"role '{role_name}' has no profile entry in profiles.yaml to build its pool from"
            )
        roles[role_name] = {**role, "pool": role_name}

    new_project = {"catalog_version": CATALOG_VERSION, **project_raw}
    new_sources: dict[str, dict[str, Any] | None] = {
        **sources,
        "project.yaml": new_project,
        "pools.yaml": {"pools": pools},
        "profiles.yaml": {"profiles": profiles},
        "roles.yaml": {"roles": roles},
    }
    try:
        build_catalog(new_sources, cards)
    except ConfigError as exc:
        issues: list[ConfigIssue] = exc.issues
        raise ConvertError("converted catalog is invalid: " + "; ".join(i.format() for i in issues)) from exc

    written: list[str] = []
    for name in ("project.yaml", "pools.yaml", "profiles.yaml", "roles.yaml"):
        data = new_sources[name]
        assert data is not None
        (project_dir / name).write_text(
            yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False),
            encoding="utf-8",
        )
        written.append(name)
    return written
