"""Agent REST acceptance: AV.7 (agent rules), AV.8 (task_route), sessions, providers and bind."""

import secrets
from typing import Any

import yaml

from tests.agent_helpers import (
    CLAUDE_PROFILE,
    CORE_PROFILE,
    finish_run,
    new_agent,
    new_runner,
    post,
    scalar,
    start_run,
)
from tests.api.conftest import ApiEnv
from trishul_agent_hub.auth.tokens import generate_token, hash_token

ENGINEER = "agent.core-engineer.1"


def _patch(env: ApiEnv, identity: str, body: dict[str, Any], client: Any = None) -> Any:
    version = env.client.get(f"/v1/agents/{identity}").json()["version"]
    return (client or env.client).patch(
        f"/v1/agents/{identity}",
        json={"expected_version": version, **body},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )


def _create(env: ApiEnv, identity: str, runner: str | None, workdir: str | None, **extra: Any) -> Any:
    body: dict[str, Any] = {
        "identity": identity,
        "role": "core-engineer",
        "profile": CORE_PROFILE,
        "mode": "headless",
        "runner": runner,
        "workdir": workdir,
        **extra,
    }
    return post(env.client, "/v1/agents", body)


def _error(res: Any) -> str:
    return str(res.json()["error"])


def _guard(res: Any) -> str:
    assert res.json()["error"] == "guard_failed"
    return str(res.json()["details"]["guard"])


# ------------------------------------------------------------------ AV.7 agent rules


def test_av7_create_returns_the_agent_and_a_specialist_node(api_env: ApiEnv) -> None:
    new_runner(api_env)

    created = new_agent(api_env, "runner.a", ENGINEER)

    assert created["identity"] == ENGINEER
    assert created["kind"] == "specialist" and created["provider"] == "codex"
    assert created["role"] == "core-engineer" and created["profile"] == CORE_PROFILE
    assert created["runner"] == "runner.a" and created["workdir"] == "/work/" + ENGINEER
    assert created["status"] == "active" and created["version"] == 1
    assert api_env.client.get(f"/v1/agents/{ENGINEER}").json() == {
        **created,
        "current_run": None,
        "recent_runs": [],
        "sessions": [],
    }
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'agent.created'") == 1


def test_av7_provider_change_is_forbidden(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER)

    res = _patch(api_env, ENGINEER, {"profile": CLAUDE_PROFILE})

    assert res.status_code == 409 and _error(res) == "provider_change_forbidden"
    assert api_env.client.get(f"/v1/agents/{ENGINEER}").json()["profile"] == CORE_PROFILE


def test_av7_a_profile_outside_the_roles_pool_is_a_validation_error(api_env: ApiEnv) -> None:
    new_runner(api_env)

    res = _create(api_env, ENGINEER, "runner.a", "/work/x", profile="codex-luna-6.1-medium")

    assert res.status_code == 422
    assert scalar(api_env, "SELECT COUNT(*) FROM agents") == 0


def test_av7_unchanged_values_are_refused_and_a_role_change_inside_the_pool_applies(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER, role="performance")

    res = _patch(api_env, ENGINEER, {"profile": "codex-sol-6.1-high"})

    assert res.status_code == 422  # unchanged value is refused, not silently accepted
    other = _patch(api_env, ENGINEER, {"role": "core-engineer"})
    assert other.status_code == 200 and other.json()["role"] == "core-engineer"


def test_av7_workdir_must_stay_under_a_runner_root_on_a_posix_runner(api_env: ApiEnv) -> None:
    new_runner(api_env)

    for bad in ("/work/../etc", "/other/place", "relative/dir", "/WORK/case", "/work/a/../../x"):
        res = _create(api_env, ENGINEER, "runner.a", bad)
        assert res.status_code in (409, 422) and _error(res) == "workdir_invalid", bad
    assert scalar(api_env, "SELECT COUNT(*) FROM agents") == 0


def test_av7_windows_runner_rejects_dotdot_other_drive_and_accepts_case_variants(api_env: ApiEnv) -> None:
    new_runner(api_env, "runner.w", "windows", ["E:\\Work\\Roots"])

    for bad in ("E:\\Work\\Roots\\..\\x", "D:\\Work\\Roots\\a", "\\\\server\\share\\a", "work\\roots\\a"):
        res = _create(api_env, ENGINEER, "runner.w", bad)
        assert _error(res) == "workdir_invalid", bad
    ok = _create(api_env, ENGINEER, "runner.w", "e:/WORK/roots/Agent")

    assert ok.status_code == 201, ok.text


def test_av7_workdir_in_use_by_another_live_agent_even_by_case_variant(api_env: ApiEnv) -> None:
    new_runner(api_env, "runner.w", "windows", ["E:\\Work"])
    assert _create(api_env, "agent.core-engineer.1", "runner.w", "E:\\Work\\Shared").status_code == 201

    clash = _create(api_env, "agent.core-engineer.2", "runner.w", "e:/work/SHARED")

    assert clash.status_code in (409, 422) and _error(clash) == "workdir_in_use"
    assert scalar(api_env, "SELECT COUNT(*) FROM agents") == 1


def test_av7_posix_workdirs_differing_only_by_case_are_distinct(api_env: ApiEnv) -> None:
    new_runner(api_env)
    assert _create(api_env, "agent.core-engineer.1", "runner.a", "/work/Dir").status_code == 201

    assert _create(api_env, "agent.core-engineer.2", "runner.a", "/work/dir").status_code == 201
    dup = _create(api_env, "agent.core-engineer.3", "runner.a", "/work/dir")
    assert _error(dup) == "workdir_in_use"


def test_av7_retiring_frees_the_workdir_and_revokes_the_node_token(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER, workdir="/work/x")
    node_id = scalar(api_env, "SELECT id FROM nodes WHERE identity = ?", (ENGINEER,))
    api_env.tokens.issue_token(api_env.owner_id, node_id, hash_token(generate_token()), secrets.token_hex(8))
    assert scalar(api_env, "SELECT token_sha256 FROM nodes WHERE id = ?", (node_id,)) is not None
    version = api_env.client.get(f"/v1/agents/{ENGINEER}").json()["version"]

    retired = post(api_env.client, f"/v1/agents/{ENGINEER}/retire", {"expected_version": version})

    assert retired.status_code == 200 and retired.json()["status"] == "retired"
    assert scalar(api_env, "SELECT status FROM nodes WHERE identity = ?", (ENGINEER,)) == "retired"
    assert scalar(api_env, "SELECT token_sha256 FROM nodes WHERE id = ?", (node_id,)) is None
    assert _create(api_env, "agent.core-engineer.2", "runner.a", "/work/x").status_code == 201
    assert _patch(api_env, ENGINEER, {"workdir": "/work/y"}).status_code == 409
    again = post(api_env.client, f"/v1/agents/{ENGINEER}/retire", {"expected_version": version + 1})
    assert again.status_code == 409


def test_av7_runner_must_have_said_hello(api_env: ApiEnv) -> None:
    api_env.add_node("runner.silent", kind="runtime", provider=None, role=None)

    res = _create(api_env, ENGINEER, "runner.silent", "/work/x")

    assert res.status_code == 409 and _guard(res) == "runner_not_registered"


def test_av7_headless_needs_a_runner_and_workdir_together(api_env: ApiEnv) -> None:
    new_runner(api_env)

    assert _create(api_env, ENGINEER, None, None).status_code == 422
    assert _create(api_env, ENGINEER, "runner.a", None).status_code == 422
    interactive = _create(api_env, ENGINEER, None, None, mode="interactive")
    assert interactive.status_code == 201 and interactive.json()["workdir"] is None


def test_av7_stale_version_conflicts_and_replay_is_idempotent(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER)

    stale = api_env.client.patch(
        f"/v1/agents/{ENGINEER}",
        json={"expected_version": 9, "workdir": "/work/z"},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert stale.status_code == 409 and _error(stale) == "version_conflict"

    key = secrets.token_hex(8)
    body = {"expected_version": 1, "workdir": "/work/z"}
    first = api_env.client.patch(f"/v1/agents/{ENGINEER}", json=body, headers={"Idempotency-Key": key})
    second = api_env.client.patch(f"/v1/agents/{ENGINEER}", json=body, headers={"Idempotency-Key": key})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["version"] == 2


def test_av7_changing_placement_while_a_run_is_active_is_agent_busy(api_env: ApiEnv) -> None:
    runner = new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER)
    assert start_run(runner, ENGINEER).status_code == 201

    res = _patch(api_env, ENGINEER, {"workdir": "/work/elsewhere"})

    assert res.status_code == 409 and _guard(res) == "agent_busy"


def test_av7_only_owner_and_controller_manage_agents_by_default(api_env: ApiEnv) -> None:
    new_runner(api_env)
    specialist = api_env.add_node("agent.core-engineer.9")

    res = post(
        specialist.client,
        "/v1/agents",
        {"identity": ENGINEER, "role": "core-engineer", "profile": CORE_PROFILE, "mode": "interactive"},
    )

    assert res.status_code == 403


def test_av7_list_filters_and_unknown_agent(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    new_agent(api_env, "runner.a", "agent.core-engineer.2", profile=CLAUDE_PROFILE)

    assert len(api_env.client.get("/v1/agents").json()) == 2
    assert [a["identity"] for a in api_env.client.get("/v1/agents?provider=claude").json()] == [
        "agent.core-engineer.2"
    ]
    assert api_env.client.get("/v1/agents?role=performance").json() == []
    assert api_env.client.get("/v1/agents/nobody").status_code == 404


def test_av7_bind_owner_only_for_an_existing_controller_node(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    body = {"identity": "agent.controller.1", "profile": "claude-sonnet-5.5-medium", "mode": "interactive"}

    assert post(controller.client, "/v1/agents/bind", body).status_code == 403
    bound = post(api_env.client, "/v1/agents/bind", {**body, "role": "controller"})
    assert bound.status_code == 201, bound.text
    assert bound.json()["role"] == "controller" and bound.json()["provider"] == "claude"
    again = post(api_env.client, "/v1/agents/bind", body)
    assert again.status_code == 409 and _guard(again) == "agent_exists"
    runtime = post(api_env.client, "/v1/agents/bind", {**body, "identity": "owner"})
    assert runtime.status_code == 409 and _guard(runtime) == "kind_not_bindable"
    assert post(api_env.client, "/v1/agents/bind", {**body, "identity": "ghost"}).status_code == 404


# ------------------------------------------------------------------ sessions and providers


def test_a_per_task_role_reuses_its_idle_session_across_runs(api_env: ApiEnv) -> None:
    runner = new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER)
    first = start_run(runner, ENGINEER).json()
    assert finish_run(runner, first["run_id"], provider_session_ref="sess-1").status_code == 200

    second = start_run(runner, ENGINEER).json()

    assert second["session_id"] == first["session_id"]
    assert second["session_ref"] == "sess-1"
    sessions = api_env.client.get(f"/v1/sessions?agent={ENGINEER}").json()
    assert len(sessions) == 1 and sessions[0]["run_count"] == 2 and sessions[0]["state"] == "running"


def test_a_fresh_role_gets_a_new_session_every_run(api_env: ApiEnv) -> None:
    runner = new_runner(api_env)
    live = api_env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"]["roles.yaml"])
    data["roles"]["core-engineer"]["session"] = "fresh"
    applied = post(
        api_env.client,
        "/v1/catalog/apply",
        {
            "files": {"roles.yaml": yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "fresh",
        },
    )
    assert applied.status_code == 200, applied.text
    new_agent(api_env, "runner.a", ENGINEER)
    first = start_run(runner, ENGINEER).json()
    finish_run(runner, first["run_id"])

    second = start_run(runner, ENGINEER).json()

    assert second["session_id"] != first["session_id"]


def test_archive_session_is_versioned_and_not_allowed_while_running(api_env: ApiEnv) -> None:
    runner = new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER)
    run = start_run(runner, ENGINEER).json()
    session = api_env.client.get("/v1/sessions").json()[0]

    busy = post(
        api_env.client, f"/v1/sessions/{session['id']}/archive", {"expected_version": session["version"]}
    )
    assert busy.status_code == 409

    finish_run(runner, run["run_id"])
    session = api_env.client.get("/v1/sessions").json()[0]
    stale = post(api_env.client, f"/v1/sessions/{session['id']}/archive", {"expected_version": 99})
    assert stale.status_code == 409 and _error(stale) == "version_conflict"
    done = post(
        api_env.client, f"/v1/sessions/{session['id']}/archive", {"expected_version": session["version"]}
    )
    assert done.status_code == 200 and done.json()["state"] == "archived"


def test_provider_status_lists_every_catalog_provider_and_set_is_versioned(api_env: ApiEnv) -> None:
    listed = api_env.client.get("/v1/providers").json()
    assert {p["provider"] for p in listed} == {"claude", "codex", "antigravity"}
    assert all(p["state"] == "available" for p in listed)

    put = api_env.client.put(
        "/v1/providers/codex",
        json={"state": "paused", "reason": "r", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert put.status_code == 200 and put.json()["state"] == "paused" and put.json()["version"] == 1
    stale = api_env.client.put(
        "/v1/providers/codex",
        json={"state": "available", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert stale.status_code == 409 and _error(stale) == "version_conflict"
    unknown = api_env.client.put(
        "/v1/providers/nobody",
        json={"state": "paused", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert unknown.status_code == 404
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type LIKE 'provider.%'") == 1


# ------------------------------------------------------------------ AV.8 routing


def _ready(env: ApiEnv, tier: str = "tier2", kind: str = "implement") -> dict[str, Any]:
    task = post(
        env.client,
        "/v1/tasks",
        {"kind": kind, "title": "T", "objective": "O", "acceptance": ["a"], "risk_tier": tier},
    ).json()
    res = post(
        env.client, f"/v1/tasks/{task['id']}/transition", {"to": "READY", "expected_version": task["version"]}
    )
    assert res.status_code == 200, res.text
    ready: dict[str, Any] = res.json()
    return ready


def _route(env: ApiEnv, task: dict[str, Any], role: str = "core-engineer", client: Any = None) -> Any:
    return post(
        (client or env.client),
        f"/v1/tasks/{task['id']}/route",
        {"role": role, "expected_version": task["version"]},
    )


def _two_engineers(env: ApiEnv) -> None:
    new_runner(env)
    new_agent(env, "runner.a", "agent.core-engineer.1", profile=CLAUDE_PROFILE)
    new_agent(env, "runner.a", "agent.core-engineer.2", profile=CORE_PROFILE)


def test_av8_route_follows_pool_order_not_identity_order(api_env: ApiEnv) -> None:
    _two_engineers(api_env)  # pool: codex-sol-6.1-high first, claude-sonnet-5.5-high second
    task = _ready(api_env)

    res = _route(api_env, task)

    assert res.status_code == 200, res.text
    body = res.json()
    assert body["agent"] == "agent.core-engineer.2"
    assert body["task"]["status"] == "ASSIGNED" and body["task"]["owner_provider"] == "codex"
    assert [c["agent"] for c in body["candidates"]] == ["agent.core-engineer.1", "agent.core-engineer.2"]
    assert all(c["eligible"] for c in body["candidates"])
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'task.routed'") == 1


def test_av8_route_skips_a_paused_provider(api_env: ApiEnv) -> None:
    _two_engineers(api_env)
    api_env.client.put(
        "/v1/providers/codex",
        json={"state": "paused", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )

    body = _route(api_env, _ready(api_env)).json()

    assert body["agent"] == "agent.core-engineer.1"
    dropped = {c["agent"]: c["dropped"] for c in body["candidates"]}
    assert dropped["agent.core-engineer.2"] == ["provider_unavailable"]


def test_av8_route_skips_a_full_agent_then_reports_no_eligible_agent(api_env: ApiEnv) -> None:
    _two_engineers(api_env)
    first = _route(api_env, _ready(api_env)).json()
    assert first["agent"] == "agent.core-engineer.2"

    second = _route(api_env, _ready(api_env)).json()
    assert second["agent"] == "agent.core-engineer.1"
    assert {c["agent"]: c["dropped"] for c in second["candidates"]}["agent.core-engineer.2"] == [
        "max_open_tasks"
    ]

    third = _route(api_env, _ready(api_env))
    assert third.status_code == 409 and _error(third) == "no_eligible_agent"
    reasons = {c["agent"]: c["dropped"] for c in third.json()["details"]["candidates"]}
    assert reasons == {
        "agent.core-engineer.1": ["max_open_tasks"],
        "agent.core-engineer.2": ["max_open_tasks"],
    }


def test_av8_never_to_drops_a_provider_for_the_tasks_tier(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.executor.1", role="executor", profile="antigravity-flash-3.8-low")
    tier1 = _route(api_env, _ready(api_env, "tier1"), "executor")

    assert tier1.status_code == 409 and _error(tier1) == "no_eligible_agent"
    (candidate,) = tier1.json()["details"]["candidates"]
    assert candidate["dropped"] == ["never_to_tier"] and candidate["eligible"] is False
    assert _route(api_env, _ready(api_env, "tier2"), "executor").status_code == 200


def test_av8_no_candidates_at_all_is_no_eligible_agent_with_an_empty_list(api_env: ApiEnv) -> None:
    res = _route(api_env, _ready(api_env))

    assert res.status_code == 409 and _error(res) == "no_eligible_agent"
    assert res.json()["details"]["candidates"] == []


def test_av8_unknown_kind_and_unknown_role(api_env: ApiEnv) -> None:
    _two_engineers(api_env)

    unknown_kind = _route(api_env, _ready(api_env, kind="mystery"))
    unknown_role = _route(api_env, _ready(api_env), "no-such-role")

    assert unknown_kind.status_code == 422 and _error(unknown_kind) == "unknown_task_kind"
    assert unknown_role.status_code == 422


def test_av8_reroute_of_an_assigned_task_moves_it_and_a_stale_version_conflicts(api_env: ApiEnv) -> None:
    _two_engineers(api_env)
    task = _ready(api_env)
    routed = _route(api_env, task).json()
    assert routed["agent"] == "agent.core-engineer.2"

    stale = _route(api_env, task)
    assert stale.status_code == 409 and _error(stale) == "version_conflict"

    again = _route(api_env, routed["task"])
    assert again.status_code == 200, again.text
    assert again.json()["agent"] == "agent.core-engineer.1"
    assert again.json()["task"]["owner_provider"] == "claude"


def test_av8_route_replay_returns_the_stored_result(api_env: ApiEnv) -> None:
    _two_engineers(api_env)
    task = _ready(api_env)
    key = secrets.token_hex(8)
    body = {"role": "core-engineer", "expected_version": task["version"]}

    first = post(api_env.client, f"/v1/tasks/{task['id']}/route", body, key)
    second = post(api_env.client, f"/v1/tasks/{task['id']}/route", body, key)

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'task.routed'") == 1


def test_av8_orchestrator_routes_only_to_its_own_provider(api_env: ApiEnv) -> None:
    _two_engineers(api_env)
    claude_orchestrator = api_env.add_node(
        "agent.orchestrator.1", kind="orchestrator", provider="claude", role=None
    )
    specialist = api_env.add_node("agent.core-engineer.9")

    # the best agent is on codex, outside this orchestrator's provider
    outside = _route(api_env, _ready(api_env), client=claude_orchestrator.client)
    assert outside.status_code == 403
    assert _route(api_env, _ready(api_env), client=specialist.client).status_code == 403

    api_env.client.put(
        "/v1/providers/codex",
        json={"state": "paused", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    inside = _route(api_env, _ready(api_env), client=claude_orchestrator.client)
    assert inside.status_code == 200 and inside.json()["agent"] == "agent.core-engineer.1"


# ------------------------------------------------------------------ catalog rules for agents (R-P6a-4)


def _apply_edit(env: ApiEnv, name: str, mutate: Any) -> Any:
    live = env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"][name])
    mutate(data)
    return post(
        env.client,
        "/v1/catalog/apply",
        {
            "files": {name: yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "t",
        },
    )


def test_catalog_refuses_removing_a_profile_an_agent_uses(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER, role="performance", profile=CLAUDE_PROFILE)

    res = _apply_edit(api_env, "profiles.yaml", lambda d: d["profiles"].pop(CLAUDE_PROFILE))

    assert res.status_code == 409 and _error(res) == "catalog_in_use"
    assert CLAUDE_PROFILE in res.json()["details"]["reason"]


def test_catalog_refuses_a_pool_change_that_strands_an_agents_profile(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER, profile=CLAUDE_PROFILE)

    res = _apply_edit(api_env, "pools.yaml", lambda d: d["pools"]["core-engineer"].remove(CLAUDE_PROFILE))

    assert res.status_code == 409 and _error(res) == "catalog_in_use"
    allowed = _apply_edit(api_env, "pools.yaml", lambda d: d["pools"]["core-engineer"].remove(CORE_PROFILE))
    assert allowed.status_code == 200, allowed.text


def test_catalog_refuses_removing_a_role_an_agent_holds(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", ENGINEER, role="performance")

    res = _apply_edit(api_env, "roles.yaml", lambda d: d["roles"].pop("performance"))

    assert res.status_code == 409 and _error(res) == "catalog_in_use"
