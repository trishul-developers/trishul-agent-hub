"""Tests for REST tasks API endpoints (H1.09)."""

from typing import Any
from uuid import uuid4

from tests.api.conftest import ApiEnv


def test_post_task_requires_idempotency_key(api_env: ApiEnv) -> None:
    res = api_env.client.post(
        "/v1/tasks",
        json={
            "kind": "impl",
            "title": "Task Without Key",
            "objective": "Objective",
            "acceptance": ["check 1"],
            "risk_tier": "low",
        },
    )
    assert res.status_code == 422
    data = res.json()
    assert data["error"] == "validation_error"


def test_post_and_get_task(api_env: ApiEnv) -> None:
    payload: dict[str, Any] = {
        "kind": "impl",
        "title": "First Task",
        "objective": "Deliver feature",
        "acceptance": {"tests": ["unit"]},
        "risk_tier": "tier1",
        "priority": 50,
    }
    headers = {"Idempotency-Key": "task-create-1"}

    res = api_env.client.post("/v1/tasks", json=payload, headers=headers)
    assert res.status_code == 201
    task = res.json()
    assert task["title"] == "First Task"
    assert task["status"] == "DRAFT"
    assert task["version"] == 1
    assert task["priority"] == 50
    assert task["project_id"] == api_env.project_id

    # Same request with same idempotency key returns stored result
    res_repeat = api_env.client.post("/v1/tasks", json=payload, headers=headers)
    assert res_repeat.status_code == 201
    assert res_repeat.json()["id"] == task["id"]

    # Same key with different request returns 409 IdempotencyConflict
    diff_payload = {**payload, "title": "Different Title"}
    res_conflict = api_env.client.post("/v1/tasks", json=diff_payload, headers=headers)
    assert res_conflict.status_code == 409
    assert res_conflict.json()["error"] == "idempotency_conflict"

    # GET /v1/tasks/{id}
    res_get = api_env.client.get(f"/v1/tasks/{task['id']}")
    assert res_get.status_code == 200
    assert res_get.json() == task

    # GET /v1/tasks/{unknown} -> 404
    res_missing = api_env.client.get("/v1/tasks/nonexistent")
    assert res_missing.status_code == 404
    assert res_missing.json()["error"] == "not_found"


def test_list_tasks_filtering(api_env: ApiEnv) -> None:
    api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "T1", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "list-1"},
    )
    api_env.client.post(
        "/v1/tasks",
        json={"kind": "review", "title": "T2", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "list-2"},
    )

    res = api_env.client.get("/v1/tasks?kind=impl")
    assert res.status_code == 200
    tasks = res.json()
    assert len(tasks) == 1
    assert tasks[0]["kind"] == "impl"

    res_all = api_env.client.get("/v1/tasks")
    assert res_all.status_code == 200
    assert len(res_all.json()) == 2


def test_task_dependencies_and_cycle(api_env: ApiEnv) -> None:
    res_a = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "A", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "dep-a"},
    )
    res_b = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "B", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "dep-b"},
    )
    a = res_a.json()
    b = res_b.json()

    # Add dependency: B depends on A
    res_dep = api_env.client.post(
        f"/v1/tasks/{b['id']}/dependencies",
        json={"prerequisite_id": a["id"], "expected_version": b["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_dep.status_code == 200
    b_updated = res_dep.json()
    assert b_updated["version"] == b["version"] + 1

    # Adding A depends on B closes a cycle -> 409 dependency_cycle
    res_cycle = api_env.client.post(
        f"/v1/tasks/{a['id']}/dependencies",
        json={"prerequisite_id": b["id"], "expected_version": a["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_cycle.status_code == 409
    assert res_cycle.json()["error"] == "dependency_cycle"


def test_task_transition_and_version_conflict(api_env: ApiEnv) -> None:
    res = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "trans-1"},
    )
    t = res.json()

    # Transition with stale version -> 409 version_conflict
    res_stale = api_env.client.post(
        f"/v1/tasks/{t['id']}/transition",
        json={"to": "READY", "expected_version": 999},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_stale.status_code == 409
    assert res_stale.json()["error"] == "version_conflict"

    # Legal transition DRAFT -> READY
    res_ready = api_env.client.post(
        f"/v1/tasks/{t['id']}/transition",
        json={"to": "READY", "expected_version": t["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_ready.status_code == 200
    assert res_ready.json()["status"] == "READY"

    # Illegal transition READY -> AWAITING_REVIEW -> 409 illegal_transition
    res_illegal = api_env.client.post(
        f"/v1/tasks/{t['id']}/transition",
        json={"to": "AWAITING_REVIEW", "expected_version": res_ready.json()["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert res_illegal.status_code == 409
    assert res_illegal.json()["error"] == "illegal_transition"


def test_task_attempts_lifecycle(api_env: ApiEnv) -> None:
    res = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "T", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "attempt-t"},
    )
    t = res.json()

    # Move to READY
    t = api_env.client.post(
        f"/v1/tasks/{t['id']}/transition",
        json={"to": "READY", "expected_version": t["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()

    # Assign to worker
    worker = api_env.add_node("worker")
    worker_node = worker.node_id
    t = api_env.client.post(
        f"/v1/tasks/{t['id']}/assign",
        json={"owner_node": worker_node, "owner_provider": "codex", "expected_version": t["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    assert t["status"] == "ASSIGNED"

    # Start attempt
    att_res = worker.client.post(
        f"/v1/tasks/{t['id']}/attempts",
        json={"session_id": "sess-1", "expected_version": t["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    task = att_res["task"]
    attempt = att_res["attempt"]
    assert task["status"] == "RUNNING"
    assert attempt["n"] == 1

    # Submit candidate
    cand_res = worker.client.post(
        f"/v1/tasks/{task['id']}/attempts/{attempt['id']}/candidate",
        json={"revision": "rev1", "expected_version": task["version"]},
        headers={"Idempotency-Key": uuid4().hex},
    ).json()
    assert cand_res["task"]["status"] == "AWAITING_REVIEW"
    assert cand_res["attempt"]["outcome"] == "candidate"


def test_task_mutation_routes_require_nonblank_keys(api_env: ApiEnv) -> None:
    routes = (
        ("/v1/tasks", {"kind": "impl", "title": "T", "objective": "O", "acceptance": [], "risk_tier": "low"}),
        ("/v1/tasks/missing/dependencies", {"prerequisite_id": "x", "expected_version": 1}),
        ("/v1/tasks/missing/transition", {"to": "READY", "expected_version": 1}),
        ("/v1/tasks/missing/assign", {"owner_node": "x", "owner_provider": "p", "expected_version": 1}),
        ("/v1/tasks/missing/participants", {"node_ids": [], "expected_version": 1}),
        ("/v1/tasks/missing/attempts", {"expected_version": 1}),
        ("/v1/tasks/missing/attempts/x/candidate", {"revision": "r", "expected_version": 1}),
        ("/v1/tasks/missing/attempts/x/fail", {"reason": "r", "expected_version": 1}),
    )
    for url, body in routes:
        assert api_env.client.post(url, json=body).status_code == 422
        assert api_env.client.post(url, json=body, headers={"Idempotency-Key": "  "}).status_code == 422
