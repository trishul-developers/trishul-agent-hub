"""H1.10 / A1.10: Crash safety test with SIGKILL during write loops."""

import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate


def _assert_complete_dependency_sets(actual: dict[str, set[str]], expected: dict[str, set[str]]) -> None:
    for task_id, prerequisites in expected.items():
        observed = actual.get(task_id, set())
        assert observed in (set(), prerequisites), f"partial dependency set for {task_id}: {observed}"


def test_dependency_set_oracle_rejects_partial_set() -> None:
    expected = {"task": {"a", "b", "c"}}
    _assert_complete_dependency_sets({}, expected)
    _assert_complete_dependency_sets({"task": {"a", "b", "c"}}, expected)
    with pytest.raises(AssertionError, match="partial dependency set"):
        _assert_complete_dependency_sets({"task": {"a"}}, expected)


@pytest.mark.slow
def test_a1_10_crash_safety_20_iterations(tmp_path: Path) -> None:
    # Create tasks in a loop, then pause inside a multi-edge write for SIGKILL.
    worker_script = """
import sys
import time
from pathlib import Path
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.domain.tasks import TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store

db_path = Path(sys.argv[1])
owner = sys.argv[2]
project = sys.argv[3]
clock = SystemClock()
ids = IdFactory(clock)
store = Store(db_path)
svc = TaskService(store, clock, ids)
counter = 0

while counter < 10:
    counter += 1
    fa = TaskFields(kind="impl", title=f"A_{counter}", objective="O", acceptance=["A"], risk_tier="low")
    fb = TaskFields(kind="impl", title=f"B_{counter}", objective="O", acceptance=["B"], risk_tier="low")
    ta = svc.create_task(owner, project, fa, idempotency_key=ids.new())
    tb = svc.create_task(owner, project, fb, idempotency_key=ids.new())
    # Multi-row transaction: updates tb and inserts into task_dependencies
    tb = svc.add_dependency(owner, tb.id, ta.id, tb.version, idempotency_key=ids.new())

fields = TaskFields(kind="impl", title="batch", objective="O", acceptance=["A"], risk_tier="low")
prereqs = [svc.create_task(owner, project, fields, idempotency_key=ids.new()).id for _ in range(3)]
control = svc.create_task(owner, project, fields, idempotency_key=ids.new()).id
interrupted = svc.create_task(owner, project, fields, idempotency_key=ids.new()).id
sql = "INSERT INTO task_dependencies (task_id, prerequisite_id) VALUES (?, ?)"
with store.write() as tx:
    for prereq in prereqs:
        tx.execute(sql, (control, prereq))
# The marker is written after one insert, before the transaction can commit.
with store.write() as tx:
    tx.execute(sql, (interrupted, prereqs[0]))
    marker = Path(sys.argv[4])
    pending = marker.with_suffix(".pending")
    pending.write_text("\\n".join([control, interrupted, *prereqs]))
    pending.rename(marker)
    time.sleep(60)
    for prereq in prereqs[1:]:
        tx.execute(sql, (interrupted, prereq))
"""

    clock = SystemClock()
    ids = IdFactory(clock)
    iterations = 20
    for i in range(iterations):
        db_path = tmp_path / f"crash_test_{i}.db"
        with Store(db_path) as s:
            migrate(s, ids, clock)
            with s.read() as rx:
                owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")["id"]
            project = ids.new()
            with s.write() as tx:
                tx.execute(
                    "INSERT INTO projects (id, name, created_at) VALUES (?, 'p', '2026-10-26T10:00:00.000Z')",
                    (project,),
                )

        marker = tmp_path / f"ready_{i}"
        proc = subprocess.Popen(
            [sys.executable, "-c", worker_script, str(db_path), owner, project, str(marker)]
        )

        # Poll until the child process has committed at least one task.created event
        deadline = time.monotonic() + 10.0
        committed = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    f"Iteration {i}: worker process exited unexpectedly with code {proc.returncode}"
                )
            try:
                conn = sqlite3.connect(str(db_path), timeout=0.5)
                try:
                    row = conn.execute("SELECT 1 FROM events WHERE type = 'task.created' LIMIT 1").fetchone()
                    if row is not None:
                        committed = True
                        break
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                pass
            time.sleep(0.02)

        assert committed, (
            f"Iteration {i}: timed out waiting for worker to commit first task.created event within 10s"
        )

        # Deliberately hold the test transaction open until the parent kills it.
        deadline = time.monotonic() + 10.0
        while not marker.exists() and time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f"Iteration {i}: worker exited before controlled transaction")
            time.sleep(0.01)
        assert marker.exists(), f"Iteration {i}: timed out waiting for controlled transaction"
        time.sleep(random.uniform(0.2, 1.0))

        # Send SIGKILL
        proc.kill()
        proc.wait()
        control, interrupted, *prereqs = marker.read_text().splitlines()

        # Reopen and assert integrity and consistency
        try:
            reopened = Store(db_path)
        except sqlite3.OperationalError as exc:
            exc.add_note(f"SQLite error: {getattr(exc, 'sqlite_errorname', 'unknown')}")
            raise
        with reopened as store, store.read() as rx:
            integrity = rx.fetchone("PRAGMA integrity_check")
            assert integrity is not None, f"Iteration {i}: integrity check returned None"
            assert integrity[0] == "ok", f"Iteration {i}: integrity check failed: {integrity[0]}"

            task_rows = rx.fetchall("SELECT id FROM tasks")
            event_rows = rx.fetchall("SELECT entity_id FROM events WHERE type = 'task.created'")

            task_ids = {r["id"] for r in task_rows}
            event_task_ids = {r["entity_id"] for r in event_rows}

            # Ensure at least some tasks were actually created during the window
            assert len(task_ids) > 0, f"Iteration {i}: no tasks were created before SIGKILL"

            # Every task row has a task.created event and vice versa
            diff = task_ids ^ event_task_ids
            assert task_ids == event_task_ids, f"Iteration {i}: task/event mismatch: {diff}"

            # No task has a partial set of dependency rows:
            # Every dependency edge (task_id, prerequisite_id) must have both tasks existing in `tasks`
            dep_rows = rx.fetchall("SELECT task_id, prerequisite_id FROM task_dependencies")
            actual: dict[str, set[str]] = {}
            for dep in dep_rows:
                actual.setdefault(dep["task_id"], set()).add(dep["prerequisite_id"])
            _assert_complete_dependency_sets(actual, {control: set(prereqs), interrupted: set(prereqs)})
            assert actual.get(control) == set(prereqs), f"Iteration {i}: control batch missing"
            assert interrupted not in actual, f"Iteration {i}: uncommitted batch survived"
            for dep in dep_rows:
                assert dep["task_id"] in task_ids, f"Iteration {i}: orphan dependent in task_dependencies"
                assert dep["prerequisite_id"] in task_ids, (
                    f"Iteration {i}: orphan prereq in task_dependencies"
                )


@pytest.mark.slow
def test_a1_10_randomized_live_writes_20_iterations(tmp_path: Path) -> None:
    # Continuously exercise service writes until the parent sends SIGKILL.
    worker_script = """
import sys
from pathlib import Path
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.domain.tasks import TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store

db_path = Path(sys.argv[1])
owner = sys.argv[2]
project = sys.argv[3]
clock = SystemClock()
ids = IdFactory(clock)
store = Store(db_path)
svc = TaskService(store, clock, ids)
counter = 0

while True:
    counter += 1
    fa = TaskFields(kind="impl", title=f"A_{counter}", objective="O", acceptance=["A"], risk_tier="low")
    fb = TaskFields(kind="impl", title=f"B_{counter}", objective="O", acceptance=["B"], risk_tier="low")
    ta = svc.create_task(owner, project, fa, idempotency_key=ids.new())
    tb = svc.create_task(owner, project, fb, idempotency_key=ids.new())
    # Multi-row transaction: updates tb and inserts into task_dependencies
    tb = svc.add_dependency(owner, tb.id, ta.id, tb.version, idempotency_key=ids.new())
"""

    clock = SystemClock()
    ids = IdFactory(clock)
    iterations = 20
    for i in range(iterations):
        db_path = tmp_path / f"crash_test_{i}.db"
        with Store(db_path) as s:
            migrate(s, ids, clock)
            with s.read() as rx:
                owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")["id"]
            project = ids.new()
            with s.write() as tx:
                tx.execute(
                    "INSERT INTO projects (id, name, created_at) VALUES (?, 'p', '2026-10-26T10:00:00.000Z')",
                    (project,),
                )

        proc = subprocess.Popen([sys.executable, "-c", worker_script, str(db_path), owner, project])

        # Poll until the child process has committed at least one task.created event
        deadline = time.monotonic() + 10.0
        committed = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(
                    f"Iteration {i}: worker process exited unexpectedly with code {proc.returncode}"
                )
            try:
                conn = sqlite3.connect(str(db_path), timeout=0.5)
                try:
                    row = conn.execute("SELECT 1 FROM events WHERE type = 'task.created' LIMIT 1").fetchone()
                    if row is not None:
                        committed = True
                        break
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                pass
            time.sleep(0.02)

        assert committed, (
            f"Iteration {i}: timed out waiting for worker to commit first task.created event within 10s"
        )

        # Vary the SIGKILL landing point inside the write loop
        time.sleep(random.uniform(0.2, 1.0))

        # Send SIGKILL
        proc.kill()
        proc.wait()

        # Reopen and assert integrity and consistency
        with Store(db_path) as store, store.read() as rx:
            integrity = rx.fetchone("PRAGMA integrity_check")
            assert integrity is not None, f"Iteration {i}: integrity check returned None"
            assert integrity[0] == "ok", f"Iteration {i}: integrity check failed: {integrity[0]}"

            task_rows = rx.fetchall("SELECT id FROM tasks")
            event_rows = rx.fetchall("SELECT entity_id FROM events WHERE type = 'task.created'")

            task_ids = {r["id"] for r in task_rows}
            event_task_ids = {r["entity_id"] for r in event_rows}

            # Ensure at least some tasks were actually created during the window
            assert len(task_ids) > 0, f"Iteration {i}: no tasks were created before SIGKILL"

            # Every task row has a task.created event and vice versa
            diff = task_ids ^ event_task_ids
            assert task_ids == event_task_ids, f"Iteration {i}: task/event mismatch: {diff}"

            # Every dependency edge must reference existing tasks.
            dep_rows = rx.fetchall("SELECT task_id, prerequisite_id FROM task_dependencies")
            for dep in dep_rows:
                assert dep["task_id"] in task_ids, f"Iteration {i}: orphan dependent in task_dependencies"
                assert dep["prerequisite_id"] in task_ids, (
                    f"Iteration {i}: orphan prereq in task_dependencies"
                )
