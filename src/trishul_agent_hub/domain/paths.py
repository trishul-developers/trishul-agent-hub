"""Working-directory path normalisation per runner flavour (PLAN_V2 section 5.5).

The hub never reads a workdir; it only compares them. A path is normalised the same way for the
runner's roots and for an agent's workdir, so "under a root" and "already in use" are string
comparisons on the normalised form. On the ``windows`` flavour paths are case-folded and ``/`` is
``\\``; on ``posix`` they are case-sensitive. A path must be absolute and may not contain ``..``.
"""

import re
from typing import Literal

from trishul_agent_hub.errors import DomainValidationError, WorkdirInvalid

Flavor = Literal["windows", "posix"]
FLAVORS: tuple[Flavor, ...] = ("windows", "posix")

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:$")


def check_flavor(value: str) -> Flavor:
    """Return ``value`` as a flavour, or raise a validation error."""
    if value == "windows":
        return "windows"
    if value == "posix":
        return "posix"
    raise DomainValidationError(f"path_flavor must be one of {', '.join(FLAVORS)}")


def normalise(flavor: Flavor, path: str) -> str:
    """The normalised form of an absolute path, or ``WorkdirInvalid``."""
    if not isinstance(path, str) or not path.strip():
        raise WorkdirInvalid("a path must be a non-empty string", {"path": path})
    if "\x00" in path:
        raise WorkdirInvalid("a path may not contain NUL", {})
    return _windows(path) if flavor == "windows" else _posix(path)


def _components(text: str, separators: str, original: str) -> list[str]:
    parts: list[str] = []
    for part in re.split(f"[{re.escape(separators)}]", text):
        if part in ("", "."):
            continue
        if part == "..":
            raise WorkdirInvalid("a path may not contain '..'", {"path": original})
        parts.append(part)
    return parts


def _posix(path: str) -> str:
    if not path.startswith("/"):
        raise WorkdirInvalid("a posix path must be absolute", {"path": path})
    parts = _components(path, "/", path)
    return "/" + "/".join(parts)


def _windows(path: str) -> str:
    text = path.replace("/", "\\")
    if text.startswith("\\\\"):
        parts = _components(text, "\\", path)
        if len(parts) < 2:
            raise WorkdirInvalid("a UNC path needs a server and a share", {"path": path})
        return "\\\\" + "\\".join(part.casefold() for part in parts)
    head, _, rest = text.partition("\\")
    if not _WINDOWS_DRIVE.match(head) or not (rest or text.endswith("\\")):
        raise WorkdirInvalid("a windows path must be absolute (drive letter and a path)", {"path": path})
    parts = _components(rest, "\\", path)
    return head.casefold() + "\\" + "\\".join(part.casefold() for part in parts)


def is_under(flavor: Flavor, root: str, path: str) -> bool:
    """True when the normalised ``path`` is the normalised ``root`` or inside it."""
    separator = "\\" if flavor == "windows" else "/"
    if path == root:
        return True
    prefix = root if root.endswith(separator) else root + separator
    return path.startswith(prefix)
