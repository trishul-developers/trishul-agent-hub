"""Runner REST acceptance: AV.9 (start, refusals), AV.10 (token replay), AV.11 (limits), AV.12 (caps)."""

import json
import secrets
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import yaml

from tests.agent_helpers import finish_run, new_agent, new_runner, post, scalar, start_run
from tests.api.conftest import ApiEnv, Who
from tests.delivery_helpers import receive_http
from trishul_agent_hub.clock import format_ts


def _setup(env: ApiEnv, agents: int = 1) -> tuple[Who, list[str]]:
    runner = new_runner(env)
    names = [f"agent.core-engineer.{n}" for n in range(1, agents + 1)]
    for name in names:
        new_agent(env, "runner.a", name)
    return runner, names


def _provider_limits(env: ApiEnv, **limits: int) -> None:
    """Replace the codex provider's caps through the owner's catalog apply."""
    live = env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"]["providers.yaml"])
    data["providers"]["codex"].update(limits)
    res = post(
        env.client,
        "/v1/catalog/apply",
        {
            "files": {"providers.yaml": yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "caps",
        },
    )
    assert res.status_code == 200, res.text


def _assigned_message(env: ApiEnv, agent: str) -> str:
    """A task owned by ``agent`` with one pending clarification message for it; returns the task id."""
    task = post(
        env.client,
        "/v1/tasks",
        {"kind": "implement", "title": "T", "objective": "O", "acceptance": ["a"], "risk_tier": "tier2"},
    ).json()
    agent_node = env.client.get(f"/v1/agents/{agent}").json()["node_id"]
    for url, body in (
        (f"/v1/tasks/{task['id']}/transition", {"to": "READY"}),
        (f"/v1/tasks/{task['id']}/assign", {"owner_node": agent_node, "owner_provider": "codex"}),
    ):
        res = post(env.client, url, {**body, "expected_version": task["version"]})
        assert res.status_code == 200, res.text
        task = res.json()
    sent = post(
        env.client,
        "/v1/messages",
        {
            "recipient_identity": agent,
            "type": "clarification_request",
            "task_id": task["id"],
            "correlation_id": secrets.token_hex(4),
            "body": {"question": "q"},
            "expected_response": "answer",
        },
    )
    assert sent.status_code == 201, sent.text
    return str(task["id"])


def _error(res: Any) -> str:
    return str(res.json()["error"])


# ------------------------------------------------------------------ AV.9 refusals


def test_av9_start_creates_a_starting_run_with_a_token_and_activation(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)

    res = start_run(runner, agent)

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["state"] == "starting" and body["agent"] == agent
    assert body["token"].startswith("hubrun_")
    assert body["provider"] == "codex" and body["profile"] == "codex-sol-6.1-high"
    assert body["approval"] and body["activation"] and body["expires_at"] > format_ts(api_env.clock.now())
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 1


def test_av9_agent_inactive_when_paused(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    version = api_env.client.get(f"/v1/agents/{agent}").json()["version"]
    assert post(api_env.client, f"/v1/agents/{agent}/pause", {"expected_version": version}).status_code == 200

    res = start_run(runner, agent)

    assert res.status_code == 409 and _error(res) == "agent_inactive"
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 0


def test_av9_agent_busy_when_a_run_is_in_progress(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    assert start_run(runner, agent).status_code == 201

    res = start_run(runner, agent)

    assert res.status_code == 409 and _error(res) == "agent_busy"
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 1


def test_av9_provider_paused_blocks_new_runs(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    paused = api_env.client.put(
        "/v1/providers/codex",
        json={"state": "paused", "reason": "maintenance", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert paused.status_code == 200, paused.text

    res = start_run(runner, agent)

    assert res.status_code == 409 and _error(res) == "provider_paused"
    assert res.json()["details"]["provider"] == "codex"
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 0


def test_av9_concurrency_full_when_another_agent_of_the_provider_runs(api_env: ApiEnv) -> None:
    runner, (first, second) = _setup(api_env, 2)
    assert start_run(runner, first).status_code == 201

    res = start_run(runner, second)

    assert res.status_code == 409 and _error(res) == "concurrency_full"
    assert res.json()["details"] == {"provider": "codex", "concurrency": 1}


def test_av9_daily_cap_counts_the_providers_runs_for_the_utc_day(api_env: ApiEnv) -> None:
    runner, (first, second) = _setup(api_env, 2)
    _provider_limits(api_env, daily_runs=1)
    run = start_run(runner, first).json()
    assert finish_run(runner, run["run_id"]).status_code == 200

    res = start_run(runner, second)

    assert res.status_code == 409 and _error(res) == "daily_cap"


def test_av9_agent_rate_counts_the_agents_runs_for_the_utc_hour(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _provider_limits(api_env, max_runs_per_agent_hour=1)
    run = start_run(runner, agent).json()
    assert finish_run(runner, run["run_id"]).status_code == 200

    res = start_run(runner, agent)

    assert res.status_code == 409 and _error(res) == "agent_rate"


def test_av9_spawn_failed_runs_do_not_count_toward_the_caps(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _provider_limits(api_env, max_runs_per_agent_hour=1, daily_runs=1)
    run = start_run(runner, agent).json()
    assert finish_run(runner, run["run_id"], "spawn_failed").status_code == 200

    assert start_run(runner, agent).status_code == 201


def test_av9_a_runner_cannot_start_another_runners_agent(api_env: ApiEnv) -> None:
    _, (agent,) = _setup(api_env)
    other = new_runner(api_env, "runner.b")

    res = start_run(other, agent)

    assert res.status_code == 403
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 0


def test_av9_bad_seed_is_a_validation_error(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)

    res = post(runner.client, "/v1/runs", {"agent": agent, "token_seed": "short"})

    assert res.status_code == 422


def test_av9_two_concurrent_starts_for_one_agent_give_exactly_one_run(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    barrier = threading.Barrier(2)
    codes: list[tuple[int, str]] = []

    def go() -> None:
        client = api_env.client_with(runner.token)
        barrier.wait()
        res = client.post(
            "/v1/runs",
            json={"agent": agent, "token_seed": secrets.token_hex(32)},
            headers={"Idempotency-Key": secrets.token_hex(8)},
        )
        codes.append((res.status_code, "" if res.status_code == 201 else res.json()["error"]))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(codes) == [(201, ""), (409, "agent_busy")]
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 1


# ------------------------------------------------------------------ AV.10 token and replay


def test_av10_replay_with_same_key_and_seed_returns_same_run_and_a_working_token(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    seed, key = secrets.token_hex(32), secrets.token_hex(8)
    first = start_run(runner, agent, seed, key)
    again = start_run(runner, agent, seed, key)

    assert first.status_code == again.status_code == 201
    assert first.json() == again.json()
    assert scalar(api_env, "SELECT COUNT(*) FROM runs") == 1
    token = again.json()["token"]
    assert api_env.client_with(token).get("/v1/escalations").status_code in (200, 403)
    received = receive_http(api_env.client_with(token), max=1)
    assert received.status_code == 200, received.text


def test_av10_same_key_with_another_seed_is_an_idempotency_conflict(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    key = secrets.token_hex(8)
    assert start_run(runner, agent, secrets.token_hex(32), key).status_code == 201

    res = start_run(runner, agent, secrets.token_hex(32), key)

    assert res.status_code == 409 and _error(res) == "idempotency_conflict"


def test_av10_the_token_stops_working_after_finish(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    client = api_env.client_with(run["token"])
    assert receive_http(client, max=1).status_code == 200

    assert finish_run(runner, run["run_id"]).status_code == 200

    assert receive_http(client, max=1).status_code == 401


def test_av10_neither_seed_nor_token_is_stored(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    seed = secrets.token_hex(32)
    run = start_run(runner, agent, seed).json()
    with api_env.store.read() as rx:
        dump = json.dumps(
            [
                [tuple(row) for row in rx.fetchall(f"SELECT * FROM {table}")]
                for table in ("events", "idempotency_records", "runs", "sessions")
            ],
            default=str,
        )

    assert seed not in dump
    assert run["token"] not in dump
    assert run["token"].removeprefix("hubrun_") not in dump


def test_av10_a_retired_agents_token_stops_working(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    version = api_env.client.get(f"/v1/agents/{agent}").json()["version"]

    retired = post(api_env.client, f"/v1/agents/{agent}/retire", {"expected_version": version})

    assert retired.status_code == 200, retired.text
    assert receive_http(api_env.client_with(run["token"]), max=1).status_code == 401


def test_av10_started_marks_the_run_running_and_only_its_runner_may_report(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    other = new_runner(api_env, "runner.b")
    run = start_run(runner, agent).json()

    assert post(other.client, f"/v1/runs/{run['run_id']}/started", {"pid": 7}).status_code == 403
    assert post(other.client, f"/v1/runs/{run['run_id']}/finish", {"state": "succeeded"}).status_code == 403
    started = post(runner.client, f"/v1/runs/{run['run_id']}/started", {"pid": 4242})

    assert started.status_code == 200, started.text
    assert started.json()["state"] == "running"
    assert api_env.client_with(run["token"]).get("/v1/escalations").status_code != 401


def test_av10_finishing_twice_is_refused_and_listing_shows_the_run(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    assert finish_run(runner, run["run_id"], "failed", exit_code=2).status_code == 200

    again = finish_run(runner, run["run_id"])

    assert again.status_code == 409
    listed = runner.client.get("/v1/runs?state=failed").json()
    assert [r["id"] for r in listed] == [run["run_id"]]
    assert listed[0]["exit_code"] == 2
    assert runner.client.get("/v1/runs?state=running").json() == []
    assert runner.client.get("/v1/runs?state=nonsense").status_code == 422


def test_av10_events_carry_the_run_id_and_finish_counts_hub_mutations(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _assigned_message(api_env, agent)
    run = start_run(runner, agent).json()
    claimed = receive_http(api_env.client_with(run["token"]), max=1)
    assert claimed.status_code == 200 and len(claimed.json()["deliveries"]) == 1
    during = scalar(api_env, "SELECT COUNT(*) FROM events WHERE run_id = ?", (run["run_id"],))
    assert during >= 1

    assert finish_run(runner, run["run_id"]).status_code == 200

    stored = scalar(api_env, "SELECT hub_mutations FROM runs WHERE id = ?", (run["run_id"],))
    assert stored == during
    assert scalar(api_env, "SELECT claimed_by_run FROM deliveries LIMIT 1") == run["run_id"]


# ------------------------------------------------------------------ AV.11 limited finish


def _delivery(env: ApiEnv) -> Any:
    with env.store.read() as rx:
        return rx.fetchone(
            "SELECT d.* FROM deliveries d JOIN nodes n ON n.id = d.recipient_node "
            "WHERE n.identity LIKE 'agent.%'"
        )


def test_av11_limited_finish_releases_claims_without_spending_attempts(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _assigned_message(api_env, agent)
    run = start_run(runner, agent).json()
    assert len(receive_http(api_env.client_with(run["token"]), max=1).json()["deliveries"]) == 1
    claimed = _delivery(api_env)
    assert claimed["state"] == "CLAIMED" and claimed["attempts"] == 1
    reset = format_ts(api_env.clock.now() + timedelta(hours=3))

    res = finish_run(runner, run["run_id"], "limited", limit={"excerpt": "usage limit", "reset_at": reset})

    assert res.status_code == 200, res.text
    assert res.json()["state"] == "limited"
    released = _delivery(api_env)
    assert released["state"] == "PENDING" and released["attempts"] == 0
    assert released["claimed_by_run"] is None and released["visible_after"] == reset
    assert scalar(api_env, "SELECT COUNT(*) FROM escalations WHERE cause = 'dead_letter'") == 0
    status = {p["provider"]: p for p in api_env.client.get("/v1/providers").json()}["codex"]
    assert status["state"] == "exhausted" and status["until"] == reset and status["source"] == "runner"
    assert scalar(api_env, "SELECT COUNT(*) FROM escalations WHERE cause = 'provider_limit'") == 1
    assert scalar(api_env, "SELECT audience FROM escalations WHERE cause = 'provider_limit'") == "owner"
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'delivery.released'") == 1
    assert start_run(runner, agent).json()["error"] == "provider_paused"


def test_av11_limited_without_a_reset_time_pauses_for_the_configured_minutes(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    before = api_env.clock.now()

    assert finish_run(runner, run["run_id"], "limited").status_code == 200

    status = {p["provider"]: p for p in api_env.client.get("/v1/providers").json()}["codex"]
    assert status["state"] == "paused"
    assert status["until"] > format_ts(before + timedelta(minutes=59))
    assert scalar(api_env, "SELECT COUNT(*) FROM escalations WHERE cause = 'provider_limit'") == 1


def test_av11_a_limit_on_an_already_blocked_provider_raises_no_second_escalation(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    paused = api_env.client.put(
        "/v1/providers/codex",
        json={"state": "paused", "reason": "owner", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert paused.status_code == 200

    assert finish_run(runner, run["run_id"], "limited", limit={"excerpt": "x"}).status_code == 200

    assert scalar(api_env, "SELECT COUNT(*) FROM escalations WHERE cause = 'provider_limit'") == 0
    status = {p["provider"]: p for p in api_env.client.get("/v1/providers").json()}["codex"]
    assert status["source"] == "owner"


def test_av11_a_limit_is_only_valid_on_a_limited_finish(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()

    res = finish_run(runner, run["run_id"], "succeeded", limit={"excerpt": "x"})

    assert res.status_code == 422


def test_av11_the_provider_resumes_after_its_reset_time(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    run = start_run(runner, agent).json()
    reset = format_ts(api_env.clock.now() + timedelta(hours=1))
    assert finish_run(runner, run["run_id"], "limited", limit={"reset_at": reset}).status_code == 200

    api_env.clock.advance(timedelta(hours=2))

    assert start_run(runner, agent).status_code == 201


def test_timed_out_finish_releases_claims_but_succeeded_leaves_them(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _assigned_message(api_env, agent)
    run = start_run(runner, agent).json()
    receive_http(api_env.client_with(run["token"]), max=1)

    assert finish_run(runner, run["run_id"], "timed_out").status_code == 200

    assert _delivery(api_env)["state"] == "PENDING"
    second = start_run(runner, agent).json()
    receive_http(api_env.client_with(second["token"]), max=1)
    assert finish_run(runner, second["run_id"], "succeeded").status_code == 200
    assert _delivery(api_env)["state"] == "CLAIMED"


# ------------------------------------------------------------------ AV.12 caps reset


def _at(env: ApiEnv, *args: int) -> None:
    env.clock.set(datetime(*args, tzinfo=UTC))


def test_av12_daily_cap_resets_at_utc_midnight(api_env: ApiEnv) -> None:
    runner, (first, second) = _setup(api_env, 2)
    _provider_limits(api_env, daily_runs=1)
    _at(api_env, 2026, 10, 26, 23, 59, 0)
    run = start_run(runner, first).json()
    assert finish_run(runner, run["run_id"]).status_code == 200
    assert _error(start_run(runner, second)) == "daily_cap"

    _at(api_env, 2026, 10, 27, 0, 0, 1)

    assert start_run(runner, second).status_code == 201


def test_av12_agent_rate_resets_on_the_hour(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _provider_limits(api_env, max_runs_per_agent_hour=1)
    _at(api_env, 2026, 10, 26, 10, 59, 0)
    run = start_run(runner, agent).json()
    assert finish_run(runner, run["run_id"]).status_code == 200
    assert _error(start_run(runner, agent)) == "agent_rate"

    _at(api_env, 2026, 10, 26, 11, 0, 1)

    assert start_run(runner, agent).status_code == 201


# ------------------------------------------------------------------ lazy expiry and work


def test_an_overdue_run_is_lost_by_the_next_work_poll_and_its_claims_released(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    _assigned_message(api_env, agent)
    run = start_run(runner, agent).json()
    receive_http(api_env.client_with(run["token"]), max=1)
    api_env.clock.advance(timedelta(hours=6))
    assert receive_http(api_env.client_with(run["token"]), max=1).status_code == 401

    work = runner.client.get("/v1/runner/work")

    assert work.status_code == 200, work.text
    listed = runner.client.get("/v1/runs?state=lost").json()
    assert [r["id"] for r in listed] == [run["run_id"]]
    assert _delivery(api_env)["state"] == "PENDING"
    assert [a["agent"] for a in work.json()["agents"]] == [agent]


def test_start_expires_the_agents_overdue_run_first(api_env: ApiEnv) -> None:
    runner, (agent,) = _setup(api_env)
    assert start_run(runner, agent).status_code == 201
    api_env.clock.advance(timedelta(hours=6))

    again = start_run(runner, agent)

    assert again.status_code == 201, again.text
    assert scalar(api_env, "SELECT COUNT(*) FROM runs WHERE state = 'lost'") == 1


def test_work_lists_only_agents_with_mail_and_the_provider_status(api_env: ApiEnv) -> None:
    runner, (busy, idle) = _setup(api_env, 2)
    _assigned_message(api_env, busy)

    work = runner.client.get("/v1/runner/work").json()

    assert [a["agent"] for a in work["agents"]] == [busy]
    assert work["agents"][0]["pending_deliveries"] >= 1
    assert idle not in [a["agent"] for a in work["agents"]]
    assert {p["provider"] for p in work["providers"]} >= {"codex"}


def test_hello_is_a_natural_upsert_that_normalises_roots(api_env: ApiEnv) -> None:
    runner = new_runner(api_env, "runner.w", "windows", ["E:\\Work\\Roots"])

    again = runner.client.post(
        "/v1/runner/hello", json={"path_flavor": "windows", "workdir_roots": ["e:/work/roots"]}
    )

    assert again.status_code == 200
    assert again.json()["workdir_roots"] == ["e:\\work\\roots"]
    assert again.json()["version"] == 2
