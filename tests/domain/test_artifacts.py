"""H1.08 artifact store and acceptance check A1.8."""

import hashlib
import io
from pathlib import Path

import pytest

from tests.domain.conftest import Env
from trishul_agent_hub.domain.artifacts import Artifact, ArtifactService
from trishul_agent_hub.errors import (
    ArtifactCorrupt,
    ArtifactTooLarge,
)
from trishul_agent_hub.store.db import Store


@pytest.fixture
def artifact_service(env: Env, tmp_path: Path) -> ArtifactService:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return ArtifactService(env.store, data_dir, env.clock, env.ids, max_artifact_bytes=1024)


def test_put_and_get_artifact_metadata(artifact_service: ArtifactService, env: Env) -> None:
    content = b"hello artifact world"
    expected_sha = hashlib.sha256(content).hexdigest()

    art = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=content,
        kind="build_log",
        meta={"source": "test"},
        idempotency_key="existing-1",
    )

    assert isinstance(art, Artifact)
    assert art.kind == "build_log"
    assert art.sha256 == expected_sha
    assert art.size == len(content)
    assert art.meta == {"source": "test"}
    assert art.created_by == env.owner
    assert art.task_id is None
    assert art.attempt_id is None

    # Retrieve by id
    fetched = artifact_service.get(art.id)
    assert fetched == art


def test_put_emits_event(artifact_service: ArtifactService, env: Env) -> None:
    content = b"event test"
    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=content, kind="log", idempotency_key="existing-2"
    )

    events = env.events("artifact", art.id)
    assert len(events) == 1
    type_, details = events[0]
    assert type_ == "artifact.stored"
    assert details["kind"] == "log"
    assert details["sha256"] == art.sha256
    assert details["size"] == len(content)


def test_put_stream(artifact_service: ArtifactService, env: Env) -> None:
    content = b"streamed content data"
    stream = io.BytesIO(content)

    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=stream, kind="stream_kind", idempotency_key="existing-3"
    )
    assert art.size == len(content)
    with artifact_service.open(art.id) as f:
        assert f.read() == content


# ---------------------------------------------------------------- A1.8: Dedupe
def test_a1_8_dedupe_identical_task_attempt_kind_sha(artifact_service: ArtifactService, env: Env) -> None:
    task = env.new_task()
    content = b"duplicate test content"

    art1 = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=content,
        kind="evidence",
        task_id=task.id,
        idempotency_key="existing-4",
    )
    art2 = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=content,
        kind="evidence",
        task_id=task.id,
        idempotency_key="existing-5",
    )

    assert art1.id == art2.id
    # Only one event emitted because no second insertion occurred
    assert len(env.events("artifact", art1.id)) == 1


def test_a1_8_dedupe_different_tasks_shares_single_file(artifact_service: ArtifactService, env: Env) -> None:
    task1 = env.new_task(title="t1")
    task2 = env.new_task(title="t2")
    content = b"shared content bytes"

    art1 = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=content,
        kind="evidence",
        task_id=task1.id,
        idempotency_key="existing-6",
    )
    art2 = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=content,
        kind="evidence",
        task_id=task2.id,
        idempotency_key="existing-7",
    )

    assert art1.id != art2.id
    assert art1.sha256 == art2.sha256

    # Verify only one file exists on disk at <data_dir>/artifacts/<sha[:2]>/<sha>
    file_path = artifact_service.content_path(art1.sha256)
    assert file_path.is_file()

    # Read both
    assert artifact_service.read_bytes(art1.id) == content
    assert artifact_service.read_bytes(art2.id) == content


# ---------------------------------------------------------------- A1.8: Corrupt file detected on read
def test_a1_8_corrupt_file_tampered_content(artifact_service: ArtifactService, env: Env) -> None:
    content = b"original uncorrupted data"
    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=content, kind="log", idempotency_key="existing-8"
    )

    file_path = artifact_service.content_path(art.sha256)
    assert file_path.is_file()

    # Tamper with the file on disk
    file_path.write_bytes(b"tampered uncorrupted data")

    with pytest.raises(ArtifactCorrupt) as exc_info:
        artifact_service.open(art.id)
    assert exc_info.value.artifact_id == art.id
    assert "sha256 mismatch" in str(exc_info.value)


def test_a1_8_corrupt_file_size_mismatch(artifact_service: ArtifactService, env: Env) -> None:
    content = b"some regular data"
    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=content, kind="log", idempotency_key="existing-9"
    )

    file_path = artifact_service.content_path(art.sha256)
    file_path.write_bytes(b"truncated")

    with pytest.raises(ArtifactCorrupt) as exc_info:
        artifact_service.open(art.id)
    assert exc_info.value.artifact_id == art.id
    assert "size mismatch" in str(exc_info.value)


def test_a1_8_corrupt_file_missing_on_disk(artifact_service: ArtifactService, env: Env) -> None:
    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=b"file to delete", kind="log", idempotency_key="existing-10"
    )
    file_path = artifact_service.content_path(art.sha256)
    file_path.unlink()

    with pytest.raises(ArtifactCorrupt) as exc_info:
        artifact_service.open(art.id)
    assert exc_info.value.artifact_id == art.id


# ---------------------------------------------------------------- A1.8: Size limit enforced
def test_a1_8_size_limit_enforced(env: Env, tmp_path: Path) -> None:
    service = ArtifactService(env.store, tmp_path / "data", env.clock, env.ids, max_artifact_bytes=50)

    # 50 bytes is fine
    art = service.put(actor=env.owner, stream_or_bytes=b"x" * 50, kind="log", idempotency_key="existing-11")
    assert art.size == 50

    # 51 bytes raises ArtifactTooLarge
    with pytest.raises(ArtifactTooLarge) as exc_info:
        service.put(actor=env.owner, stream_or_bytes=b"x" * 51, kind="log", idempotency_key="existing-12")
    assert exc_info.value.size > 50
    assert exc_info.value.limit == 50

    # Verify no temp files left in artifacts/tmp/
    tmp_dir = tmp_path / "data" / "artifacts" / "tmp"
    if tmp_dir.exists():
        assert list(tmp_dir.iterdir()) == []


# ---------------------------------------------------------------- A1.8: No write tx during I/O
def test_a1_8_no_write_tx_during_file_io(artifact_service: ArtifactService, env: Env) -> None:
    in_tx_during_io: list[bool] = []

    class MonitoredStream:
        def __init__(self, data: bytes, store: Store) -> None:
            self._data = io.BytesIO(data)
            self._store = store

        def read(self, size: int = -1) -> bytes:
            in_tx_during_io.append(self._store._in_tx)
            return self._data.read(size)

    content = b"assert no transaction during io" * 10
    monitored = MonitoredStream(content, env.store)

    art = artifact_service.put(
        actor=env.owner,
        stream_or_bytes=monitored,  # type: ignore[arg-type]
        kind="stream",
        idempotency_key="existing-13",
    )

    assert len(in_tx_during_io) > 0
    assert not any(in_tx_during_io), "Store.write() transaction was open during file streaming/IO!"
    assert art.size == len(content)


# ---------------------------------------------------------------- Garbage collection
def test_artifacts_gc_removes_orphans_and_preserves_registered(
    artifact_service: ArtifactService, env: Env, tmp_path: Path
) -> None:
    # 1. Put a valid artifact
    art = artifact_service.put(
        actor=env.owner, stream_or_bytes=b"registered content", kind="log", idempotency_key="existing-14"
    )

    # 2. Plant an orphan artifact file directly in the filesystem
    orphan_content = b"orphan file content without db row"
    orphan_sha = hashlib.sha256(orphan_content).hexdigest()
    orphan_path = tmp_path / "data" / "artifacts" / orphan_sha[:2] / orphan_sha
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_bytes(orphan_content)

    # 3. Plant a leftover temp file
    temp_orphan = tmp_path / "data" / "artifacts" / "tmp" / "leftover.tmp"
    temp_orphan.parent.mkdir(parents=True, exist_ok=True)
    temp_orphan.write_bytes(b"temp garbage")

    assert orphan_path.is_file()
    assert temp_orphan.is_file()

    # Run GC
    removed = artifact_service.gc()

    # The orphan file and leftover tmp should be removed
    assert not orphan_path.exists()
    assert not temp_orphan.exists()
    assert any(orphan_sha in p for p in removed)

    # Registered artifact file remains intact
    assert artifact_service.content_path(art.sha256).is_file()
    assert artifact_service.read_bytes(art.id) == b"registered content"


def test_publish_idempotency_replay_and_conflict(artifact_service: ArtifactService, env: Env) -> None:
    from trishul_agent_hub.errors import IdempotencyConflict

    first = artifact_service.put(env.owner, b"first", "log", idempotency_key="key")
    assert artifact_service.put(env.owner, b"first", "log", idempotency_key="key") == first
    with pytest.raises(IdempotencyConflict):
        artifact_service.put(env.owner, b"second", "log", idempotency_key="key")
    with pytest.raises(IdempotencyConflict):
        artifact_service.put(env.owner, b"first", "log", meta={"x": 1}, idempotency_key="key")


def test_gc_waits_for_publication_and_preserves_committed_content(
    artifact_service: ArtifactService, env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess
    import sys
    import threading

    entered = threading.Event()
    release = threading.Event()
    original_replace = os.replace

    def paused_replace(src: object, dst: object) -> None:
        original_replace(src, dst)  # type: ignore[arg-type]
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(os, "replace", paused_replace)
    result: list[Artifact] = []
    thread = threading.Thread(
        target=lambda: result.append(
            artifact_service.put(env.owner, b"in flight", "log", idempotency_key="race")
        )
    )
    thread.start()
    try:
        assert entered.wait(10)
        code = (
            "from pathlib import Path; from trishul_agent_hub.domain.artifacts import gc_artifacts; "
            f"gc_artifacts(Path({str(tmp_path / 'data')!r}), Path({str(tmp_path / 'hub.db')!r}))"
        )
        proc = subprocess.Popen([sys.executable, "-c", code])
        try:
            with pytest.raises(subprocess.TimeoutExpired):
                proc.wait(timeout=0.5)
        finally:
            release.set()
            thread.join(timeout=10)
        assert proc.wait(timeout=10) == 0
        assert result and artifact_service.read_bytes(result[0].id) == b"in flight"
    finally:
        release.set()
        thread.join(timeout=10)


def test_gc_recovers_after_process_dies_holding_lock(tmp_path: Path) -> None:
    import subprocess
    import sys

    from trishul_agent_hub.domain.artifacts import maintenance_lock

    data = tmp_path / "data"
    code = (
        "from pathlib import Path; from trishul_agent_hub.domain.artifacts import maintenance_lock; "
        f"lock=maintenance_lock(Path({str(data)!r})); lock.__enter__(); "
        "print('locked', flush=True); input()"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdout is not None
    try:
        assert proc.stdout.readline().rstrip(b"\r\n") == b"locked"
        proc.kill()
        proc.wait(timeout=10)
        with maintenance_lock(data):
            assert True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if proc.stdin is not None:
            proc.stdin.close()
        proc.stdout.close()


def test_gc_cleans_content_left_by_failed_publication(
    artifact_service: ArtifactService, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    replace = os.replace

    def fail_after_replace(src: object, dst: object) -> None:
        replace(src, dst)  # type: ignore[arg-type]
        raise OSError("simulated crash after file placement")

    monkeypatch.setattr(os, "replace", fail_after_replace)
    with pytest.raises(OSError, match="simulated crash"):
        artifact_service.put(env.owner, b"orphan", "log", idempotency_key="crash")
    path = artifact_service.content_path(hashlib.sha256(b"orphan").hexdigest())
    assert path.is_file()
    assert str(path) in artifact_service.gc()
    assert not path.exists()
