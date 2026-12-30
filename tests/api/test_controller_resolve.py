"""p6-fix1: a controller resolves task-less escalations (PLAN_V2 section 5.1); a specialist may not."""

from typing import Any

import yaml

from tests.agent_helpers import finish_run, new_agent, new_runner, post, scalar, start_run
from tests.api.conftest import ApiEnv, Who


def _catalog_change_escalation(env: ApiEnv, controller: Who) -> str:
    live = env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"]["providers.yaml"])
    data["providers"]["claude"]["daily_runs"] = 41
    res = post(
        controller.client,
        "/v1/catalog/apply",
        {
            "files": {"providers.yaml": yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "bump",
        },
    )
    assert res.status_code == 403, res.text
    escalation_id: str = res.json()["details"]["escalation_id"]
    return escalation_id


def _provider_limit_escalation(env: ApiEnv) -> str:
    runner = new_runner(env)
    agent = "agent.core-engineer.1"
    new_agent(env, "runner.a", agent)
    run = start_run(runner, agent).json()
    assert finish_run(runner, run["run_id"], "limited").status_code == 200
    escalation_id: str = scalar(env, "SELECT id FROM escalations WHERE cause = 'provider_limit'")
    return escalation_id


def _resolve(who: Who, escalation_id: str, version: int = 1) -> Any:
    return post(
        who.client,
        f"/v1/escalations/{escalation_id}/resolve",
        {"resolution": "approved", "expected_version": version},
    )


def _assert_resolved_by(env: ApiEnv, escalation_id: str, node_id: str, cause: str) -> None:
    with env.store.read() as rx:
        row = rx.fetchone("SELECT * FROM escalations WHERE id = ?", (escalation_id,))
        events = rx.fetchall(
            "SELECT actor_node, entity, entity_id FROM events WHERE type = 'escalation.resolved'"
        )
    assert row is not None
    assert (row["state"], row["version"], row["resolved_by"]) == ("resolved", 2, node_id)
    assert row["task_id"] is None and row["cause"] == cause
    # the state change and its event are written together: exactly one of each
    assert [(e["actor_node"], e["entity"], e["entity_id"]) for e in events] == [
        (node_id, "escalation", escalation_id)
    ]


def test_controller_resolves_a_task_less_catalog_change_escalation(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    escalation_id = _catalog_change_escalation(api_env, controller)

    res = _resolve(controller, escalation_id)

    assert res.status_code == 200, res.text
    assert res.json()["state"] == "resolved"
    _assert_resolved_by(api_env, escalation_id, controller.node_id, "catalog_change")


def test_controller_resolves_a_task_less_provider_limit_escalation(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    escalation_id = _provider_limit_escalation(api_env)

    res = _resolve(controller, escalation_id)

    assert res.status_code == 200, res.text
    _assert_resolved_by(api_env, escalation_id, controller.node_id, "provider_limit")


def test_specialist_still_cannot_resolve_task_less_escalations(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    specialist = api_env.add_node("agent.core-engineer.9")
    catalog_id = _catalog_change_escalation(api_env, controller)
    limit_id = _provider_limit_escalation(api_env)

    for escalation_id in (catalog_id, limit_id):
        assert _resolve(specialist, escalation_id).status_code == 403
        assert scalar(api_env, "SELECT state FROM escalations WHERE id = ?", (escalation_id,)) == "open"
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'escalation.resolved'") == 0
