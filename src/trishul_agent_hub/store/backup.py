"""Database backups taken before a migration changes the schema (PLAN D17)."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path

from trishul_agent_hub.clock import Clock
from trishul_agent_hub.platform import restrict_to_owner


def backup_database(source: Path, directory: Path, clock: Clock, schema_version: int) -> Path:
    """Copy the database with SQLite's backup API to ``<timestamp>-v<schema_version>.db`` in ``directory``.

    The copy is written under a temporary name and renamed when complete, so a failed backup leaves no
    file that looks usable. An existing backup is never replaced.
    """
    if not directory.exists():
        directory.mkdir(parents=True)
        restrict_to_owner(directory)
    stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
    target = directory / f"{stamp}-v{schema_version}.db"
    suffix = 1
    while target.exists():
        suffix += 1
        target = directory / f"{stamp}-v{schema_version}-{suffix}.db"
    partial = target.with_name(f".{target.name}.partial")
    partial.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(source)) as origin, closing(sqlite3.connect(partial)) as copy:
            origin.backup(copy)
        restrict_to_owner(partial)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)
    return target
