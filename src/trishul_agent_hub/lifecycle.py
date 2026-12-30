"""Hub and runner lifecycle behind `thub`: data layout, runner configuration, up, down, status, doctor."""

import http.client
import json
import os
import shutil
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psutil  # type: ignore[import-untyped]
import yaml

from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.errors import SettingsError
from trishul_agent_hub.platform import (
    default_home,
    normalise_path,
    request_stop,
    restrict_to_owner,
    spawn_detached,
)
from trishul_agent_hub.resources import packaged_text
from trishul_agent_hub.runner import cli as runner_cli
from trishul_agent_hub.runner.process import kill_tree
from trishul_agent_hub.runner.service import load_config
from trishul_agent_hub.settings import HubSettings, load_settings

_HEALTH_WAIT_SECONDS = 30.0
_RUNNER_SETTLE_SECONDS = 2.0
_PID_TOLERANCE_SECONDS = 1.0
_LOG_TAIL_LINES = 20

# Where a command is installed when it is not on PATH, relative to a base folder; {cmd} is the command.
_KNOWN_LOCATIONS = (
    ("LOCALAPPDATA", "Microsoft/WinGet/Packages/*/{cmd}.exe"),
    ("LOCALAPPDATA", "{cmd}/bin/{cmd}.exe"),
    ("LOCALAPPDATA", "Programs/*/bin/{cmd}.exe"),
    ("LOCALAPPDATA", "Programs/*/*/bin/{cmd}.exe"),
    ("HOME", ".local/bin/{cmd}"),
)


@dataclass(frozen=True)
class Layout:
    """The data folder (PLAN D16): ``hub``, ``runner`` and ``tokens`` under one root."""

    home: Path

    @classmethod
    def from_home(cls, home: Path) -> Layout:
        return cls(home)

    @property
    def hub(self) -> Path:
        return self.home / "hub"

    @property
    def runner(self) -> Path:
        return self.home / "runner"

    @property
    def tokens(self) -> Path:
        return self.home / "tokens"

    @property
    def hub_pid(self) -> Path:
        return self.hub / "hub.pid"

    @property
    def runner_pid(self) -> Path:
        return self.runner / "runner.pid"

    @property
    def hub_log(self) -> Path:
        return self.hub / "logs" / "hub.log"

    @property
    def runner_log(self) -> Path:
        return self.runner / "logs" / "runner.log"

    @property
    def hub_config(self) -> Path:
        return self.hub / "hub.toml"

    @property
    def runner_config(self) -> Path:
        return self.runner / "runner.yaml"

    @property
    def last_poll(self) -> Path:
        return self.runner / "last-poll"

    def create(self) -> None:
        """Create the folders, each private to the current user."""
        for directory in (self.home, self.hub, self.runner, self.tokens):
            ensure_private_dir(directory)
        for directory in (self.hub / "logs", self.runner / "logs"):
            directory.mkdir(parents=True, exist_ok=True)


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` if missing and restrict a newly created folder to the current user."""
    if not path.exists():
        path.mkdir(parents=True, exist_ok=True)
        restrict_to_owner(path)


# ----------------------------------------------------------------------------------- processes


def write_pid(path: Path, pid: int) -> None:
    """Record ``pid`` with its start time, so a recycled pid is never taken for the process."""
    created = psutil.Process(pid).create_time()
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps({"pid": pid, "created": created}), encoding="utf-8")
    os.replace(temporary, path)


def read_pid(path: Path) -> tuple[int, float] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return int(data["pid"]), float(data["created"])
    except OSError, ValueError, KeyError, TypeError:
        return None


def is_running(path: Path) -> bool:
    info = read_pid(path)
    if info is None:
        return False
    pid, created = info
    try:
        process = psutil.Process(pid)
        return bool(
            abs(process.create_time() - created) <= _PID_TOLERANCE_SECONDS
            and process.status() != psutil.STATUS_ZOMBIE
        )
    except psutil.Error:
        return False


def stop_process(path: Path, timeout: float) -> str:
    """Stop the process in ``path``: ask it to exit, then terminate it by pid after ``timeout`` seconds."""
    info = read_pid(path)
    if info is None or not is_running(path):
        path.unlink(missing_ok=True)
        return "not running"
    pid, created = info
    request_stop(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_running(path):
            path.unlink(missing_ok=True)
            return "stopped"
        time.sleep(0.1)
    kill_tree(pid, created)
    path.unlink(missing_ok=True)
    return "terminated"


def fetch_health(port: int) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            data = json.load(response)
    except OSError, ValueError, http.client.HTTPException:
        return None
    return data if isinstance(data, dict) else None


def _log_tail(path: Path) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-_LOG_TAIL_LINES:])


def _hub_settings(layout: Layout) -> HubSettings:
    return load_settings(cli={"data_dir": layout.hub}, cwd=layout.hub)


def _module_argv(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "trishul_agent_hub", *arguments]


def _child_env() -> dict[str, str]:
    return {**os.environ, "PYTHONUNBUFFERED": "1"}


# ----------------------------------------------------------------------------------- runner config


def find_executable(command: str, env: Mapping[str, str] | None = None) -> str | None:
    """Resolve ``command`` on PATH, then in the usual per-user install folders."""
    environment = os.environ if env is None else env
    found = shutil.which(command, path=environment.get("PATH"))
    if found and not (os.name == "nt" and found.lower().endswith((".cmd", ".bat"))):
        return found
    for variable, pattern in _KNOWN_LOCATIONS:
        base = str(Path.home()) if variable == "HOME" else environment.get(variable)
        if not base or (variable == "LOCALAPPDATA" and os.name != "nt"):
            continue
        for candidate in sorted(Path(base).glob(pattern.format(cmd=command))):
            if candidate.is_file():
                return str(candidate)
    return None


def runner_config_text(layout: Layout, port: int, roots: Sequence[Path]) -> tuple[str, list[str]]:
    """Render ``runner.yaml`` from the packaged template; returns the text and a note per adapter left out."""
    config = yaml.safe_load(packaged_text("runner.yaml"))
    config["hub_url"] = f"http://127.0.0.1:{port}"
    config["token_file"] = (layout.tokens / "runtime.token").as_posix()
    config["workdir_roots"] = [root.as_posix() for root in roots]
    config["data_dir"] = layout.runner.as_posix()
    left_out: list[str] = []
    adapters: dict[str, Any] = {}
    for name, spec in config["adapters"].items():
        resolved = find_executable(spec["command"])
        if resolved is None:
            left_out.append(f"{name}: executable {spec['command']!r} not found; left out of runner.yaml")
            continue
        adapters[name] = {**spec, "command": Path(resolved).as_posix()}
    config["adapters"] = adapters
    header = (
        "# Written by `thub init` from examples/runner/runner.yaml; edit freely, init never overwrites it.\n"
    )
    return header + yaml.safe_dump(config, sort_keys=False, width=1000), left_out


# ----------------------------------------------------------------------------------- commands


def up(
    layout: Layout,
    connect_targets: Callable[[HubSettings], list[str]] | None = None,
    *,
    start_runner: bool = False,
    allow_unverified_adapters: bool = False,
) -> int:
    """Start local messaging; client registration and the runner are explicit opt-ins."""
    if allow_unverified_adapters and not start_runner:
        print("error: --allow-unverified-adapters requires --runner", file=sys.stderr)
        return 2
    hub_was_up = is_running(layout.hub_pid)
    runner_was_up = is_running(layout.runner_pid)
    if runner_was_up and not hub_was_up:
        print("error: runner already running without hub; use thub down", file=sys.stderr)
        return 2
    try:
        settings = _hub_settings(layout)
        settings.validate_bind()
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if hub_was_up:
        if fetch_health(settings.port) is None:
            print(
                f"error: hub is running but does not answer at "
                f"http://127.0.0.1:{settings.port}/health; use thub status or thub down",
                file=sys.stderr,
            )
            return 2
        if start_runner and runner_was_up and allow_unverified_adapters:
            print("error: use thub down before changing a running runner's trust settings", file=sys.stderr)
            return 2
    else:
        layout.hub_pid.unlink(missing_ok=True)
        layout.runner_pid.unlink(missing_ok=True)
        if not layout.hub.is_dir() or not layout.runner_config.is_file():
            print(f"error: {layout.home} is not initialized; run `thub init` first", file=sys.stderr)
            return 2
        hub_args = ["serve", "--host", settings.host, "--port", str(settings.port)]
        if settings.project_dir is not None:
            hub_args += ["--project-dir", str(settings.project_dir)]
        hub_args += ["--data-dir", str(layout.hub)]
        hub_pid = spawn_detached(
            _module_argv(*hub_args), log_path=layout.hub_log, cwd=layout.hub, env=_child_env()
        )
        write_pid(layout.hub_pid, hub_pid)
        deadline = time.monotonic() + _HEALTH_WAIT_SECONDS
        health = None
        while health is None and time.monotonic() < deadline and is_running(layout.hub_pid):
            health = fetch_health(settings.port)
            if health is None:
                time.sleep(0.2)
        if health is None:
            reason = "exited" if not is_running(layout.hub_pid) else "did not become healthy"
            print(
                f"error: the hub {reason}; log {layout.hub_log}:\n{_log_tail(layout.hub_log)}",
                file=sys.stderr,
            )
            stop_process(layout.hub_pid, timeout=5)
            return 2
        print(f"hub: running (pid {hub_pid}) at http://127.0.0.1:{settings.port}, log {layout.hub_log}")
    if connect_targets is not None:
        for line in connect_targets(settings):
            print(line)
        print("client registrations checked")
    else:
        print("client registrations unchanged; use thub connect or thub up --connect-apps")
    if runner_was_up:
        print("runner already running; use thub down to stop it")
        return 0
    if not start_runner:
        print("runner: not started; use thub up --runner to opt in")
        return 0
    if not layout.runner_config.is_file():
        print(f"error: runner config missing ({layout.runner_config}); run thub init", file=sys.stderr)
        return 2
    runner_args = ["runner", "--config", str(layout.runner_config), "run"]
    if allow_unverified_adapters:
        runner_args.append("--allow-unverified-adapters")
    runner_pid = spawn_detached(
        _module_argv(*runner_args), log_path=layout.runner_log, cwd=layout.runner, env=_child_env()
    )
    write_pid(layout.runner_pid, runner_pid)
    settle = time.monotonic() + _RUNNER_SETTLE_SECONDS
    while time.monotonic() < settle and is_running(layout.runner_pid):
        time.sleep(0.1)
    if not is_running(layout.runner_pid):
        print(
            f"error: the runner exited; log {layout.runner_log}:\n{_log_tail(layout.runner_log)}",
            file=sys.stderr,
        )
        if not hub_was_up:
            stop_process(layout.hub_pid, timeout=10)
        return 2
    print(f"runner: running (pid {runner_pid}), log {layout.runner_log}")
    return 0


def down(layout: Layout, timeout: float) -> int:
    """Stop the runner first (it finishes its runs as abandoned), then the hub."""
    for name, pid_path in (("runner", layout.runner_pid), ("hub", layout.hub_pid)):
        print(f"{name}: {stop_process(pid_path, timeout)}")
    return 0


def _poll_age(layout: Layout) -> str:
    try:
        polled = float(layout.last_poll.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return "never"
    return f"{max(0, int(SystemClock().now().timestamp() - polled))}s ago"


def status(layout: Layout, *, require_runner: bool = False) -> int:
    """A healthy hub suffices unless the optional runner is explicitly required."""
    try:
        port = _hub_settings(layout).port
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    hub_up, runner_up = is_running(layout.hub_pid), is_running(layout.runner_pid)
    for name, up_now, pid_path in (
        ("hub", hub_up, layout.hub_pid),
        ("runner", runner_up, layout.runner_pid),
    ):
        info = read_pid(pid_path)
        print(f"{name}: running (pid {info[0] if info else '?'})" if up_now else f"{name}: stopped")
    health = fetch_health(port)
    if health is None:
        print(f"health: unreachable at http://127.0.0.1:{port}/health")
    else:
        database = health.get("database") or {}
        print(f"health: ok (version {health.get('version')}, schema {database.get('schema_version')})")
    print(f"last poll: {_poll_age(layout)}")
    return 0 if hub_up and health is not None and (runner_up or not require_runner) else 1


def data_home_notes(
    layout: Layout, environ: Mapping[str, str] | None = None, msix_packages: Sequence[str] = ()
) -> list[str]:
    """Where the data folder and the logs are, and warnings when the folder may be a private copy.

    Windows apps packaged as MSIX see a virtualized copy of %LOCALAPPDATA%, so a hub folder under it
    can diverge from the one a plain terminal sees. ``msix_packages`` are the package-folder prefixes
    of the configured client apps; when one is installed and the folder is under %LOCALAPPDATA%, the
    doctor warns. The resolved paths are always reported.
    """
    env = os.environ if environ is None else environ
    notes = [f"data home: {layout.home}", f"hub log: {layout.hub_log}", f"runner log: {layout.runner_log}"]
    default = default_home(env={name: value for name, value in env.items() if name != "AGENT_HUB_HOME"})
    if normalise_path(layout.home) != normalise_path(default):
        notes.append(f"warning: the data home is not the default {default}; AGENT_HUB_HOME decides it")
    local = env.get("LOCALAPPDATA")
    if os.name == "nt" and local:
        local_path = Path(local)
        installed = [prefix for prefix in msix_packages if _msix_package_installed(local_path, prefix)]
        if installed and _is_under(layout.home, local_path):
            notes.append(
                "warning: the data home is under %LOCALAPPDATA% and an MSIX app is installed "
                f"({', '.join(installed)}); that app may see a private copy of it. "
                "Set AGENT_HUB_HOME to a folder outside LOCALAPPDATA."
            )
    return notes


def _is_under(path: Path, parent: Path) -> bool:
    try:
        return path.resolve().is_relative_to(parent.resolve())
    except OSError:
        return False


def _msix_package_installed(local: Path, prefix: str) -> bool:
    try:
        return any(entry.name.lower().startswith(prefix.lower()) for entry in (local / "Packages").iterdir())
    except OSError:
        return False


def doctor(layout: Layout, msix_packages: Sequence[str] = (), *, check_runner: bool = False) -> int:
    """Check local messaging; execute provider CLI diagnostics only on explicit request."""
    for note in data_home_notes(layout, msix_packages=msix_packages):
        print(note)
    try:
        port = _hub_settings(layout).port
    except SettingsError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    health = fetch_health(port)
    print(f"hub health: {'ok' if health is not None else 'unreachable'}")
    ok = health is not None
    for name, pid_path in (("hub", layout.hub_pid), ("runner", layout.runner_pid)):
        running = is_running(pid_path)
        print(f"{name} process: {'running' if running else 'stopped'}")
        if name == "hub" or check_runner:
            ok = ok and running
    if not check_runner:
        print("provider CLI diagnostics skipped; use thub doctor --runner")
        return 0 if ok else 1
    if not layout.runner_config.is_file():
        print(f"runner config: missing ({layout.runner_config}); run `thub init`")
        return 1
    try:
        config = load_config(layout.runner_config)
    except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
        print(f"runner config: invalid ({exc})")
        return 1
    return 0 if runner_cli.doctor(config, None) == 0 and ok else 1
