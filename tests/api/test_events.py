"""Tests for REST events API endpoints (H1.09)."""

from tests.api.conftest import ApiEnv


def test_get_events(api_env: ApiEnv) -> None:
    # Create two tasks to generate events
    res_a = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "A", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "ev-a"},
    )
    res_b = api_env.client.post(
        "/v1/tasks",
        json={"kind": "impl", "title": "B", "objective": "O", "acceptance": ["A"], "risk_tier": "low"},
        headers={"Idempotency-Key": "ev-b"},
    )
    assert res_a.status_code == 201
    assert res_b.status_code == 201
    task_a = res_a.json()

    # Query all events
    res = api_env.client.get("/v1/events")
    assert res.status_code == 200
    data = res.json()
    assert "events" in data
    assert "next_cursor" in data
    assert len(data["events"]) >= 2

    # Query events filtered by task A
    res_filter = api_env.client.get(f"/v1/events?entity=task&entity_id={task_a['id']}")
    assert res_filter.status_code == 200
    filtered_events = res_filter.json()["events"]
    assert len(filtered_events) == 1
    assert filtered_events[0]["entity_id"] == task_a["id"]
    assert filtered_events[0]["type"] == "task.created"

    # Query events cursor pagination
    first_seq = filtered_events[0]["seq"]
    res_cursor = api_env.client.get(f"/v1/events?cursor={first_seq}")
    assert res_cursor.status_code == 200
    events_after = res_cursor.json()["events"]
    assert all(e["seq"] > first_seq for e in events_after)
