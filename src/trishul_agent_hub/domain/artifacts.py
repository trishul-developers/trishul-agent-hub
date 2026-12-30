"""Artifact store (H1.08): content-addressed file storage with metadata rows."""

import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import (
    ArtifactCorrupt,
    ArtifactTooLarge,
    DomainValidationError,
    NotFound,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.platform import exclusive_lock
from trishul_agent_hub.store.db import Rx, Store, Tx

_CHUNK_SIZE = 64 * 1024


@contextlib.contextmanager
def maintenance_lock(data_dir: Path) -> Iterator[None]:
    """Serialize publication and maintenance across hub and CLI processes."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(data_dir / ".artifact-maintenance.lock", blocking=True):
        yield


@dataclass(frozen=True)
class Artifact:
    """An ``artifacts`` row."""

    id: str
    kind: str
    sha256: str
    size: int
    created_by: str
    created_at: str | None
    task_id: str | None = None
    attempt_id: str | None = None
    revision: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Artifact:
        """Build an artifact from an ``artifacts`` row."""
        meta_raw = row["meta"]
        meta_dict = json.loads(meta_raw) if meta_raw else {}
        return cls(
            id=row["id"],
            kind=row["kind"],
            sha256=row["sha256"],
            size=row["size"],
            created_by=row["created_by"],
            created_at=row["created_at"],
            task_id=row["task_id"],
            attempt_id=row["attempt_id"],
            revision=row["revision"],
            meta=meta_dict,
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible representation."""
        return {
            "id": self.id,
            "kind": self.kind,
            "sha256": self.sha256,
            "size": self.size,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "revision": self.revision,
            "meta": self.meta,
        }


class ArtifactService:
    """Content-addressed artifact store and service."""

    def __init__(
        self,
        store: Store,
        data_dir: Path,
        clock: Clock,
        ids: IdFactory,
        max_artifact_bytes: int = 50 * 1024 * 1024,
    ) -> None:
        self._store = store
        self._data_dir = data_dir
        self._clock = clock
        self._ids = ids
        self._events = EventLog(clock, ids)
        self._max_bytes = max_artifact_bytes
        self._artifacts_dir = data_dir / "artifacts"
        self._tmp_dir = self._artifacts_dir / "tmp"

    def content_path(self, sha256: str) -> Path:
        """Return the filesystem path for an artifact's content."""
        return self._artifacts_dir / sha256[:2] / sha256

    def put(
        self,
        actor: str,
        stream_or_bytes: BinaryIO | bytes,
        kind: str,
        meta: dict[str, Any] | None = None,
        task_id: str | None = None,
        attempt_id: str | None = None,
        revision: str | None = None,
        *,
        idempotency_key: str,
    ) -> Artifact:
        """Stream/write content to disk outside a transaction, then record the row and emit event."""
        if not kind or not kind.strip():
            raise DomainValidationError("kind must be a non-empty string")

        with maintenance_lock(self._data_dir):
            # Refuse before any bytes are written; the transaction below checks again.
            with self._store.read() as rx:
                self._authorize(rx, actor, Operation.ARTIFACT_PUT, task_id)

            self._tmp_dir.mkdir(parents=True, exist_ok=True)
            temp_path = self._tmp_dir / f"put_{self._ids.new()}.tmp"

            hasher = hashlib.sha256()
            size = 0

            try:
                with temp_path.open("wb") as dst:
                    if isinstance(stream_or_bytes, bytes):
                        size = len(stream_or_bytes)
                        if size > self._max_bytes:
                            raise ArtifactTooLarge(size, self._max_bytes)
                        hasher.update(stream_or_bytes)
                        dst.write(stream_or_bytes)
                    else:
                        while True:
                            chunk = stream_or_bytes.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > self._max_bytes:
                                raise ArtifactTooLarge(size, self._max_bytes)
                            hasher.update(chunk)
                            dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())

                sha256 = hasher.hexdigest()
                dest_path = self.content_path(sha256)
                dest_path.parent.mkdir(parents=True, exist_ok=True)

                if dest_path.exists():
                    temp_path.unlink(missing_ok=True)
                else:
                    os.replace(temp_path, dest_path)
            except BaseException:
                temp_path.unlink(missing_ok=True)
                raise

            request = {
                "sha256": sha256,
                "kind": kind,
                "meta": meta or {},
                "task_id": task_id,
                "attempt_id": attempt_id,
                "revision": revision,
            }
            with self._store.write() as tx:
                self._authorize(tx, actor, Operation.ARTIFACT_PUT, task_id)

                def publish(tx: Tx) -> dict[str, Any]:
                    if (
                        attempt_id is not None
                        and tx.fetchone("SELECT id FROM task_attempts WHERE id = ?", (attempt_id,)) is None
                    ):
                        raise NotFound("attempt", attempt_id)
                    existing = tx.fetchone(
                        "SELECT * FROM artifacts WHERE task_id IS ? AND attempt_id IS ? "
                        "AND kind = ? AND sha256 = ?",
                        (task_id, attempt_id, kind, sha256),
                    )
                    if existing is not None:
                        return Artifact.from_row(existing).to_dict()

                    artifact_id = self._ids.new()
                    now_str = format_ts(self._clock.now())
                    meta_dict = meta or {}
                    meta_json = json.dumps(
                        meta_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    )

                    tx.execute(
                        "INSERT INTO artifacts "
                        "(id, task_id, attempt_id, kind, sha256, size, revision, meta, "
                        "created_by, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            artifact_id,
                            task_id,
                            attempt_id,
                            kind,
                            sha256,
                            size,
                            revision,
                            meta_json,
                            actor,
                            now_str,
                        ),
                    )

                    self._events.emit(
                        tx,
                        entity="artifact",
                        entity_id=artifact_id,
                        type=ev.ARTIFACT_STORED,
                        actor=actor,
                        details={
                            "kind": kind,
                            "sha256": sha256,
                            "size": size,
                            "task_id": task_id,
                            "attempt_id": attempt_id,
                            "revision": revision,
                        },
                    )

                    row = tx.fetchone("SELECT * FROM artifacts WHERE id = ?", (artifact_id,))
                    assert row is not None
                    return Artifact.from_row(row).to_dict()

                result = run_idempotent(
                    tx, self._clock, actor, "artifact.put", idempotency_key, request, publish
                )
                return Artifact(**result)

    @staticmethod
    def _authorize(db: Tx | Rx, actor: str, operation: Operation, task_id: str | None) -> None:
        """Artifacts follow task access; task-less artifacts are for owner and controller."""
        acting = load_actor(db, actor)
        if task_id is None:
            authorize(acting, operation, Context())
            return
        row = db.fetchone("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise NotFound("task", task_id)
        authorize(acting, operation, Context.for_task(row))

    def get_for(self, actor: str, artifact_id: str) -> Artifact:
        """``artifact.read``: metadata of an artifact if ``actor`` may access its task."""
        art = self.get(artifact_id)
        with self._store.read() as rx:
            self._authorize(rx, actor, Operation.ARTIFACT_READ, art.task_id)
        return art

    def open_for(self, actor: str, artifact_id: str) -> BinaryIO:
        """``artifact.read``: verified content reader if ``actor`` may access its task."""
        self.get_for(actor, artifact_id)
        return self.open(artifact_id)

    def get(self, artifact_id: str) -> Artifact:
        """Fetch metadata for an artifact by id."""
        with self._store.read() as rx:
            row = rx.fetchone("SELECT * FROM artifacts WHERE id = ?", (artifact_id,))
            if row is None:
                raise NotFound("artifact", artifact_id)
            return Artifact.from_row(row)

    def open(self, artifact_id: str) -> BinaryIO:
        """Verify size and SHA-256 on read, returning an open binary reader."""
        art = self.get(artifact_id)
        path = self.content_path(art.sha256)
        if not path.is_file():
            raise ArtifactCorrupt(artifact_id, f"content file missing: {path}")

        stat = path.stat()
        if stat.st_size != art.size:
            raise ArtifactCorrupt(artifact_id, f"size mismatch: expected {art.size}, got {stat.st_size}")

        hasher = hashlib.sha256()
        with path.open("rb") as f:
            while chunk := f.read(_CHUNK_SIZE):
                hasher.update(chunk)
        actual_sha = hasher.hexdigest()
        if actual_sha != art.sha256:
            raise ArtifactCorrupt(artifact_id, f"sha256 mismatch: expected {art.sha256}, got {actual_sha}")

        return path.open("rb")

    def read_bytes(self, artifact_id: str) -> bytes:
        """Read full artifact content as bytes after verification."""
        with self.open(artifact_id) as f:
            return f.read()

    def gc(self) -> list[str]:
        """List and remove orphan files in the artifact store (database rows win)."""
        with maintenance_lock(self._data_dir):
            with self._store.read() as rx:
                rows = rx.fetchall("SELECT DISTINCT sha256 FROM artifacts")
                known_shas = {r["sha256"] for r in rows}

            return _remove_orphans(self._data_dir, known_shas)


def gc_artifacts(data_dir: Path, db_path: Path) -> list[str]:
    """Collect orphans using a genuinely read-only database connection."""
    with maintenance_lock(data_dir):
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            known_shas = {row[0] for row in conn.execute("SELECT DISTINCT sha256 FROM artifacts")}
        return _remove_orphans(data_dir, known_shas)


def _remove_orphans(data_dir: Path, known_shas: set[str]) -> list[str]:
    artifacts_dir = data_dir / "artifacts"
    tmp_dir = artifacts_dir / "tmp"
    removed: list[str] = []

    # 1. Clean tmp directory
    if tmp_dir.is_dir():
        for item in tmp_dir.iterdir():
            if item.is_file():
                removed.append(str(item))
                item.unlink(missing_ok=True)

    # 2. Clean prefix subdirectories
    if artifacts_dir.is_dir():
        for prefix_dir in artifacts_dir.iterdir():
            if not prefix_dir.is_dir() or prefix_dir.name == "tmp":
                continue
            for content_file in prefix_dir.iterdir():
                if content_file.is_file():
                    file_sha = content_file.name
                    if file_sha not in known_shas:
                        removed.append(str(content_file))
                        content_file.unlink(missing_ok=True)
            # Remove empty prefix directory if now empty
            with contextlib.suppress(OSError):
                prefix_dir.rmdir()

    return removed
