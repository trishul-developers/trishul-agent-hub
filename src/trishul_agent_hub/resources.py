"""Files shipped inside the package, read through ``importlib.resources``.

``templates/`` holds the runner and connect templates; ``defaults/`` holds the default project
configuration the hub serves when no project directory is given (decide-and-log, 2026-11-04).
"""

from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import as_file, files
from pathlib import Path


def packaged_text(name: str) -> str:
    """Return the text of ``templates/<name>``; it is present in a source tree, a wheel and an sdist."""
    return files("trishul_agent_hub").joinpath("templates", name).read_text(encoding="utf-8")


@contextmanager
def packaged_default_project() -> Iterator[Path]:
    """The default project configuration (``defaults/``) as a folder on disk for the whole block."""
    with as_file(files("trishul_agent_hub").joinpath("defaults")) as folder:
        yield Path(folder)
