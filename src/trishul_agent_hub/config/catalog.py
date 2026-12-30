"""The canonical catalog body: what ``catalog_versions.body`` stores (PLAN_V2 section 4.2).

The body is the validated model of each file (defaults filled in, enums as strings) plus the
card texts. Canonical JSON (sorted keys, no whitespace) makes equal catalogs produce equal
bytes, so the hash of a body is a stable identity for a catalog version.
"""

import hashlib
import json
from typing import Any

from trishul_agent_hub.config.schemas import CATALOG_VERSION, YAML_FILES, ProjectConfig

_MODEL_FIELDS: dict[str, str] = {
    "project.yaml": "project",
    "providers.yaml": "providers",
    "pools.yaml": "pools",
    "profiles.yaml": "profiles",
    "roles.yaml": "roles",
    "routing.yaml": "routing",
    "gates.yaml": "gates",
    "resources.yaml": "resources",
}


def to_body(config: ProjectConfig) -> dict[str, Any]:
    """The JSON-compatible body of a validated catalog."""
    files = {name: getattr(config, _MODEL_FIELDS[name]).model_dump(mode="json") for name in YAML_FILES}
    return {"catalog_version": CATALOG_VERSION, "files": files, "cards": dict(sorted(config.cards.items()))}


def canonical_json(body: dict[str, Any]) -> str:
    """Deterministic JSON text of a body."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def body_sha256(body: dict[str, Any]) -> str:
    """SHA-256 (hex) of the canonical JSON of a body."""
    return hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()


def render_yaml_files(body: dict[str, Any]) -> dict[str, str]:
    """Deterministic YAML text of each of the eight files of a body."""
    import yaml

    return {
        name: yaml.safe_dump(
            body["files"][name], sort_keys=True, allow_unicode=True, default_flow_style=False
        )
        for name in YAML_FILES
    }
