"""Adapter resolution, rendering and output parsing."""

import json
import os
import re
import shutil
from typing import Any


def executable(adapter: dict[str, Any], windows: bool | None = None) -> list[str]:
    entry = adapter.get("entry") or [adapter["command"]]
    path = shutil.which(entry[0])
    if path is None:
        raise ValueError(f"executable not found: {entry[0]}")
    if (os.name == "nt" if windows is None else windows) and path.lower().endswith((".cmd", ".bat")):
        raise ValueError(".cmd/.bat executable refused; configure entry with an interpreter and script")
    return [path, *entry[1:]]


def argv(adapter: dict[str, Any], run: dict[str, Any], hub_url: str, mcp_path: str) -> list[str]:
    if not adapter.get("verified", False) and not adapter.get("allow_unverified", False):
        raise ValueError("adapter is unverified")
    approval = adapter.get("approval_args", {}).get(run["approval"])
    if approval is None:
        raise ValueError("approval_unsupported")
    template = adapter["resume"] if run.get("session_ref") and adapter.get("resume") else adapter["run"]
    values = {**run, "hub_url": hub_url, "mcp_config_path": mcp_path}
    result = executable(adapter)
    for item in template:
        if item == "{approval_args}":
            result.extend(approval)
        else:
            result.append(item.format_map(values))
    if adapter["activation"] == "arg":
        result.append(run["activation"])
    return result


def field(value: Any, path: str) -> Any:
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def session_ref(config: dict[str, Any], output: str) -> str | None:
    kind = config.get("type", "none")
    if kind == "regex":
        match = re.search(config["pattern"], output)
        return match.group(1) if match else None
    if kind not in ("json", "jsonl"):
        return None
    for line in output.splitlines() if kind == "jsonl" else [output]:
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not all(field(data, key) == value for key, value in config.get("match", {}).items()):
            continue
        value = field(data, config["field"])
        if isinstance(value, str) and value:
            return value
    return None


def limit(config: dict[str, Any], output: str) -> dict[str, str | None] | None:
    for pattern in config.get("patterns", []):
        match = re.search(pattern, output, re.IGNORECASE | re.MULTILINE)
        if match:
            reset = re.search(config["reset_pattern"], output) if config.get("reset_pattern") else None
            return {"excerpt": match.group(0)[:2048], "reset_at": reset.group(1) if reset else None}
    return None
