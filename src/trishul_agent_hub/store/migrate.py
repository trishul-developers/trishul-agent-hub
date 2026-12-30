"""Migration runner, built-in node seeding and schema status (H1.02).

Migrations are ``NNNN_name.sql`` files shipped in the ``trishul_agent_hub.store.migrations``
directory. Each pending migration runs in its own write transaction together with its
``schema_migrations`` row, so a failure rolls back that migration only.
"""

import hashlib
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.errors import (
    MigrationDiscoveryError,
    MigrationFailedError,
    MigrationIntegrityError,
    SchemaTooNewError,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.platform import normalise_path
from trishul_agent_hub.store.backup import backup_database
from trishul_agent_hub.store.db import Rx, Store, Tx

DB_FILENAME = "hub.db"

_NAME_RE = re.compile(r"^(\d{4})_([A-Za-z0-9_]+)\.sql$")
_SHA_PREFIX_LEN = 12

# Minimal equivalent of the table 0001_core.sql declares, created only when the table is
# absent as the very first migration is applied (so any migration set can start with it).
_BOOTSTRAP_SQL = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    "version INTEGER PRIMARY KEY, name TEXT NOT NULL, sha256 TEXT NOT NULL, applied_at TEXT NOT NULL)"
)

_BUILTIN_NODES = (("owner", "owner"), ("policy", "policy"))


def _backfill_project_roots(tx: Tx) -> None:
    """0007: the root of each existing project is its ``repo_path``, normalised (SQL cannot do that)."""
    taken: set[str] = set()
    for row in tx.fetchall(
        "SELECT id, repo_path FROM projects WHERE repo_path IS NOT NULL ORDER BY created_at, id"
    ):
        root = normalise_path(row["repo_path"])
        if root in taken:
            continue
        taken.add(root)
        tx.execute("UPDATE projects SET root = ? WHERE id = ?", (root, row["id"]))


# Steps a migration needs in Python, run in the migration's own transaction right after its script.
_PYTHON_STEPS: dict[int, Callable[[Tx], None]] = {7: _backfill_project_roots}


@dataclass(frozen=True)
class Migration:
    """A discovered migration file."""

    version: int
    name: str
    sha256: str
    sql: str


@dataclass(frozen=True)
class AppliedMigration:
    """A ``schema_migrations`` row as reported by ``schema_status``."""

    version: int
    name: str
    sha256_prefix: str
    applied_at: str


@dataclass(frozen=True)
class MigrationReport:
    """Result of ``migrate``."""

    applied: tuple[int, ...]
    already_applied: tuple[int, ...]
    schema_version: int


@dataclass(frozen=True)
class SchemaStatus:
    """Read-only view of the schema state."""

    version: int
    applied: tuple[AppliedMigration, ...]
    pending: tuple[Migration, ...]
    integrity_ok: bool
    problems: tuple[str, ...]


@dataclass(frozen=True)
class _Row:
    version: int
    name: str
    sha256: str
    applied_at: str


def _read_migration_bytes(entry: Traversable) -> bytes:
    return entry.read_bytes()


def discover_migrations(directory: Traversable | None = None) -> tuple[Migration, ...]:
    """Read every migration file (packaged directory by default), sorted by version.

    All file I/O happens here, before any transaction is opened.
    """
    if directory is None:
        directory = resources.files("trishul_agent_hub.store").joinpath("migrations")
    found: dict[int, Migration] = {}
    for entry in sorted(directory.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".sql"):
            continue
        match = _NAME_RE.match(entry.name)
        if match is None:
            raise MigrationDiscoveryError(
                f"malformed migration file name {entry.name!r}; expected NNNN_name.sql"
            )
        version = int(match.group(1))
        if version in found:
            raise MigrationDiscoveryError(
                f"duplicate migration number {version:04d}: {found[version].name!r} and {match.group(2)!r}"
            )
        raw = _read_migration_bytes(entry)
        try:
            sql = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MigrationDiscoveryError(f"migration file {entry.name!r} is not valid UTF-8") from exc
        found[version] = Migration(version, match.group(2), hashlib.sha256(raw).hexdigest(), sql)
    ordered = tuple(found[v] for v in sorted(found))
    for expected, migration in enumerate(ordered, start=1):
        if migration.version != expected:
            raise MigrationDiscoveryError(
                f"gap in migration numbers: expected {expected:04d}, found {migration.version:04d}"
            )
    return ordered


def _split_statements(sql: str) -> list[str]:
    """Split a script into statements without executescript (which commits implicitly)."""
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            statements.append(buffer)
            buffer = ""
    rest = buffer.strip()
    if rest and any(not ln.strip().startswith("--") and ln.strip() for ln in rest.splitlines()):
        statements.append(rest)
    return statements


def _read_applied(db: Rx | Tx) -> dict[int, _Row]:
    table = db.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
    if table is None:
        return {}
    rows = db.fetchall("SELECT version, name, sha256, applied_at FROM schema_migrations ORDER BY version")
    return {r["version"]: _Row(r["version"], r["name"], r["sha256"], r["applied_at"]) for r in rows}


def _problems(applied: dict[int, _Row], known: tuple[Migration, ...]) -> tuple[list[str], list[str]]:
    """Return (too_new, tampered) problem descriptions."""
    by_version = {m.version: m for m in known}
    too_new: list[str] = []
    tampered: list[str] = []
    for version, row in applied.items():
        migration = by_version.get(version)
        if migration is None:
            too_new.append(f"database has migration {version:04d} {row.name!r} which this code does not know")
        elif migration.sha256 != row.sha256:
            tampered.append(
                f"applied migration {version:04d} {row.name!r} was altered "
                f"(recorded sha256 {row.sha256[:_SHA_PREFIX_LEN]}, file {migration.sha256[:_SHA_PREFIX_LEN]})"
            )
    return too_new, tampered


def migrate(
    store: Store,
    ids: IdFactory,
    clock: Clock,
    migrations_dir: Path | None = None,
    backup_dir: Path | None = None,
) -> MigrationReport:
    """Verify applied migrations, apply pending ones, then seed the built-in nodes.

    With ``backup_dir`` set, an existing database that has pending migrations is backed up there first
    (a new database has nothing to lose).
    """
    known = discover_migrations(migrations_dir)
    with store.read() as rx:
        applied = _read_applied(rx)
    too_new, tampered = _problems(applied, known)
    if too_new:
        raise SchemaTooNewError(
            "; ".join(too_new) + "; this database was written by a newer version of Trishul Agent Hub "
            "and is left untouched; upgrade the software or restore an earlier backup"
        )
    if tampered:
        raise MigrationIntegrityError("; ".join(tampered))

    if backup_dir is not None and applied and len(applied) < len(known):
        backup_database(store.path, backup_dir, clock, max(applied))

    newly_applied: list[int] = []
    for migration in known:
        if migration.version in applied:
            continue
        try:
            with store.write() as tx:
                if (
                    tx.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'")
                    is None
                ):
                    tx.execute(_BOOTSTRAP_SQL)
                for statement in _split_statements(migration.sql):
                    tx.execute(statement)
                step = _PYTHON_STEPS.get(migration.version)
                if step is not None:
                    step(tx)
                tx.execute(
                    "INSERT INTO schema_migrations (version, name, sha256, applied_at) VALUES (?, ?, ?, ?)",
                    (migration.version, migration.name, migration.sha256, format_ts(clock.now())),
                )
        except sqlite3.Error as exc:
            raise MigrationFailedError(
                f"migration {migration.version:04d} {migration.name!r} failed and was rolled back: {exc}"
            ) from exc
        newly_applied.append(migration.version)

    _seed_builtin_nodes(store, ids, clock)
    already = tuple(sorted(applied))
    return MigrationReport(
        applied=tuple(newly_applied),
        already_applied=already,
        schema_version=max([*applied, *newly_applied], default=0),
    )


def _seed_builtin_nodes(store: Store, ids: IdFactory, clock: Clock) -> None:
    # Deliberately emits no events: event emission arrives with H1.07, and these rows are
    # part of the bootstrapped schema state rather than a domain state change.
    with store.write() as tx:
        if tx.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'") is None:
            return
        for identity, kind in _BUILTIN_NODES:
            if tx.fetchone("SELECT 1 FROM nodes WHERE identity = ?", (identity,)) is None:
                tx.execute(
                    "INSERT INTO nodes (id, identity, kind, created_at) VALUES (?, ?, ?, ?)",
                    (ids.new(), identity, kind, format_ts(clock.now())),
                )


def empty_status(migrations_dir: Path | None = None) -> SchemaStatus:
    """Status of a database that does not exist yet: version 0, everything pending."""
    return SchemaStatus(0, (), discover_migrations(migrations_dir), True, ())


def schema_status(store: Store, migrations_dir: Path | None = None) -> SchemaStatus:
    """Read-only schema state: version, applied rows, pending files, integrity."""
    known = discover_migrations(migrations_dir)
    with store.read() as rx:
        applied = _read_applied(rx)
    too_new, tampered = _problems(applied, known)
    problems = (*too_new, *tampered)
    return SchemaStatus(
        version=max(applied, default=0),
        applied=tuple(
            AppliedMigration(r.version, r.name, r.sha256[:_SHA_PREFIX_LEN], r.applied_at)
            for r in applied.values()
        ),
        pending=tuple(m for m in known if m.version not in applied),
        integrity_ok=not problems,
        problems=problems,
    )
