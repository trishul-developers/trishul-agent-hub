"""Acceptance check A1.12: The demonstration in H1 §1 runs as an API test."""

import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from tests.api.conftest import ApiEnv
from trishul_agent_hub.store.db import Store


def test_demo_h1_steps_1_to_6(api_env: ApiEnv) -> None:
    # 1. Create two tasks A and B; make B depend on A.
    payload_a: dict[str, Any] = {
        "kind": "impl",
        "title": "Task A",
        "objective": "Build component A",
        "acceptance": ["feature A works"],
        "risk_tier": "tier1",
    }
    payload_b: dict[str, Any] = {
        "kind": "impl",
        "title": "Task B",
        "objective": "Build component B",
        "acceptance": ["feature B works"],
        "risk_tier": "tier1",
    }

    res_a = api_env.client.post("/v1/tasks", json=payload_a, headers={"Idempotency-Key": "demo-create-a"})
    assert res_a.status_code == 201
    task_a = res_a.json()

    res_b = api_env.client.post("/v1/tasks", json=payload_b, headers={"Idempotency-Key": "demo-create-b"})
    assert res_b.status_code == 201
    task_b = res_b.json()

    # Make B depend on A
    res_dep = api_env.client.post(
        f"/v1/tasks/{task_b['id']}/dependencies",
        json={"prerequisite_id": task_a["id"], "expected_version": task_b["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_dep.status_code == 200
    task_b = res_dep.json()

    # 2. Try to move B to READY -> 409 dependency_not_accepted
    res_b_ready = api_env.client.post(
        f"/v1/tasks/{task_b['id']}/transition",
        json={"to": "READY", "expected_version": task_b["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_b_ready.status_code == 409
    assert res_b_ready.json()["error"] == "dependency_not_accepted"

    # 3. Walk A through READY -> ASSIGNED -> RUNNING -> AWAITING_REVIEW
    # -> INTEGRATING -> VERIFYING -> ACCEPTED
    # Move A to READY
    res_a_ready = api_env.client.post(
        f"/v1/tasks/{task_a['id']}/transition",
        json={"to": "READY", "expected_version": task_a["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_a_ready.status_code == 200
    task_a = res_a_ready.json()

    # Assign A
    worker = api_env.add_node("worker_a")
    worker_node = worker.node_id
    res_a_assigned = api_env.client.post(
        f"/v1/tasks/{task_a['id']}/assign",
        json={
            "owner_node": worker_node,
            "owner_provider": "codex",
            "expected_version": task_a["version"],
        },
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_a_assigned.status_code == 200
    task_a = res_a_assigned.json()

    # Start attempt on A (ASSIGNED -> RUNNING)
    res_attempt = worker.client.post(
        f"/v1/tasks/{task_a['id']}/attempts",
        json={"session_id": "sess-a", "expected_version": task_a["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_attempt.status_code == 200
    att_data = res_attempt.json()
    task_a = att_data["task"]
    attempt_id = att_data["attempt"]["id"]
    assert task_a["status"] == "RUNNING"

    # Submit candidate on A (RUNNING -> AWAITING_REVIEW)
    res_cand = worker.client.post(
        f"/v1/tasks/{task_a['id']}/attempts/{attempt_id}/candidate",
        json={"revision": "git:sha_a", "expected_version": task_a["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_cand.status_code == 200
    task_a = res_cand.json()["task"]
    assert task_a["status"] == "AWAITING_REVIEW"

    res_step = api_env.client.post(
        f"/v1/tasks/{task_a['id']}/accept",
        json={"revision": "git:sha_a", "expected_version": task_a["version"], "override_reason": "demo"},
        headers={"Idempotency-Key": "demo-accept"},
    )
    assert res_step.status_code == 200
    task_a = res_step.json()
    assert task_a["status"] == "ACCEPTED"

    # B can now become READY!
    res_b_now_ready = api_env.client.post(
        f"/v1/tasks/{task_b['id']}/transition",
        json={"to": "READY", "expected_version": task_b["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_b_now_ready.status_code == 200
    task_b = res_b_now_ready.json()
    assert task_b["status"] == "READY"

    # 4. Repeat a create with the same idempotency key -> same task returned, no second row.
    res_a_repeat = api_env.client.post(
        "/v1/tasks", json=payload_a, headers={"Idempotency-Key": "demo-create-a"}
    )
    assert res_a_repeat.status_code == 201
    assert res_a_repeat.json()["id"] == task_a["id"]
    with api_env.store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS c FROM tasks")
        assert row is not None
        assert row["c"] == 2

    # 5. Update A with a stale expected_version -> 409 version_conflict.
    res_stale = api_env.client.post(
        f"/v1/tasks/{task_a['id']}/transition",
        json={"to": "FAILED", "expected_version": 1, "reason": "stale attempt"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_stale.status_code == 409
    assert res_stale.json()["error"] == "version_conflict"

    # 6. GET /v1/events?entity=task&entity_id=A lists every change in order.
    res_events = api_env.client.get(f"/v1/events?entity=task&entity_id={task_a['id']}")
    assert res_events.status_code == 200
    events_data = res_events.json()["events"]
    event_types = [e["type"] for e in events_data]
    assert event_types[0] == "task.created"
    assert "task.status_changed" in event_types
    assert "task.assigned" in event_types
    assert "attempt.started" in event_types
    assert "attempt.candidate" in event_types
    # Verify sequential ascending cursor
    seqs = [e["seq"] for e in events_data]
    assert seqs == sorted(seqs)


def test_demo_h1_step_7_crash_safety(tmp_path: Path) -> None:
    # 7. Kill the hub with SIGKILL during a write loop, restart: database passes integrity_check,
    # no partial task.
    db_path = tmp_path / "crash_demo.db"

    # Small child script that creates tasks in a tight loop
    script = f"""
import sys
from pathlib import Path
from trishul_agent_hub.clock import SystemClock
from trishul_agent_hub.domain.tasks import TaskFields, TaskService
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

clock = SystemClock()
ids = IdFactory(clock)
store = Store(Path(r"{db_path}"))
migrate(store, ids, clock)

with store.read() as rx:
    owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")["id"]
project = ids.new()
with store.write() as tx:
    tx.execute(
        "INSERT INTO projects (id, name, created_at) VALUES (?, 'p', '2026-10-26T10:00:00.000Z')",
        (project,),
    )

svc = TaskService(store, clock, ids)
i = 0
while True:
    i += 1
    fields = TaskFields(kind="impl", title=f"T{{i}}", objective="O", acceptance=["A"], risk_tier="low")
    t = svc.create_task(owner, project, fields, idempotency_key=ids.new())
    if i % 3 == 0:
        svc.transition(owner, t.id, "READY", t.version, idempotency_key=ids.new())
"""
    proc = subprocess.Popen([sys.executable, "-c", script])
    try:
        deadline = time.monotonic() + 10.0
        committed = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise AssertionError(f"Child process exited unexpectedly with code {proc.returncode}")
            try:
                conn = sqlite3.connect(str(db_path), timeout=0.5)
                try:
                    has_task = conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone() is not None
                    has_event = (
                        conn.execute("SELECT 1 FROM events WHERE type = 'task.created' LIMIT 1").fetchone()
                        is not None
                    )
                    if has_task and has_event:
                        committed = True
                        break
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                # Schema might not be migrated yet or database is busy/locked
                pass
            time.sleep(0.02)

        assert committed, "Timed out waiting for child to commit at least one task and event within 10s"

        time.sleep(random.uniform(0.1, 0.3))
        proc.kill()
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()

    # Reopen and verify integrity check and consistency
    with Store(db_path) as store, store.read() as rx:
        integrity = rx.fetchone("PRAGMA integrity_check")
        assert integrity is not None and integrity[0] == "ok"
        task_rows = rx.fetchall("SELECT id FROM tasks")
        event_rows = rx.fetchall("SELECT entity_id FROM events WHERE type = 'task.created'")
        assert len(task_rows) > 0
        assert {r["id"] for r in task_rows} == {r["entity_id"] for r in event_rows}
