"""Command-line entry points: thub and thub serve."""

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from typing import Any

import uvicorn

from trishul_agent_hub import __version__, lifecycle
from trishul_agent_hub.app import create_app
from trishul_agent_hub.auth.app_credentials import check_app_name, gateway_identity
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import generate_token, hash_token
from trishul_agent_hub.bridge import client_timeout_seconds, relay
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.config.convert import ConvertError, convert_v1_catalog
from trishul_agent_hub.config.loader import compute_config_hash, load_project
from trishul_agent_hub.config.schemas import YAML_FILES
from trishul_agent_hub.connect import (
    ConnectError,
    Target,
    apply_change,
    load_targets,
    mcp_url,
    owner_token_file,
    plan_change,
    token_file,
)
from trishul_agent_hub.domain.artifacts import gc_artifacts
from trishul_agent_hub.domain.catalog import bootstrap_catalog, store_has_catalog
from trishul_agent_hub.errors import (
    ClaimKeyError,
    ConfigError,
    DomainError,
    MigrationError,
    SettingsError,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.lifecycle import (
    Layout,
    ensure_private_dir,
    runner_config_text,
)
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.platform import default_home, exclusive_lock, fsync_directory, write_secret_file
from trishul_agent_hub.resources import packaged_default_project
from trishul_agent_hub.runner.cli import runner_main
from trishul_agent_hub.settings import HubSettings, load_settings
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import (
    DB_FILENAME,
    discover_migrations,
    empty_status,
    migrate,
    schema_status,
)

_IDENTITY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}(/[a-z0-9][a-z0-9._-]{0,62})?")


def _file_stem(identity: str) -> str:
    """A file-name-safe form of a node identity (``proj/name`` becomes ``proj__name``)."""
    return identity.replace("/", "__")


def _artifacts_main(command: str, data_dir: Path | None) -> int:
    """Run `thub artifacts gc`; errors print `error: ...` and return 2."""
    try:
        settings = load_settings(cli={"data_dir": data_dir})
        db_path = settings.data_dir / DB_FILENAME
        if not db_path.exists():
            print(f"error: database does not exist at {db_path}", file=sys.stderr)
            return 2
        removed = gc_artifacts(settings.data_dir, db_path)
        for path in removed:
            print(f"removed {path}")
        if not removed:
            print("no orphan artifacts found")
        return 0
    except (SettingsError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _write_secret(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` with owner-only permissions, flushed to disk."""
    write_secret_file(path, text.encode("utf-8"))


def _write_secret_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` (owner-only) so a reader never sees a partial secret."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        _write_secret(temporary, text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _process_lock(data_dir: Path) -> Iterator[None]:
    """Hold the data directory exclusively: a hub process and offline initialization never overlap."""
    lock = exclusive_lock(data_dir / ".hub-process.lock", blocking=False)
    try:
        lock.__enter__()
    except BlockingIOError:
        raise OSError(f"another hub process or `thub init` is using {data_dir}; stop it and retry") from None
    try:
        yield
    finally:
        lock.__exit__(None, None, None)


@contextmanager
def _management_lock(data_dir: Path) -> Iterator[None]:
    """Serialize `thub` management commands so their pending-operation files cannot race."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(data_dir / ".management.lock", blocking=True):
        yield


class HubRequestError(Exception):
    """A failed call to the running hub; ``status`` is 0 when the hub could not be reached."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# HTTP statuses that mean the hub definitively refused the request without changing anything.
_REJECTED = frozenset({400, 404, 409, 422})


def _request(
    port: int, token: str, method: str, path: str, body: dict[str, Any] | None = None, key: str | None = None
) -> Any:
    """Call the hub REST API at 127.0.0.1 as the bearer ``token`` (sent in a header, never in argv)."""
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if key is not None:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        message = exc.reason
        with suppress(ValueError, KeyError, TypeError):
            message = json.load(exc)["message"]
        raise HubRequestError(exc.code, str(message)) from None
    except urllib.error.URLError as exc:
        raise HubRequestError(
            0, f"cannot reach the hub at 127.0.0.1:{port} ({exc.reason}); is `thub serve` running?"
        ) from None


def _confirm_token_is_live(port: int, token: str) -> None:
    """Fail unless the hub still accepts ``token``.

    A replayed issuance never reinstates a token, so if the node was rotated or revoked after the
    issuance began, the pending token is dead and must not be written out as the node token.
    """
    try:
        _request(port, token, "GET", "/tasks")
    except HubRequestError as exc:
        if exc.status == 401:
            raise HubRequestError(
                409,
                "the issued token is no longer valid: the node token was replaced or revoked "
                "after this issuance began; run the command again",
            ) from None
        if exc.status != 403:
            raise


def _report_request_error(exc: HubRequestError) -> int:
    if exc.status == 401:
        print("error: HUB_TOKEN is not a valid token", file=sys.stderr)
    elif exc.status == 403:
        print(f"error: forbidden: {exc.message}", file=sys.stderr)
    else:
        print(f"error: {exc.message}", file=sys.stderr)
    return 2


def _run_pending(
    directory: Path,
    label: str,
    request: dict[str, Any],
    with_token: bool,
    action: Callable[[dict[str, Any]], None],
) -> None:
    """Run ``action`` with a durable pending record so a retry replays the same hub operation.

    The record (0600, under the 0700 data directory) holds the idempotency key and, for a token
    issuance, the client-generated plaintext token. It is named after the request, written and
    synced before the first call to the hub, and reused by a retry of the same request. It is
    removed once ``action`` finishes or the hub definitively rejects the request; after any other
    failure (hub unreachable, timeout, credential problem) it is kept so the retry is safe.
    """
    digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:16]
    path = directory / f"{label}-{digest}.json"
    if path.exists():
        try:
            pending = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(pending["key"], str) or (with_token and not isinstance(pending["token"], str)):
                raise TypeError
        except ValueError, KeyError, TypeError:
            raise ValueError(f"pending operation file {path} is damaged; delete it and retry") from None
    else:
        pending = {"key": secrets.token_hex(32)}
        if with_token:
            pending["token"] = generate_token()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            _write_secret(temporary, json.dumps(pending))
            os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        fsync_directory(directory)
    try:
        action(pending)
    except HubRequestError as exc:
        if exc.status in _REJECTED:
            path.unlink(missing_ok=True)
        raise
    path.unlink(missing_ok=True)
    fsync_directory(directory)


def _init_main(args: argparse.Namespace) -> int:
    """Run `thub init`: data folder, database, built-in nodes, owner-only token files, runner config."""
    try:
        settings = load_settings(cli={"data_dir": args.data_dir, "project_dir": args.project_dir})
        layout = Layout.from_home(default_home())
        tokens_dir = args.tokens_dir if args.tokens_dir is not None else layout.tokens
        layout.create()
        ensure_private_dir(tokens_dir)
        settings.prepare_data_dir()
        with _process_lock(settings.data_dir), Store(settings.data_dir / DB_FILENAME) as store:
            clock, ids = SystemClock(), IdFactory()
            migrate(store, ids, clock, backup_dir=settings.data_dir / "backups")

            def deliver(tokens: dict[str, str]) -> None:
                for identity, token in tokens.items():
                    write_secret_file(tokens_dir / f"{identity}.token", f"{token}\n".encode())

            result = NodeService(store, clock, ids).bootstrap(deliver)
        for identity in result.created:
            print(f"created node {identity}")
        if result.issued:
            print(f"wrote {len(result.issued)} token(s) to {tokens_dir}")
        else:
            print("tokens already issued")
        _init_files(layout, settings, args.workdir_root or [Path.cwd()])
        return 0
    except (SettingsError, MigrationError, DomainError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


_PROJECT_DIR_LINE = re.compile(r"^project_dir\s*=.*$", re.MULTILINE)


def _persist_project_dir(path: Path, project_dir: Path) -> None:
    """Record ``project_dir`` in the hub settings file, keeping any other line the owner wrote there."""
    line = f"project_dir = {json.dumps(str(project_dir))}"
    if not path.exists():
        path.write_text(line + "\n", encoding="utf-8")
        print(f"wrote {path}")
        return
    text = path.read_text(encoding="utf-8")
    try:
        current = tomllib.loads(text).get("project_dir")
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"cannot read {path}: {exc}") from exc
    if current == str(project_dir):
        return
    if _PROJECT_DIR_LINE.search(text):
        text = _PROJECT_DIR_LINE.sub(lambda _match: line, text, count=1)
    else:
        text = f"{line}\n{text}"
    try:
        tomllib.loads(text)  # the result must still parse; nothing is written otherwise
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"{path}: the project_dir line could not be written ({exc})") from exc
    path.write_text(text, encoding="utf-8")
    print(f"updated project_dir in {path}")


def _init_files(layout: Layout, settings: HubSettings, roots: Sequence[Path]) -> None:
    """Write the hub settings file and the runner configuration unless they already exist.

    The hub settings file lives in the data folder (``hub/hub.toml``), so every later command finds
    the project from any working directory. A given project directory replaces the recorded one.
    """
    if settings.project_dir is not None:
        _persist_project_dir(layout.hub_config, settings.project_dir)
    if layout.runner_config.exists():
        print(f"kept existing {layout.runner_config}")
        return
    text, left_out = runner_config_text(layout, settings.port, [root.resolve() for root in roots])
    layout.runner_config.write_text(text, encoding="utf-8")
    print(f"wrote {layout.runner_config}")
    for message in left_out:
        print(message)


def _owner_token(data_dir: Path) -> str:
    """The owner token for commands that run as the machine's owner: ``HUB_TOKEN`` when set (an override),
    otherwise the file ``thub init`` wrote in the data home. Empty when neither exists; never printed."""
    from_env = os.environ.get("HUB_TOKEN", "").strip()
    if from_env:
        return from_env
    try:
        path = owner_token_file(data_dir)
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def _require_owner_token(data_dir: Path) -> str:
    """Return the owner token, or print an error with the expected path and return empty."""
    token = _owner_token(data_dir)
    if not token:
        path = owner_token_file(data_dir)
        print(
            f"error: set HUB_TOKEN to the owner token, or run `thub init` (it writes {path})",
            file=sys.stderr,
        )
    return token


def _issue_app_token(port: int, data_dir: Path, app: str, provider: str, token_path: Path) -> None:
    """Issue the app's credential once: the token is generated here and only its hash is sent."""
    raw_token = _owner_token(data_dir)
    if not raw_token:
        raise ValueError(
            f"no owner token: run `thub init` (it writes {owner_token_file(data_dir)}) or set HUB_TOKEN"
        )
    body = {"app": app, "provider": provider}

    def issue(pending: dict[str, Any]) -> None:
        verifier = hash_token(pending["token"])
        _request(port, raw_token, "POST", "/app-credentials", {**body, "verifier": verifier}, pending["key"])
        _write_secret_atomic(token_path, pending["token"] + "\n")

    _run_pending(data_dir / "pending", f"app-credential-{app}", body, True, issue)


def _token_is_registered(port: int, token: str, app: str) -> bool:
    """Whether ``token`` is the live credential of ``app`` itself, as the hub sees it.

    The hub hashes the presented token, finds the active credential row and says which gateway
    identity it acts for. A 401 means the token is revoked, rotated or unknown. Any other identity
    (a node or run token, or another app's credential) is not this app's credential. An unreachable
    hub raises.
    """
    try:
        who = _request(port, token, "GET", "/app-credentials/self")
    except HubRequestError as exc:
        if exc.status == 401:
            return False
        raise
    return (
        isinstance(who, dict)
        and who.get("identity") == gateway_identity(app)
        and who.get("kind") == "gateway"
        and who.get("app_credential") is True
    )


def _settings_for(data_dir: Path | None) -> HubSettings:
    """The settings as `thub up` sees them: the data folder's hub.toml, whatever the working directory."""
    base = data_dir if data_dir is not None else default_home() / "hub"
    return load_settings(cli={"data_dir": data_dir}, cwd=base)


def _connect_app(settings: HubSettings, target: Target, *, dry_run: bool) -> list[str]:
    """Bring one app's registration up to date and return the lines to show; raises on failure.

    The token file is reused only when the hub still registers its token; otherwise a new credential
    is issued (it rotates the old one). Nothing is written when a step fails, so a failed run leaves
    the client config as it was.
    """
    app = target.app
    change = plan_change(
        target,
        mcp_url(settings.port),
        client_timeout_seconds(settings.inbox_wait_max_seconds),
        data_dir=settings.data_dir,
    )
    token_path = token_file(settings.data_dir, app)
    if dry_run:
        plan = [f"would {change.action} {target.path}", *(f"would {note}" for note in change.notes)]
        if token_path.exists():
            plan.append(f"would reuse the token in {token_path} if the hub still registers it")
        else:
            plan.append(f"would issue the credential of {app} and write its token to {token_path}")
        return plan
    lines: list[str] = []
    token = token_path.read_text(encoding="utf-8").strip() if token_path.exists() else ""
    if token and _token_is_registered(settings.port, token, app):
        lines.append(f"token for {app} is registered; reusing {token_path}")
    else:
        if token_path.exists():
            lines.append(f"token for {app} is no longer registered with the hub; issuing a new one")
        _issue_app_token(settings.port, settings.data_dir, app, target.provider, token_path)
        lines.append(f"wrote token for {app} to {token_path}")
    apply_change(change)
    lines.append(f"{change.action} {target.path}")
    lines.extend(change.notes)
    return lines


def _connect_main(args: argparse.Namespace) -> int:
    """Run `thub connect <app>`: register the hub with the app's client, issuing its credential when needed.

    Re-running is safe: a token file the hub still registers is reused and an unchanged config is left
    alone. ``--dry-run`` reads the files and prints the plan; it contacts no hub and writes nothing.
    """
    try:
        settings = _settings_for(args.data_dir)
        target = load_targets(args.targets).get(args.app)
        if target is None:
            raise ConnectError(f"no target named {args.app!r} in {args.targets or 'the packaged targets'}")
        for line in _connect_app(settings, target, dry_run=args.dry_run):
            print(line)
        if not args.dry_run:
            print(f"next: start {args.app} and call the hub's session_join with your role")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, ConnectError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _packaged_msix_packages() -> list[str]:
    """The MSIX package prefixes of the packaged connect targets, for `thub doctor`."""
    try:
        targets = load_targets()
    except ConnectError:
        return []
    packages: list[str] = []
    for target in targets.values():
        if target.msix_package is not None:
            packages.append(target.msix_package)
    return packages


def _connect_packaged_targets(settings: HubSettings) -> list[str]:
    """`thub up` connects the packaged targets; a broken target file is reported, not fatal."""
    try:
        targets = load_targets()
    except ConnectError as exc:
        return [f"warning: client connections skipped: {exc}"]
    return _connect_targets(settings, targets)


def _connect_targets(settings: HubSettings, targets: Mapping[str, Target]) -> list[str]:
    """Connect every target for `thub up`: idempotent, and one failing app does not stop the others.

    A failure is returned as a ``warning:`` line naming the app, so the start-up shows what is not
    connected. Tokens are never printed.
    """
    lines: list[str] = []
    for app, target in targets.items():
        try:
            lines.extend(f"{app}: {line}" for line in _connect_app(settings, target, dry_run=False))
        except HubRequestError as exc:
            lines.append(f"warning: {app} is not connected: {exc.message}")
        except (ConnectError, OSError, ValueError) as exc:
            lines.append(f"warning: {app} is not connected: {exc}")
    return lines


def _read_app_token(data_dir: Path, app: str) -> str:
    path = token_file(data_dir, app)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ValueError(f"no token for {app} at {path}; run `thub connect {app}` first") from None
    if not token:
        raise ValueError(f"the token file {path} is empty; run `thub token revoke --app {app}` then connect")
    return token


def _app_header_main(args: argparse.Namespace) -> int:
    """Run `thub app-header <app>`: print the bearer header a client's helper command sends."""
    try:
        settings = _settings_for(args.data_dir)
        print(json.dumps({"Authorization": f"Bearer {_read_app_token(settings.data_dir, args.app)}"}))
        return 0
    except (SettingsError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _bridge_main(args: argparse.Namespace) -> int:
    """Run `thub bridge <app>`: relay stdio MCP messages to the hub for clients that need stdio."""
    try:
        settings = _settings_for(args.data_dir)
        relay(
            sys.stdin,
            sys.stdout,
            mcp_url(settings.port),
            _read_app_token(settings.data_dir, args.app),
            client_timeout_seconds(settings.inbox_wait_max_seconds),
        )
        return 0
    except (SettingsError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _session_main(args: argparse.Namespace) -> int:
    """Run `thub session list|end` as the owner (HUB_TOKEN, else owner token file)."""
    try:
        settings = _settings_for(args.data_dir)
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        if args.session_command == "list":
            for row in _request(settings.port, raw_token, "GET", "/bindings"):
                print(f"{row['address']}\t{row['role']}\t{row['provider']}\t{row['last_seen_at']}")
            return 0
        body = {"address": args.address}
        ended: dict[str, Any] = {}

        def end(pending: dict[str, Any]) -> None:
            ended.update(_request(settings.port, raw_token, "POST", "/bindings/end", body, pending["key"]))

        _run_pending(
            settings.data_dir / "pending", f"session-end-{_file_stem(args.address)}", body, False, end
        )
        print(f"ended the session of {args.address}")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _app_revoke_main(args: argparse.Namespace) -> int:
    """Run `thub token revoke --app <app>`: revoke the app's credential and end its sessions."""
    try:
        check_app_name(args.app)
        settings = _settings_for(args.data_dir)
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        revoked: dict[str, Any] = {}

        def revoke(pending: dict[str, Any]) -> None:
            path = f"/app-credentials/{args.app}/revoke"
            revoked.update(_request(settings.port, raw_token, "POST", path, None, pending["key"]))

        _run_pending(
            settings.data_dir / "pending", f"app-revoke-{args.app}", {"app": args.app}, False, revoke
        )
        token_file(settings.data_dir, args.app).unlink(missing_ok=True)
        print(f"revoked {revoked['revoked']} credential(s) of {args.app}")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _auth_main(args: argparse.Namespace) -> int:
    """Run `thub node create` and `thub token issue|revoke` through REST as the HUB_TOKEN node."""
    if args.subcommand == "token" and args.token_command == "revoke" and args.app is not None:
        return _app_revoke_main(args)
    try:
        participant = args.subcommand == "node" and args.project is not None
        if participant:
            if args.name is None or args.role is None or args.identity is not None:
                raise ValueError("a participant needs --project, --name and --role (and no --identity)")
            identity = f"{args.project}/{args.name}"
        else:
            if args.subcommand == "node" and (args.identity is None or args.kind is None):
                raise ValueError("give --identity and --kind, or --project, --name and --role")
            if args.identity is None:
                raise ValueError("give --identity (or --app to revoke an app credential)")
            identity = args.identity
        if not _IDENTITY_RE.fullmatch(identity):
            raise ValueError("invalid node identity")
        settings = _settings_for(args.data_dir)
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        pending_dir = settings.data_dir / "pending"
        if participant:
            participant_body = {
                "project": args.project,
                "name": args.name,
                "role": args.role,
                "provider": args.provider,
            }
            made: dict[str, Any] = {}

            def make(pending: dict[str, Any]) -> None:
                made.update(
                    _request(
                        settings.port, raw_token, "POST", "/participants", participant_body, pending["key"]
                    )
                )

            _run_pending(pending_dir, f"node-{_file_stem(identity)}", participant_body, False, make)
            print(f"created participant {made['identity']} ({made['kind']})")
            return 0
        if args.subcommand == "node":
            body = {
                "identity": args.identity,
                "kind": args.kind,
                "provider": args.provider,
                "role": args.role,
            }
            created: dict[str, Any] = {}

            def create(pending: dict[str, Any]) -> None:
                created.update(_request(settings.port, raw_token, "POST", "/nodes", body, pending["key"]))

            _run_pending(pending_dir, f"node-{_file_stem(identity)}", body, False, create)
            print(f"created node {created['identity']} ({created['kind']})")
            return 0
        nodes = _request(settings.port, raw_token, "GET", "/nodes")
        target = next((n for n in nodes if n["identity"] == identity), None)
        if target is None:
            raise ValueError(f"node {identity!r} not found")
        endpoint = f"/nodes/{target['id']}/token"
        label = f"token-{_file_stem(identity)}-{args.token_command}"
        request = {"node_id": target["id"], "command": args.token_command}
        if args.token_command == "revoke":

            def revoke(pending: dict[str, Any]) -> None:
                _request(settings.port, raw_token, "DELETE", endpoint, key=pending["key"])

            _run_pending(pending_dir, label, request, False, revoke)
            print(f"revoked token of {identity}")
            return 0
        path = settings.data_dir / "tokens" / f"{_file_stem(identity)}.token"

        def issue(pending: dict[str, Any]) -> None:
            verifier = {"verifier": hash_token(pending["token"])}
            _request(settings.port, raw_token, "POST", endpoint, verifier, pending["key"])
            _confirm_token_is_live(settings.port, pending["token"])
            _write_secret_atomic(path, pending["token"] + "\n")

        _run_pending(pending_dir, label, request, True, issue)
        print(f"wrote token for {identity} to {path}")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _deliveries_main(data_dir: Path | None) -> int:
    """Run `thub deliveries status`: delivery counts per recipient and state."""
    try:
        settings = load_settings(cli={"data_dir": data_dir})
        db_path = settings.data_dir / DB_FILENAME
        if not db_path.exists():
            print(f"error: database does not exist at {db_path}", file=sys.stderr)
            return 2
        with Store(db_path) as store:
            counts = DeliveryService(store, SystemClock(), IdFactory()).status()
        for (identity, state), count in counts.items():
            print(f"{identity} {state} {count}")
        if not counts:
            print("no deliveries")
        return 0
    except (SettingsError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _project_main(args: argparse.Namespace, settings: HubSettings) -> int:
    """Run `thub project list|update|remove` as the owner (``HUB_TOKEN``, else the owner token file)."""
    raw_token = _require_owner_token(settings.data_dir)
    if not raw_token:
        return 2
    command = args.project_command
    if command == "list":
        query = "?include_retired=true" if args.include_retired else ""
        projects = _request(settings.port, raw_token, "GET", f"/projects{query}")
        for project in projects:
            print(
                f"{project['name']} v{project['version']} {project['state']} "
                f"{project['root'] or project['repo_path'] or '-'}"
            )
        if not projects:
            print("no projects")
        return 0
    name = urllib.parse.quote(args.name, safe="")
    pending_dir = settings.data_dir / "pending"
    result: dict[str, Any] = {}
    if command == "update":
        body = {"project_dir": str(args.project_dir.resolve()), "expected_version": args.expected_version}

        def update(pending: dict[str, Any]) -> None:
            result.update(
                _request(settings.port, raw_token, "PUT", f"/projects/{name}", body, pending["key"])
            )

        _run_pending(pending_dir, f"project-update-{_file_stem(args.name)}", body, False, update)
        verb = "moved" if result["changed"] else "unchanged"
        print(f"{verb}: {result['name']} v{result['version']} {result['root']}")
        return 0

    def remove(pending: dict[str, Any]) -> None:
        result.update(
            _request(
                settings.port,
                raw_token,
                "DELETE",
                f"/projects/{name}?expected_version={args.expected_version}",
                None,
                pending["key"],
            )
        )

    request = {"project": args.name, "expected_version": args.expected_version}
    _run_pending(pending_dir, f"project-remove-{_file_stem(args.name)}", request, False, remove)
    print(f"retired project {args.name} (now {result['name']}, v{result['version']})")
    return 0


def _messenger_main(args: argparse.Namespace) -> int:
    """Run `thub project list` and `thub participants` through REST as the HUB_TOKEN or owner node."""
    try:
        settings = _settings_for(args.data_dir)
        if args.subcommand == "project":
            return _project_main(args, settings)
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        query = f"?project={urllib.parse.quote(args.project, safe='')}"
        if args.include_retired:
            query += "&include_retired=true"
        participants = _request(settings.port, raw_token, "GET", f"/participants{query}")
        for item in participants:
            print(
                f"{item['address']} {item['role'] or '-'} {item['kind']} {item['mode']} "
                f"{item['status']} pending={item['pending']}"
            )
        if not participants:
            print("no participants")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _bind_main(args: argparse.Namespace) -> int:
    """Run `thub agent bind`: give a node an agent row through REST as the HUB_TOKEN or owner node."""
    try:
        settings = _settings_for(args.data_dir)
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        body = {
            "identity": args.identity,
            "profile": args.profile,
            "mode": args.mode,
            "runner": args.runner,
            "workdir": args.workdir,
            "role": args.role,
        }
        bound: dict[str, Any] = {}

        def bind(pending: dict[str, Any]) -> None:
            bound.update(_request(settings.port, raw_token, "POST", "/agents/bind", body, pending["key"]))

        _run_pending(settings.data_dir / "pending", f"agent-bind-{args.identity}", body, False, bind)
        print(f"bound {bound['identity']} as an agent (profile {bound['profile']}, mode {bound['mode']})")
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _target_text(agent: dict[str, Any]) -> str:
    """How a participant runs: its catalog profile, or the provider, model and effort it named."""
    if agent.get("model") is not None:
        return f"{agent['provider']} {agent['model']} {agent['effort']}"
    return f"profile {agent['profile']}"


def _participant_add_main(args: argparse.Namespace) -> int:
    """Run `thub participant add`: add a headless participant through REST as the HUB_TOKEN or owner node."""
    try:
        settings = _settings_for(args.data_dir)
        raw_token = _owner_token(settings.data_dir)
        if not raw_token:
            print(
                f"error: no token: run `thub init` (it writes {owner_token_file(settings.data_dir)}) "
                "or set HUB_TOKEN to the owner token or the token of a manage participant",
                file=sys.stderr,
            )
            return 2
        body = {
            "project": args.project,
            "name": args.name,
            "role": args.role,
            "runner": args.runner,
            "workdir": args.workdir,
            "approval": args.approval,
            "max_turn_minutes": args.max_turn_minutes,
            "session_policy": args.session_policy,
        }
        for field in ("profile", "provider", "model", "effort"):
            if getattr(args, field) is not None:
                body[field] = getattr(args, field)
        added: dict[str, Any] = {}

        def add(pending: dict[str, Any]) -> None:
            added.update(
                _request(settings.port, raw_token, "POST", "/participants/headless", body, pending["key"])
            )

        label = f"participant-add-{_file_stem(args.project)}-{_file_stem(args.name)}"
        _run_pending(settings.data_dir / "pending", label, body, False, add)
        print(
            f"added headless participant {added['identity']} (role {added['role']}, "
            f"{_target_text(added)}, approval {added['approval']}, session {added['session_policy']})"
        )
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _agent_main(args: argparse.Namespace) -> int:
    """Run `thub agent add`, `thub agent bind` and `thub agent env`."""
    if not _IDENTITY_RE.fullmatch(args.identity):
        print("error: invalid node identity", file=sys.stderr)
        return 2
    tokens_dir = (
        args.tokens_dir if getattr(args, "tokens_dir", None) is not None else default_home() / "tokens"
    )
    token_path = tokens_dir / args.identity

    if args.agent_command == "env":
        print(f'export AGENT_HUB_TOKEN="$(cat {token_path})"')
        return 0

    if args.agent_command == "bind":
        return _bind_main(args)

    assert args.agent_command == "add"
    try:
        settings = load_settings(cli={"data_dir": args.data_dir, "project_dir": args.project_dir})
        raw_token = _require_owner_token(settings.data_dir)
        if not raw_token:
            return 2
        body = {"identity": args.identity, "kind": args.kind, "provider": args.provider, "role": args.role}

        def add(pending: dict[str, Any]) -> None:
            node = _request(settings.port, raw_token, "POST", "/nodes", body, pending["key"])
            verifier = {"verifier": hash_token(pending["token"])}
            _request(settings.port, raw_token, "POST", f"/nodes/{node['id']}/token", verifier, pending["key"])
            _confirm_token_is_live(settings.port, pending["token"])
            _write_secret_atomic(token_path, pending["token"] + "\n")

        _run_pending(settings.data_dir / "pending", f"agent-{args.identity}", body, True, add)
        print(f"wrote token for {args.identity} to {token_path}")
        print()
        print("# Client configuration snippets:")
        print(f"# .mcp.json (URL: http://127.0.0.1:{settings.port}/mcp)")
        print(
            json.dumps(
                {
                    "type": "http",
                    "url": f"http://127.0.0.1:{settings.port}/mcp",
                    "headers": {"Authorization": "Bearer ${AGENT_HUB_TOKEN}"},
                },
                indent=2,
            )
        )
        print()
        print("# config.toml:")
        print("[mcp_servers.agent_hub]")
        print(f'url = "http://127.0.0.1:{settings.port}/mcp"')
        print('bearer_token_env_var = "AGENT_HUB_TOKEN"')
        print()
        print("# MCP config:")
        print(
            json.dumps(
                {
                    "serverUrl": f"http://127.0.0.1:{settings.port}/mcp",
                    "headers": {"Authorization": "Bearer ${AGENT_HUB_TOKEN}"},
                },
                indent=2,
            )
        )
        return 0
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, DomainError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _db_main(command: str, data_dir: Path | None) -> int:
    """Run `thub db migrate|status`; errors print `error: ...` and return 2."""
    try:
        settings = load_settings(cli={"data_dir": data_dir})
        db_path = settings.data_dir / DB_FILENAME
        if command == "migrate":
            settings.prepare_data_dir()
            with Store(db_path) as store:
                report = migrate(store, IdFactory(), SystemClock(), backup_dir=settings.data_dir / "backups")
                names = {m.version: m.name for m in discover_migrations()}
            for version in report.applied:
                print(f"applied {version:04d} {names[version]}")
            if not report.applied:
                print(f"up to date (version {report.schema_version})")
            return 0
        if db_path.exists():
            with Store(db_path) as store:
                status = schema_status(store)
        else:
            status = empty_status()
        print(f"version {status.version}")
        for applied in status.applied:
            print(
                f"applied {applied.version:04d} {applied.name} {applied.sha256_prefix} {applied.applied_at}"
            )
        if status.pending:
            print("pending: " + ", ".join(f"{m.version:04d} {m.name}" for m in status.pending))
        else:
            print("pending: none")
        for problem in status.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 0 if status.integrity_ok else 2
    except (SettingsError, MigrationError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _catalog_files_text(project_dir: Path) -> dict[str, str]:
    """The catalog directory as file texts: the YAML files that exist, and every card."""
    files: dict[str, str] = {}
    for name in YAML_FILES:
        path = project_dir / name
        if path.is_file():
            files[name] = path.read_text(encoding="utf-8")
    cards_dir = project_dir / "cards"
    if cards_dir.is_dir():
        for card in sorted(cards_dir.iterdir()):
            if card.is_file():
                files[f"cards/{card.name}"] = card.read_text(encoding="utf-8")
    return files


def _catalog_import(project_dir: Path, settings: HubSettings, note: str) -> int:
    """Bootstrap an empty hub from the directory, or apply the directory to a running hub as owner."""
    db_path = settings.data_dir / DB_FILENAME
    has_catalog = False
    if db_path.exists():
        with Store(db_path) as store:
            has_catalog = store_has_catalog(store)
    if not has_catalog:
        with _process_lock(settings.data_dir), Store(db_path) as store:
            status = schema_status(store)
            if status.pending or not status.integrity_ok:
                print(
                    "error: database needs `thub db migrate` before a catalog can be imported",
                    file=sys.stderr,
                )
                return 2
            bootstrap_catalog(store, SystemClock(), IdFactory(SystemClock()), project_dir)
        print("imported catalog version 1 (bootstrap)")
        return 0

    token = _require_owner_token(settings.data_dir)
    if not token:
        return 2
    live = _request(settings.port, token, "GET", "/catalog")
    files: dict[str, str | None] = dict(_catalog_files_text(project_dir))
    for path in live["files"]:
        if path.startswith("cards/") and path not in files:
            files[path] = None
    result = _request(
        settings.port,
        token,
        "POST",
        "/catalog/apply",
        {"files": files, "expected_sha256": live["sha256"], "note": note},
        IdFactory(SystemClock()).new(),
    )
    if result["changed"]:
        print(f"applied catalog version {result['version']} {result['sha256']}")
    else:
        print(f"no change; catalog version {result['version']} {result['sha256']}")
    return 0


def _catalog_export(project_dir: Path, settings: HubSettings) -> int:
    """Write the live catalog from a running hub back to its YAML files and cards."""
    token = _require_owner_token(settings.data_dir)
    if not token:
        return 2
    live = _request(settings.port, token, "GET", "/catalog")
    for path, text in live["files"].items():
        target = project_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    print(f"exported catalog version {live['version']} to {project_dir} ({len(live['files'])} files)")
    return 0


def _catalog_main(args: argparse.Namespace) -> int:
    """`thub catalog convert|import|export`."""
    try:
        if args.catalog_command == "convert":
            written = convert_v1_catalog(args.project_dir.resolve())
            print("converted to catalog version 2: " + ", ".join(written))
            return 0
        settings = load_settings(cli={"data_dir": args.data_dir})
        if args.catalog_command == "import":
            return _catalog_import(args.project_dir.resolve(), settings, args.note)
        return _catalog_export(args.project_dir, settings)
    except ConvertError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ConfigError as exc:
        for issue in exc.issues:
            print(issue.format(), file=sys.stderr)
        return 2
    except HubRequestError as exc:
        return _report_request_error(exc)
    except (SettingsError, MigrationError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def hubctl_main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point for thub."""
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    if raw_argv and raw_argv[0] == "serve":
        return serve_main(raw_argv[1:])
    if raw_argv and raw_argv[0] == "runner":
        return runner_main(raw_argv[1:])

    parser = argparse.ArgumentParser(prog="thub", description="Trishul Agent Hub CLI")
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    validate_parser = subparsers.add_parser("validate", help="Validate a project configuration directory")
    validate_parser.add_argument("project_dir", type=str, help="Path to project configuration directory")

    db_parser = subparsers.add_parser("db", help="Database migrations")
    db_sub = db_parser.add_subparsers(dest="db_command", required=True)
    for db_name, db_help in (("migrate", "Apply pending migrations"), ("status", "Show schema status")):
        db_cmd = db_sub.add_parser(db_name, help=db_help)
        db_cmd.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")

    artifacts_parser = subparsers.add_parser("artifacts", help="Artifact store management")
    artifacts_sub = artifacts_parser.add_subparsers(dest="artifacts_command", required=True)
    gc_cmd = artifacts_sub.add_parser("gc", help="List and remove orphan artifacts")
    gc_cmd.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")

    catalog_parser = subparsers.add_parser("catalog", help="Catalog convert, import and export")
    catalog_sub = catalog_parser.add_subparsers(dest="catalog_command", required=True)
    catalog_convert = catalog_sub.add_parser(
        "convert", help="Convert a version 1 catalog to version 2 in place"
    )
    catalog_convert.add_argument("project_dir", type=Path, help="Version 1 catalog directory")
    for catalog_name, catalog_help in (
        ("import", "Bootstrap an empty hub, or apply the directory to a running hub as owner"),
        ("export", "Write the live catalog from a running hub to its files"),
    ):
        catalog_cmd = catalog_sub.add_parser(catalog_name, help=catalog_help)
        catalog_cmd.add_argument("project_dir", type=Path, help="Catalog directory")
        catalog_cmd.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")
        if catalog_name == "import":
            catalog_cmd.add_argument("--note", default="import", help="Note stored with the new version")

    init_parser = subparsers.add_parser(
        "init", help="Create the data folder, built-in nodes, token files and the runner configuration"
    )
    init_parser.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")
    init_parser.add_argument("--tokens-dir", type=Path, default=None, help="Where to write the token files")
    init_parser.add_argument(
        "--project-dir",
        type=Path,
        default=None,
        help="Optional project configuration folder to serve (default: the built-in configuration)",
    )
    init_parser.add_argument(
        "--workdir-root",
        type=Path,
        action="append",
        default=None,
        help="Folder holding the agents' workdirs (repeatable; default: the current directory)",
    )

    up_parser = subparsers.add_parser("up", help="Start local messaging in the background")
    up_parser.add_argument("--connect-apps", action="store_true", help="Opt in to MCP registration")
    up_parser.add_argument("--runner", action="store_true", help="Opt in to the headless runner")
    up_parser.add_argument(
        "--allow-unverified-adapters", action="store_true", help="Allow experimental adapters (with --runner)"
    )
    down_parser = subparsers.add_parser("down", help="Stop the runner and the hub")
    down_parser.add_argument(
        "--timeout", type=float, default=20.0, help="Seconds to wait for a graceful stop before terminating"
    )
    status_parser = subparsers.add_parser("status", help="Show hub, runner and health")
    status_parser.add_argument("--runner", action="store_true", help="Require the runner to be running")
    doctor_parser = subparsers.add_parser("doctor", help="Check hub; optionally runner and providers")
    doctor_parser.add_argument("--runner", action="store_true", help="Check runner and provider CLIs")
    # `serve` and `runner` take their own flags: dispatched before parsing, listed here for --help.
    subparsers.add_parser("serve", help="Run the hub in the foreground (see `thub serve --help`)")
    subparsers.add_parser("runner", help="Run the runner in the foreground (see `thub runner --help`)")

    deliveries_parser = subparsers.add_parser("deliveries", help="Message delivery inspection")
    deliveries_sub = deliveries_parser.add_subparsers(dest="deliveries_command", required=True)
    deliveries_status = deliveries_sub.add_parser("status", help="Delivery counts per recipient and state")
    deliveries_status.add_argument(
        "--data-dir", type=Path, default=None, help="Path to runtime data directory"
    )

    node_parser = subparsers.add_parser(
        "node", help="Node management (owner token: HUB_TOKEN, or tokens/owner.token)"
    )
    node_sub = node_parser.add_subparsers(dest="node_command", required=True)
    node_create = node_sub.add_parser("create", help="Create a node")
    node_create.add_argument("--data-dir", type=Path, default=None)
    node_create.add_argument("--project-dir", type=Path, default=None)
    node_create.add_argument("--identity", default=None, help="Node identity (a node without a project)")
    node_create.add_argument("--kind", default=None, help="Node kind (with --identity)")
    node_create.add_argument("--provider", default=None)
    node_create.add_argument("--role", default=None)
    node_create.add_argument("--project", default=None, help="Project of a new participant")
    node_create.add_argument("--name", default=None, help="Name of a new participant in its project")

    token_parser = subparsers.add_parser(
        "token", help="Token management (owner token: HUB_TOKEN, or tokens/owner.token)"
    )
    token_sub = token_parser.add_subparsers(dest="token_command", required=True)
    for token_name, token_help in (
        ("issue", "Issue or rotate a node token"),
        ("revoke", "Revoke a node token"),
    ):
        token_cmd = token_sub.add_parser(token_name, help=token_help)
        token_cmd.add_argument("--data-dir", type=Path, default=None)
        token_cmd.add_argument("--identity", default=None, help="Node identity, or project/name")
        if token_name == "revoke":
            token_cmd.add_argument(
                "--app", default=None, help="Revoke the app credential of this app instead"
            )

    connect_parser = subparsers.add_parser("connect", help="Register the hub with a client app, once per app")
    connect_parser.add_argument("app", help="The app name, as listed in the connect targets")
    connect_parser.add_argument("--dry-run", action="store_true", help="Show the plan; contact nothing")
    connect_parser.add_argument("--targets", type=Path, default=None, help="Connect targets (YAML)")
    connect_parser.add_argument("--data-dir", type=Path, default=None)

    app_header_parser = subparsers.add_parser("app-header", help="Print an app's bearer header (for helpers)")
    app_header_parser.add_argument("app")
    app_header_parser.add_argument("--data-dir", type=Path, default=None)

    bridge_parser = subparsers.add_parser("bridge", help="Relay stdio MCP messages to the hub for an app")
    bridge_parser.add_argument("app")
    bridge_parser.add_argument("--data-dir", type=Path, default=None)

    session_parser = subparsers.add_parser(
        "session", help="Chat sessions (owner token: HUB_TOKEN, or tokens/owner.token)"
    )
    session_sub = session_parser.add_subparsers(dest="session_command", required=True)
    session_list = session_sub.add_parser("list", help="List open sessions")
    session_list.add_argument("--data-dir", type=Path, default=None)
    session_end = session_sub.add_parser("end", help="End the session of a participant address")
    session_end.add_argument("address", help="project/name")
    session_end.add_argument("--data-dir", type=Path, default=None)

    project_parser = subparsers.add_parser(
        "project", help="Projects (owner token: HUB_TOKEN, or tokens/owner.token)"
    )
    project_sub = project_parser.add_subparsers(dest="project_command", required=True)
    project_list = project_sub.add_parser("list", help="List the registered projects")
    project_list.add_argument("--include-retired", action="store_true")
    project_list.add_argument("--data-dir", type=Path, default=None)
    project_update = project_sub.add_parser("update", help="Move a project to another root")
    project_update.add_argument("name", help="Project name")
    project_update.add_argument("--project-dir", type=Path, required=True, help="Folder inside the new root")
    project_update.add_argument("--expected-version", type=int, required=True, help="From `project list`")
    project_update.add_argument("--data-dir", type=Path, default=None)
    project_remove = project_sub.add_parser(
        "remove", help="Retire a project (refused while it has participants or open tasks)"
    )
    project_remove.add_argument("name", help="Project name")
    project_remove.add_argument("--expected-version", type=int, required=True, help="From `project list`")
    project_remove.add_argument("--data-dir", type=Path, default=None)

    participants_parser = subparsers.add_parser(
        "participants", help="List the participants of a project (token: HUB_TOKEN, or tokens/owner.token)"
    )
    participants_parser.add_argument("--project", required=True)
    participants_parser.add_argument("--include-retired", action="store_true")
    participants_parser.add_argument("--data-dir", type=Path, default=None)

    participant_parser = subparsers.add_parser(
        "participant", help="Headless participants (token: HUB_TOKEN, or tokens/owner.token)"
    )
    participant_sub = participant_parser.add_subparsers(dest="participant_command", required=True)
    participant_add = participant_sub.add_parser(
        "add", help="Add a headless participant that the runner starts when it has mail"
    )
    participant_add.add_argument("--project", required=True, help="Project name")
    participant_add.add_argument(
        "--name", required=True, help="Participant name; the address is project/name"
    )
    participant_add.add_argument("--role", required=True, help="A role of the project")
    participant_add.add_argument(
        "--profile",
        default=None,
        help="Profile name from the catalog (or give --provider, --model, --effort)",
    )
    participant_add.add_argument("--provider", default=None, help="Provider from the catalog (no profile)")
    participant_add.add_argument("--model", default=None, help="Model of that provider, by catalog key or id")
    participant_add.add_argument("--effort", default=None, help="Effort the model allows (low, medium, high)")
    participant_add.add_argument("--runner", required=True, help="Identity of the runtime node that runs it")
    participant_add.add_argument("--workdir", required=True, help="Working directory on the runner")
    participant_add.add_argument(
        "--approval",
        choices=["read_only", "workspace", "full"],
        default="workspace",
        help="Provider permission level of its runs (full is owner-only)",
    )
    participant_add.add_argument("--max-turn-minutes", type=int, default=30)
    participant_add.add_argument(
        "--session-policy",
        choices=["fresh", "resume"],
        default="fresh",
        help="fresh: a new provider session per run; resume: continue the latest task-free session",
    )
    participant_add.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")

    agent_parser = subparsers.add_parser("agent", help="Agent onboarding and environment")
    agent_sub = agent_parser.add_subparsers(dest="agent_command", required=True)

    agent_add = agent_sub.add_parser(
        "add", help="Add an agent node, issue its token, and print client configuration snippets"
    )
    agent_add.add_argument("identity", help="Node identity for the agent")
    agent_add.add_argument("--provider", required=True, help="Provider name from project config")
    agent_add.add_argument("--role", required=True, help="Role name from project config")
    agent_add.add_argument(
        "--kind",
        choices=["specialist", "controller", "orchestrator"],
        default="specialist",
        help="Node kind (default: specialist)",
    )
    agent_add.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")
    agent_add.add_argument(
        "--project-dir", type=Path, default=None, help="Optional project configuration folder (not needed)"
    )
    agent_add.add_argument("--tokens-dir", type=Path, default=None, help="Optional tokens directory override")

    agent_bind = agent_sub.add_parser(
        "bind", help="Make an existing node (for example the controller) a runnable agent"
    )
    agent_bind.add_argument("identity", help="Identity of the existing node")
    agent_bind.add_argument("--profile", required=True, help="Profile name from the catalog")
    agent_bind.add_argument("--mode", required=True, choices=["headless", "interactive", "manual"])
    agent_bind.add_argument("--role", default=None, help="Role to set on the node (optional)")
    agent_bind.add_argument("--runner", default=None, help="Identity of the runtime node that runs it")
    agent_bind.add_argument("--workdir", default=None, help="Working directory on the runner")
    agent_bind.add_argument("--data-dir", type=Path, default=None, help="Path to runtime data directory")

    agent_env = agent_sub.add_parser("env", help="Print export command for AGENT_HUB_TOKEN")
    agent_env.add_argument("identity", help="Node identity for the agent")
    agent_env.add_argument("--tokens-dir", type=Path, default=None, help="Optional tokens directory override")

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    if args.subcommand == "init":
        return _init_main(args)

    if args.subcommand in ("up", "down", "status", "doctor"):
        layout = Layout.from_home(default_home())
        if args.subcommand == "up":
            return lifecycle.up(
                layout,
                connect_targets=_connect_packaged_targets if args.connect_apps else None,
                start_runner=args.runner,
                allow_unverified_adapters=args.allow_unverified_adapters,
            )
        if args.subcommand == "down":
            return lifecycle.down(layout, args.timeout)
        if args.subcommand == "status":
            return lifecycle.status(layout, require_runner=args.runner)
        return lifecycle.doctor(layout, msix_packages=_packaged_msix_packages(), check_runner=args.runner)

    if args.subcommand == "deliveries":
        return _deliveries_main(args.data_dir)

    if args.subcommand == "connect":
        return _connect_main(args)
    if args.subcommand == "app-header":
        return _app_header_main(args)
    if args.subcommand == "bridge":
        return _bridge_main(args)
    if args.subcommand == "session":
        return _session_main(args)

    if args.subcommand == "catalog":
        return _catalog_main(args)

    if args.subcommand in ("project", "participants"):
        return _messenger_main(args)

    if args.subcommand == "participant":
        try:
            settings = _settings_for(args.data_dir)
            with _management_lock(settings.data_dir):
                return _participant_add_main(args)
        except (SettingsError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.subcommand in ("node", "token") or (
        args.subcommand == "agent" and args.agent_command in ("add", "bind")
    ):
        try:
            settings = _settings_for(args.data_dir)
            with _management_lock(settings.data_dir):
                return _agent_main(args) if args.subcommand == "agent" else _auth_main(args)
        except (SettingsError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    if args.subcommand == "agent":
        return _agent_main(args)

    if args.subcommand == "db":
        return _db_main(args.db_command, args.data_dir)

    if args.subcommand == "artifacts":
        return _artifacts_main(args.artifacts_command, args.data_dir)

    assert args.subcommand == "validate"
    target_path = Path(args.project_dir)
    if not target_path.exists():
        print(f"error: path '{args.project_dir}' does not exist", file=sys.stderr)
        return 2
    if not target_path.is_dir():
        print(f"error: path '{args.project_dir}' is not a directory", file=sys.stderr)
        return 2

    try:
        config = load_project(target_path)
        config_hash = compute_config_hash(config)
        print(f"valid {config.project.name} {config_hash}")
        return 0
    except ConfigError as exc:
        for issue in exc.issues:
            print(issue.format(), file=sys.stderr)
        return 2


def serve_main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[..., object] = uvicorn.run,
) -> int:
    """Command-line entry point for thub serve."""
    raw_argv = sys.argv[1:] if argv is None else list(argv)

    if raw_argv and raw_argv[0] == "serve":
        raw_argv = raw_argv[1:]

    parser = argparse.ArgumentParser(prog="thub serve", description="Trishul Agent Hub coordination service")
    parser.add_argument("--host", type=str, default=None, help="Bind host (default from settings)")
    parser.add_argument("--port", type=int, default=None, help="Bind port (default from settings)")
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=None,
        help="Optional project configuration folder (default: the built-in configuration)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Path to runtime data directory",
    )
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        default=None,
        help="Deprecated compatibility flag; non-loopback binding is not supported",
    )

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2

    cli_dict: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "project_dir": args.project_dir,
        "data_dir": args.data_dir,
        "allow_non_loopback": args.allow_non_loopback,
    }

    with ExitStack() as stack:
        try:
            settings = load_settings(cli=cli_dict)
            # Without a project directory the hub serves the default configuration shipped in the package;
            # the projects themselves are registered through the messenger and live in the database.
            project_dir = settings.project_dir or stack.enter_context(packaged_default_project())
            settings.validate_bind()
            config = load_project(project_dir)
            try:
                if settings.data_dir.is_file():
                    raise NotADirectoryError(f"'{settings.data_dir}' is a file, not a directory")
                settings.prepare_data_dir()
            except OSError as exc:
                print(f"error: cannot prepare data directory: {exc}", file=sys.stderr)
                return 2
        except SettingsError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except ConfigError as exc:
            for issue in exc.issues:
                print(issue.format(), file=sys.stderr)
            return 2

        try:
            db_path = settings.data_dir / DB_FILENAME
            with _process_lock(settings.data_dir), Store(db_path) as store:
                report = migrate(
                    store, IdFactory(SystemClock()), SystemClock(), backup_dir=settings.data_dir / "backups"
                )
                for version in report.applied:
                    print(f"applied migration {version:04d}", file=sys.stderr)

                # Empty catalog: import the project directory as version 1. Later starts ignore it.
                bootstrap_catalog(store, SystemClock(), IdFactory(SystemClock()), project_dir)
                app = create_app(settings, config, store=store)
                runner(app, host=settings.host, port=settings.port, log_level="info")
            return 0
        except (MigrationError, ClaimKeyError, OSError, sqlite3.Error) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point of the `thub` command."""
    return hubctl_main(sys.argv[1:] if argv is None else list(argv))


if __name__ == "__main__":
    raise SystemExit(main())
