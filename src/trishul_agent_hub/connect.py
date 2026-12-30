"""Connect a client app to the hub once (messenger.md section 6.1, `thub connect`).

A connection is one user-level MCP registration per client app. Each registration points at the
hub's ``/mcp`` endpoint and gets its bearer token from a command at connection time (a headers
helper), or from the ``thub bridge`` relay for clients that cannot run one. No written file ever
holds the token: the token lives in an owner-only file that only the helper and the bridge read.

The targets (which app writes which file, in which format) are configuration in
``templates/connect-targets.yaml`` (copied to ``examples/connect/targets.yaml``), not code (hard rule 9).
The writers below know only formats.
"""

import copy
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from trishul_agent_hub.auth.app_credentials import check_app_name
from trishul_agent_hub.mcp.server import MCP_PATH
from trishul_agent_hub.resources import packaged_text

HUB_SERVER_NAME = "hub"
BACKUP_SUFFIX = ".hub-backup"
TOKEN_FILE_PREFIX = "app-"
TOKEN_FILE_SUFFIX = ".token"


class ConnectError(Exception):
    """A connection cannot be planned or written; the message says what to fix."""


@dataclass(frozen=True)
class Target:
    """One client app: the file it reads its MCP registrations from, the writer format, its provider.

    ``msix_package`` is the optional name prefix of the app's MSIX package folder under
    %LOCALAPPDATA%\\Packages; `thub doctor` uses it to warn about a virtualized data folder.
    """

    app: str
    path: Path
    writer: str
    provider: str
    msix_package: str | None = None


@dataclass(frozen=True)
class Change:
    """The planned state of one client config file after ``thub connect``.

    ``notes`` says what the write removes beyond the plain update (for example a superseded bearer key).
    """

    target: Target
    action: str  # "create", "update" or "unchanged"
    text: str
    notes: tuple[str, ...] = ()


def token_file(data_dir: Path, app: str) -> Path:
    """Where the app credential's token is kept (owner-only), beside the other token files."""
    return data_dir.parent / "tokens" / f"{TOKEN_FILE_PREFIX}{app}{TOKEN_FILE_SUFFIX}"


def owner_token_file(data_dir: Path) -> Path:
    """Where ``thub init`` keeps the owner token (owner-only), beside the app credentials' tokens."""
    return data_dir.parent / "tokens" / "owner.token"


def mcp_url(port: int) -> str:
    """The hub's MCP endpoint at loopback (ruling R-H0-5: never ``localhost``)."""
    return f"http://127.0.0.1:{port}{MCP_PATH}"


def _command_line(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def helper_command(app: str, data_dir: Path | str | None = None) -> str:
    """The command a client runs to get the app's headers: it prints the bearer header as JSON."""
    argv = [sys.executable, "-m", "trishul_agent_hub.cli", "app-header", app]
    if data_dir is not None:
        argv.extend(["--data-dir", str(data_dir)])
    return _command_line(argv)


def bridge_command(app: str, data_dir: Path | str | None = None) -> list[str]:
    """The stdio relay a client starts for the app (it reads the token itself)."""
    argv = [sys.executable, "-m", "trishul_agent_hub.cli", "bridge", app]
    if data_dir is not None:
        argv.extend(["--data-dir", str(data_dir)])
    return argv


def _object_from(text: str | None, path: Path) -> dict[str, Any]:
    if text is None or not text.strip():
        return {}
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ConnectError(
            f"{path} is not valid JSON ({exc}); fix or remove it, then run connect again"
        ) from exc
    if not isinstance(document, dict):
        raise ConnectError(f"{path} must hold a JSON object at the top level")
    return document


def _json_servers(text: str | None, path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    document = _object_from(text, path)
    servers = document.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ConnectError(f"{path}: mcpServers must be an object")
    return document, servers


def render_json_headers_helper(
    current: str | None,
    path: Path,
    app: str,
    url: str,
    timeout_seconds: int,
    data_dir: Path | str | None = None,
) -> str:
    """A JSON client config with an HTTP server whose headers come from the helper command."""
    del timeout_seconds  # only the TOML hub entry carries a tool timeout
    document, servers = _json_servers(current, path)
    servers[HUB_SERVER_NAME] = {
        "type": "http",
        "url": url,
        "headersHelper": helper_command(app, data_dir=data_dir),
    }
    return json.dumps(document, indent=2) + "\n"


def render_json_stdio(
    current: str | None,
    path: Path,
    app: str,
    url: str,
    timeout_seconds: int,
    data_dir: Path | str | None = None,
) -> str:
    """A JSON client config with a stdio server that relays to the hub (the token is not written)."""
    del url, timeout_seconds  # the bridge finds the hub itself and sets its own timeout
    document, servers = _json_servers(current, path)
    command, *args = bridge_command(app, data_dir=data_dir)
    servers[HUB_SERVER_NAME] = {"command": command, "args": args}
    return json.dumps(document, indent=2) + "\n"


# The keys connect writes into the hub entry; every other key of that entry is left as the user wrote it.
# ``bearer_token_env_var`` is not written, but a stale one would override the app credential (the client gives
# an explicit bearer precedence over the headers helper), so connect removes it and says so.
_TOML_SUPERSEDED_KEYS = frozenset({"bearer_token_env_var"})
_TOML_OWNED_KEYS = (
    frozenset({"url", "http_headers_helper", "command", "args", "tool_timeout_sec"}) | _TOML_SUPERSEDED_KEYS
)
_TOML_HEADER = re.compile(r"^\s*(\[\[?)\s*(.*?)\s*\]\]?\s*(?:#.*)?$")
_TOML_KEY_PART = re.compile(r"\"([^\"]*)\"|'([^']*)'|([^.\s]+)")


def _parse_toml(text: str, path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConnectError(
            f"{path}: not valid TOML ({exc}); fix or remove it, then run connect again"
        ) from exc


def _key_parts(dotted: str) -> list[str]:
    """The segments of a TOML (dotted, possibly quoted) key."""
    return [
        next(group for group in match.groups() if group is not None)
        for match in _TOML_KEY_PART.finditer(dotted)
    ]


def _toml_statements(lines: list[str], path: Path) -> list[tuple[int, int]]:
    """Group physical lines into TOML statements: a table header, a key/value (possibly over several
    lines), a blank line or a comment. Strings and brackets are tracked, so a line that only looks like
    a header inside a multi-line string is part of that string."""
    spans: list[tuple[int, int]] = []
    start = 0
    depth = 0
    closing: str | None = None
    for index, line in enumerate(lines):
        position = 0
        while position < len(line):
            if closing is not None:
                found = line.find(closing, position)
                if found == -1:
                    break
                position = found + 3
                closing = None
                continue
            if line.startswith(('"""', "'''"), position):
                closing = line[position : position + 3]
                position += 3
                continue
            char = line[position]
            if char in "\"'":
                position += 1
                while position < len(line) and line[position] != char:
                    position += 2 if char == '"' and line[position] == "\\" else 1
                position += 1
                continue
            if char == "#":
                break
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
            position += 1
        if closing is None and depth <= 0:
            spans.append((start, index + 1))
            start = index + 1
            depth = 0
    if closing is not None or depth != 0:
        raise ConnectError(
            f"{path}: an unterminated TOML value; fix the file by hand, then run connect again"
        )
    return spans


def _owns_key(statement: str) -> bool:
    stripped = statement.lstrip()
    if not stripped or stripped.startswith("#") or "=" not in statement:
        return False
    parts = _key_parts(statement.split("=", 1)[0])
    return bool(parts) and parts[0] in _TOML_OWNED_KEYS


def _replace_hub_entry(text: str, path: Path, body: str) -> str:
    """Rewrite the owned keys of the existing ``[mcp_servers.hub]`` table; keep everything else.

    The new owned lines go first in the table; the table's other keys and its sub-tables (for example
    ``[mcp_servers.hub.env]``) follow unchanged. An entry written any other way (an inline table, dotted
    keys, an array of tables) is refused, not guessed at.
    """
    lines = text.splitlines(keepends=True)
    spans = _toml_statements(lines, path)
    headers = [(start, end) for start, end in spans if lines[start].lstrip().startswith("[")]
    hub_starts: list[int] = []
    for start, _end in headers:
        match = _TOML_HEADER.match(lines[start])
        if match is None:
            raise ConnectError(
                f"{path}: line {start + 1} is a table header connect does not recognize; nothing was written"
            )
        if _key_parts(match.group(2)) == ["mcp_servers", HUB_SERVER_NAME]:
            if match.group(1) == "[[":
                raise ConnectError(
                    f"{path}: [[mcp_servers.hub]] is an array of tables; edit it by hand, "
                    "then run connect again"
                )
            hub_starts.append(start)
    if len(hub_starts) != 1:
        raise ConnectError(
            f"{path}: mcp_servers.hub is written in a form connect does not edit (an inline table or "
            "dotted keys); edit it by hand, then run connect again"
        )
    header = hub_starts[0]
    body_end = min((start for start, _ in headers if start > header), default=len(lines))
    header_line = lines[header] if lines[header].endswith("\n") else lines[header] + "\n"
    out = [*lines[:header], header_line, body]
    for start, end in spans:
        if header < start < body_end and not _owns_key("".join(lines[start:end])):
            out.extend(lines[start:end])
    out.extend(lines[body_end:])
    return "".join(out)


def _without_owned(document: dict[str, Any]) -> dict[str, Any]:
    """The document with the hub entry's owned keys removed (and an emptied entry or table dropped)."""
    cleaned = copy.deepcopy(document)
    servers = cleaned.get("mcp_servers")
    if isinstance(servers, dict) and isinstance(servers.get(HUB_SERVER_NAME), dict):
        hub = servers[HUB_SERVER_NAME]
        for key in _TOML_OWNED_KEYS:
            hub.pop(key, None)
        if not hub:
            del servers[HUB_SERVER_NAME]
        if not servers:
            del cleaned["mcp_servers"]
    return cleaned


def _write_toml_hub_table(current: str | None, path: Path, body: str, expected: dict[str, Any]) -> str:
    """Set the hub entry's owned keys to ``body`` (appending the table when absent) and check the result.

    The result must parse, carry exactly the ``expected`` owned values, and change nothing else in the
    file; otherwise connect refuses and writes nothing.
    """
    text = current or ""
    before = _parse_toml(text, path)
    servers = before.get("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ConnectError(f"{path}: mcp_servers must be a table; nothing was written")
    if HUB_SERVER_NAME in servers:
        result = _replace_hub_entry(text, path, body)
    else:
        table = f"[mcp_servers.{HUB_SERVER_NAME}]\n{body}"
        result = (text.rstrip("\n") + "\n\n" if text.strip() else "") + table
    after = _parse_toml(result, path)
    hub = after.get("mcp_servers", {}).get(HUB_SERVER_NAME, {})
    if not isinstance(hub, dict) or any(hub.get(k) != v for k, v in expected.items()):
        raise ConnectError(f"{path}: the hub table did not come out as expected; nothing was written")
    if (_TOML_OWNED_KEYS & hub.keys()) - expected.keys():
        raise ConnectError(f"{path}: the hub table kept an old transport setting; nothing was written")
    if _without_owned(before) != _without_owned(after):
        raise ConnectError(
            f"{path}: the edit would change settings other than the hub entry; nothing was written"
        )
    return result


def _hub_entry(current: str | None, path: Path) -> dict[str, Any]:
    """The parsed ``[mcp_servers.hub]`` entry of a TOML config, or an empty dict when there is none."""
    if current is None:
        return {}
    servers = _parse_toml(current, path).get("mcp_servers", {})
    hub = servers.get(HUB_SERVER_NAME, {}) if isinstance(servers, dict) else {}
    return hub if isinstance(hub, dict) else {}


def _sets_authorization(hub: dict[str, Any]) -> bool:
    """True when the entry sets an Authorization header in ``http_headers`` or ``env_http_headers``."""
    for table in ("http_headers", "env_http_headers"):
        headers = hub.get(table)
        if isinstance(headers, dict) and any(str(name).lower() == "authorization" for name in headers):
            return True
    return False


def render_toml_headers_helper(
    current: str | None,
    path: Path,
    app: str,
    url: str,
    timeout_seconds: int,
    data_dir: Path | str | None = None,
) -> str:
    """A TOML client config: the hub entry gets the URL, the headers helper and the tool timeout.

    Other keys of the entry (and every other table) are left as the user wrote them. A stale bearer key
    is removed (see ``plan_change``); an Authorization header in the header maps is refused, since
    those maps can hold the user's other headers and connect does not edit them.
    """
    if _sets_authorization(_hub_entry(current, path)):
        raise ConnectError(
            f"{path}: the hub entry sets an Authorization header in http_headers or env_http_headers, "
            "which would override the app credential; remove that header by hand, then run connect again"
        )
    helper = helper_command(app, data_dir=data_dir)
    body = (
        f"url = {json.dumps(url)}\n"
        f"http_headers_helper = {json.dumps(helper)}\n"
        f"tool_timeout_sec = {timeout_seconds}\n"
    )
    expected = {"url": url, "http_headers_helper": helper, "tool_timeout_sec": timeout_seconds}
    return _write_toml_hub_table(current, path, body, expected)


WRITERS = {
    "json-headers-helper": render_json_headers_helper,
    "json-stdio": render_json_stdio,
    "toml-headers-helper": render_toml_headers_helper,
}


def load_targets(path: Path | None = None) -> dict[str, Target]:
    """Read the connect targets: ``targets: {app: {file, writer, provider}}``.

    Without ``path`` the packaged ``templates/connect-targets.yaml`` is read.
    """
    source = "the packaged connect targets" if path is None else str(path)
    try:
        text = packaged_text("connect-targets.yaml") if path is None else path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
    except (OSError, yaml.YAMLError) as exc:
        raise ConnectError(f"cannot read connect targets from {source}: {exc}") from exc
    entries = data.get("targets") if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise ConnectError(f"{source} must have a non-empty `targets` mapping")
    targets: dict[str, Target] = {}
    for app, spec in entries.items():
        check_app_name(app)
        if not isinstance(spec, dict) or not all(
            isinstance(spec.get(k), str) for k in ("file", "writer", "provider")
        ):
            raise ConnectError(f"target {app!r} needs string fields file, writer and provider")
        if spec["writer"] not in WRITERS:
            raise ConnectError(f"target {app!r}: unknown writer {spec['writer']!r}")
        package = spec.get("msix_package")
        if package is not None and not isinstance(package, str):
            raise ConnectError(f"target {app!r}: msix_package must be a string")
        targets[app] = Target(
            app, Path(os.path.expanduser(spec["file"])), spec["writer"], spec["provider"], package
        )
    return targets


def plan_change(target: Target, url: str, timeout_seconds: int, data_dir: Path | str | None = None) -> Change:
    """The text the target file should have, and whether writing it changes anything. Reads only."""
    current = target.path.read_text(encoding="utf-8") if target.path.exists() else None
    text = WRITERS[target.writer](current, target.path, target.app, url, timeout_seconds, data_dir=data_dir)
    if current is None:
        action = "create"
    elif current == text:
        action = "unchanged"
    else:
        action = "update"
    notes: tuple[str, ...] = ()
    if target.writer == "toml-headers-helper":
        hub = _hub_entry(current, target.path)
        notes = tuple(
            f"removes {key} from the hub entry: it would override the app credential"
            for key in sorted(_TOML_SUPERSEDED_KEYS & hub.keys())
        )
    return Change(target, action, text, notes)


def apply_change(change: Change) -> None:
    """Write the planned file atomically. The first change to a file keeps a backup beside it."""
    if change.action == "unchanged":
        return
    path = change.target.path
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        if not backup.exists():
            shutil.copy2(path, backup)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temporary.write_text(change.text, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
