"""Portable locks, private files and default data location."""

import getpass
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def fsync_directory(path: Path) -> None:
    """Flush directory metadata where directory descriptors are supported."""
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def exclusive_lock(path: Path, blocking: bool) -> Iterator[None]:
    """Hold an exclusive lock until the context exits."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if sys.platform == "win32":
            import msvcrt

            while True:
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not blocking:
                        raise BlockingIOError(str(exc)) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def restrict_to_owner(path: Path) -> None:
    """Restrict an existing file to the current user."""
    if os.name == "nt":
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{getpass.getuser()}:F"],
            check=True,
            capture_output=True,
        )
    else:
        path.chmod(0o700 if path.is_dir() else 0o600)


def write_secret_file(path: Path, data: bytes) -> None:
    """Atomically replace a file after restricting its temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        restrict_to_owner(temporary)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if fd >= 0:
            os.close(fd)
        temporary.unlink(missing_ok=True)


def normalise_path(path: str | Path) -> str:
    """The comparable form of a directory path (Windows: case-folded, backslashes, no trailing separator)."""
    text = os.path.normpath(str(path))
    if os.name == "nt":
        text = text.replace("/", "\\").casefold()
    return text


def git_common_dir(directory: Path) -> Path | None:
    """The absolute common Git directory of ``directory`` (shared by all worktrees), or None outside Git."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip())


def default_home(*, env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Return the configured root for hub data."""
    environment = os.environ if env is None else env
    if override := environment.get("AGENT_HUB_HOME"):
        return Path(override).expanduser()
    if os.name == "nt" and (local := environment.get("LOCALAPPDATA")):
        return Path(local) / "TrishulAgentHub"
    return (home or Path.home()) / ".local" / "share" / "trishul-agent-hub"


# Sends Ctrl-Break to a detached process group by attaching to its hidden console.
_BREAK_HELPER = (
    "import ctypes, sys\n"
    "kernel = ctypes.WinDLL('kernel32', use_last_error=True)\n"
    "pid = int(sys.argv[1])\n"
    "kernel.FreeConsole()\n"
    "if not kernel.AttachConsole(pid):\n"
    "    sys.exit(1)\n"
    "sys.exit(0 if kernel.GenerateConsoleCtrlEvent(1, pid) else 1)\n"
)


def spawn_detached(
    argv: Sequence[str], *, log_path: Path, cwd: Path, env: Mapping[str, str] | None = None
) -> int:
    """Start a background process of the current user, output appended to ``log_path``; returns its pid."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    options: dict[str, Any] = {}
    if sys.platform == "win32":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    with log_path.open("ab") as log:
        process = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(os.environ if env is None else env),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            **options,
        )
    return process.pid


def request_stop(pid: int) -> bool:
    """Ask a process started by ``spawn_detached`` to shut down gracefully; False if it could not be asked."""
    if sys.platform == "win32":
        result = subprocess.run(
            [sys.executable, "-c", _BREAK_HELPER, str(pid)],
            creationflags=subprocess.CREATE_NO_WINDOW,
            capture_output=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    return True
