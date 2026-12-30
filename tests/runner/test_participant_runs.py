"""M3: headless messenger participants (PLAN v5 D27, messenger.md section 9).

``participant_add`` with the architect ruling on ``AGENT_BIND``, eligibility of task-free mail, run start
from the agent row's settings, ``session_policy`` and an end-to-end run with a fake adapter (S2, headless
half; S15 is the unchanged rest of the runner suite).
"""

import json
import os
import secrets
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.agent_helpers import CORE_PROFILE, finish_run, new_agent, new_runner, post, scalar, start_run
from tests.api.conftest import ApiEnv, Who
from tests.mcp.conftest import LiveServer
from trishul_agent_hub.auth.tokens import generate_token, hash_token
from trishul_agent_hub.cli import hubctl_main
from trishul_agent_hub.clock import format_ts
from trishul_agent_hub.domain.catalog import _agent_problems, _AgentUse
from trishul_agent_hub.runner.service import Runner

PROJECT = "demo"


def _key() -> dict[str, str]:
    return {"Idempotency-Key": secrets.token_hex(16)}


def _interactive(env: ApiEnv, name: str, role: str) -> Who:
    res = env.client.post(
        "/v1/participants", json={"project": PROJECT, "name": name, "role": role}, headers=_key()
    )
    assert res.status_code == 201, res.text
    token = generate_token()
    env.tokens.issue_token(env.owner_id, res.json()["id"], hash_token(token), secrets.token_hex(8))
    return Who(env.client_with(token), res.json()["id"], token)


def _world(env: ApiEnv, tmp_path: Path) -> dict[str, Who]:
    """Project ``demo`` with a plain role ``dev`` and a ``manage`` role ``lead``, and a runner."""
    directory = tmp_path / PROJECT
    directory.mkdir()
    res = env.client.post(
        "/v1/projects", json={"project_dir": str(directory), "name": PROJECT}, headers=_key()
    )
    assert res.status_code == 201, res.text
    for role, manage, text in (("dev", False, "Implement what you are asked."), ("lead", True, "Lead.")):
        res = env.client.put(
            f"/v1/projects/{PROJECT}/roles/{role}",
            json={"instructions": text, "manage": manage},
            headers=_key(),
        )
        assert res.status_code == 200, res.text
    return {
        "lead": _interactive(env, "lead", "lead"),
        "peer": _interactive(env, "peer", "dev"),
        "runner": new_runner(env),
    }


def _add(who: Who | ApiEnv, name: str = "worker", **extra: Any) -> Any:
    client = who.client
    body: dict[str, Any] = {
        "project": PROJECT,
        "name": name,
        "role": "dev",
        "profile": CORE_PROFILE,
        "runner": "runner.a",
        "workdir": f"/work/{name}",
        **extra,
    }
    return client.post("/v1/participants/headless", json=body, headers=_key())


def _send(sender: Who, to: str, text: str = "please review") -> dict[str, Any]:
    res = sender.client.post("/v1/messages", json={"to": to, "body": {"text": text}}, headers=_key())
    assert res.status_code == 201, res.text
    out: dict[str, Any] = res.json()
    return out


# ------------------------------------------------------------------ participant_add and the ruling


def test_a_manage_participant_adds_a_headless_participant_with_its_settings(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)

    res = _add(world["lead"], max_turn_minutes=12, session_policy="resume", approval="read_only")

    assert res.status_code == 201, res.text
    view = res.json()
    assert view["identity"] == f"{PROJECT}/worker" and view["mode"] == "headless"
    assert (view["approval"], view["max_turn_minutes"], view["session_policy"]) == ("read_only", 12, "resume")
    assert view["role"] == "dev" and view["provider"] == "codex" and view["runner"] == "runner.a"
    listed = api_env.client.get("/v1/participants", params={"project": PROJECT}).json()
    assert {(p["address"], p["mode"]) for p in listed} >= {(f"{PROJECT}/worker", "headless")}
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'participant.added'") == 1
    assert scalar(api_env, "SELECT COUNT(*) FROM nodes WHERE identity = ?", (f"{PROJECT}/worker",)) == 1


def test_defaults_are_workspace_thirty_minutes_and_fresh(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)

    view = _add(world["lead"]).json()

    assert (view["approval"], view["max_turn_minutes"], view["session_policy"]) == ("workspace", 30, "fresh")


def test_a_manage_participant_may_not_add_with_full_but_the_owner_may(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)

    refused = _add(world["lead"], approval="full")

    assert refused.status_code == 403, refused.text
    assert scalar(api_env, "SELECT COUNT(*) FROM nodes WHERE identity = ?", (f"{PROJECT}/worker",)) == 0
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'participant.added'") == 0
    owner = _add(api_env, approval="full")  # type: ignore[arg-type]
    assert owner.status_code == 201 and owner.json()["approval"] == "full"


def test_a_participant_without_manage_and_a_manage_participant_of_another_project_are_refused(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    assert (
        api_env.client.post(
            "/v1/projects", json={"project_dir": str(other), "name": "other"}, headers=_key()
        ).status_code
        == 201
    )
    assert (
        api_env.client.put(
            "/v1/projects/other/roles/boss", json={"instructions": "x", "manage": True}, headers=_key()
        ).status_code
        == 200
    )
    boss = api_env.client.post(
        "/v1/participants", json={"project": "other", "name": "boss", "role": "boss"}, headers=_key()
    ).json()
    token = generate_token()
    api_env.tokens.issue_token(api_env.owner_id, boss["id"], hash_token(token), secrets.token_hex(8))
    foreign = Who(api_env.client_with(token), boss["id"], token)

    assert _add(world["peer"]).status_code == 403
    assert _add(foreign).status_code == 403
    assert scalar(api_env, "SELECT COUNT(*) FROM agents WHERE approval IS NOT NULL") == 0


def test_participant_add_validates_role_profile_approval_runner_and_workdir(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    lead = world["lead"]

    assert _add(lead, role="ghost").json()["error"] == "role_unknown"
    assert _add(lead, profile="no-such-profile").status_code == 422
    assert _add(lead, approval="root").status_code == 422
    assert _add(lead, session_policy="forever").status_code == 422
    assert _add(lead, max_turn_minutes=0).status_code == 422
    assert _add(lead, name="Bad Name").status_code == 422
    assert _add(lead, runner="runner.nope").status_code == 404
    assert _add(lead, workdir="/elsewhere/x").json()["error"] == "workdir_invalid"
    assert scalar(api_env, "SELECT COUNT(*) FROM agents") == 0


def test_participant_add_refuses_a_taken_name_and_a_taken_workdir(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)
    lead = world["lead"]
    assert _add(lead, name="worker").status_code == 201

    again = _add(lead, name="worker", workdir="/work/other")
    clash = _add(lead, name="second", workdir="/work/worker")

    assert again.status_code == 409 and again.json()["details"]["guard"] == "identity_exists"
    assert clash.status_code == 409 and clash.json()["error"] == "workdir_in_use"


def test_participant_add_is_idempotent_and_a_changed_request_conflicts(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    lead = _world(api_env, tmp_path)["lead"]
    key = {"Idempotency-Key": "add-1"}
    body: dict[str, Any] = {
        "project": PROJECT,
        "name": "worker",
        "role": "dev",
        "profile": CORE_PROFILE,
        "runner": "runner.a",
        "workdir": "/work/worker",
    }

    first = lead.client.post("/v1/participants/headless", json=body, headers=key)
    replay = lead.client.post("/v1/participants/headless", json=body, headers=key)
    changed = lead.client.post(
        "/v1/participants/headless", json={**body, "approval": "read_only"}, headers=key
    )

    assert first.status_code == replay.status_code == 201 and first.json() == replay.json()
    assert changed.status_code == 409 and changed.json()["error"] == "idempotency_conflict"
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'participant.added'") == 1


def test_agent_bind_stays_owner_only_for_a_manage_participant(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)

    res = post(
        world["lead"].client,
        "/v1/agents/bind",
        {"identity": f"{PROJECT}/peer", "profile": CORE_PROFILE, "mode": "manual"},
    )

    assert res.status_code == 403


# ------------------------------------------------------------------ eligibility


def test_a_task_free_message_makes_a_headless_participant_eligible(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)
    runner = world["runner"]
    _add(world["lead"], name="worker")
    _add(world["lead"], name="idle")
    assert runner.client.get("/v1/runner/work").json()["agents"] == []

    sent = _send(world["peer"], f"{PROJECT}/worker")

    work = runner.client.get("/v1/runner/work").json()
    assert [(a["agent"], a["pending_deliveries"]) for a in work["agents"]] == [(f"{PROJECT}/worker", 1)]
    assert sent["state"] == "PENDING"


# ------------------------------------------------------------------ run start from the agent row


def test_a_participant_without_a_catalog_role_starts_with_the_agent_rows_settings(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    _add(world["lead"], approval="read_only", max_turn_minutes=7)
    _send(world["peer"], f"{PROJECT}/worker")

    res = start_run(world["runner"], f"{PROJECT}/worker")

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["approval"] == "read_only"
    expected = format_ts(api_env.clock.now() - timedelta(seconds=10))  # the start is a few ticks ago
    assert body["expires_at"] > expected
    started = datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00")) - timedelta(minutes=12)
    assert abs((api_env.clock.now() - started).total_seconds()) < 60
    activation = body["activation"]
    assert f"{PROJECT}/worker" in activation and "`dev`" in activation and f"`{PROJECT}`" in activation
    assert "Implement what you are asked." in activation  # the role's instructions
    assert body["provider"] == "codex" and body["model_id"] and body["session_ref"] is None


def test_a_catalog_role_agent_keeps_the_role_settings_and_a_null_row(api_env: ApiEnv) -> None:
    runner = new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    role = api_env.config.roles.roles["core-engineer"]

    res = start_run(runner, "agent.core-engineer.1")

    assert res.status_code == 201, res.text
    assert res.json()["approval"] == role.approval
    row = scalar(api_env, "SELECT COUNT(*) FROM agents WHERE approval IS NULL AND session_policy IS NULL")
    assert row == 1


def test_a_participant_with_partial_settings_and_no_catalog_role_is_refused(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    _add(world["lead"])
    with api_env.store.write() as tx:
        tx.execute("UPDATE agents SET max_turn_minutes = NULL WHERE approval IS NOT NULL")

    res = start_run(world["runner"], f"{PROJECT}/worker")

    assert res.status_code == 409 and res.json()["error"] == "agent_inactive"


def test_fresh_creates_a_session_per_run_and_resume_reuses_the_latest_task_free_one(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    runner = world["runner"]
    _add(world["lead"], name="fresh-one", session_policy="fresh")
    _add(world["lead"], name="resume-one", session_policy="resume")
    api_env.clock.advance(timedelta(hours=1))  # keep the caps of the one provider out of the way

    def two_runs(name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        first_res = start_run(runner, f"{PROJECT}/{name}")
        assert first_res.status_code == 201, first_res.text
        first = first_res.json()
        assert finish_run(runner, first["run_id"], provider_session_ref=f"ref-{name}").status_code == 200
        api_env.clock.advance(timedelta(minutes=1))
        second = start_run(runner, f"{PROJECT}/{name}")
        assert second.status_code == 201, second.text
        assert finish_run(runner, second.json()["run_id"]).status_code == 200
        api_env.clock.advance(timedelta(minutes=1))
        return first, second.json()

    f1, f2 = two_runs("fresh-one")
    r1, r2 = two_runs("resume-one")

    assert f1["session_id"] != f2["session_id"] and f2["session_ref"] is None
    assert r1["session_id"] == r2["session_id"] and r2["session_ref"] == "ref-resume-one"
    assert r1["session_ref"] is None
    assert (
        scalar(
            api_env,
            "SELECT COUNT(*) FROM sessions WHERE agent_node = (SELECT id FROM nodes WHERE identity = ?)",
            (f"{PROJECT}/resume-one",),
        )
        == 1
    )


# ------------------------------------------------------------------ the whole path with a fake adapter

_FAKE_AGENT = """\
import json, os, secrets, sys
import httpx

base = sys.argv[1]
auth = {'Authorization': 'Bearer ' + os.environ['AGENT_HUB_TOKEN']}
client = httpx.Client(base_url=base, headers=auth)


def key():
    return {'Idempotency-Key': secrets.token_hex(16)}


body = {'visibility_seconds': 120, 'claim_seed': secrets.token_hex(32)}
got = client.post('/v1/inbox/receive', json=body, headers=key())
got.raise_for_status()
for d in got.json()['deliveries']:
    reply = client.post(
        '/v1/messages',
        json={'reply_to': d['message']['id'], 'body': {'text': 'reviewed: ' + d['message']['body']['text']}},
        headers=key(),
    )
    reply.raise_for_status()
    ack = client.post(
        '/v1/deliveries/' + d['delivery_id'] + '/ack',
        json={'claim_token': d['claim_token'], 'expected_version': d['version']},
        headers=key(),
    )
    ack.raise_for_status()
"""


def test_a_task_free_message_starts_a_run_that_replies_and_acks(api_env: ApiEnv, tmp_path: Path) -> None:
    """S2, headless half: message -> eligibility -> run -> receive -> reply on the thread -> ack."""
    api_env.clock.set(datetime.now(UTC))
    flavor = "windows" if os.name == "nt" else "posix"
    runtime = new_runner(api_env, flavor=flavor, roots=[str(tmp_path)])
    directory = tmp_path / "demo-project"
    directory.mkdir()
    api_env.client.post("/v1/projects", json={"project_dir": str(directory), "name": PROJECT}, headers=_key())
    api_env.client.put(
        f"/v1/projects/{PROJECT}/roles/dev", json={"instructions": "Work.", "manage": False}, headers=_key()
    )
    api_env.client.put(
        f"/v1/projects/{PROJECT}/roles/lead", json={"instructions": "Lead.", "manage": True}, headers=_key()
    )
    sender = _interactive(api_env, "sender", "lead")
    workdir = tmp_path / "work"
    workdir.mkdir()
    added = sender.client.post(
        "/v1/participants/headless",
        json={
            "project": PROJECT,
            "name": "worker",
            "role": "dev",
            "profile": CORE_PROFILE,
            "runner": "runner.a",
            "workdir": str(workdir),
        },
        headers=_key(),
    )
    assert added.status_code == 201, added.text
    sent = _send(sender, f"{PROJECT}/worker", "the diff")
    server = LiveServer(api_env.app).start()
    runner = None
    try:
        token_file = tmp_path / "runtime-token"
        token_file.write_text(runtime.token)
        script = tmp_path / "fake_agent.py"
        script.write_text(_FAKE_AGENT)
        runner = Runner(
            {
                "hub_url": server.url,
                "token_file": str(token_file),
                "data_dir": str(tmp_path / "runner"),
                "workdir_roots": [str(tmp_path)],
                "adapters": {
                    "codex_cli": {
                        "command": sys.executable,
                        "run": [str(script), "{hub_url}"],
                        "activation": "stdin",
                        "approval_args": {"workspace": []},
                        "verified": True,
                    }
                },
            }
        )
        runner.reconcile()
        runner.poll()
        for thread in runner.threads:
            thread.join(timeout=30)
            assert not thread.is_alive()
        runs = runner.request("GET", "runs")
        assert len(runs) == 1 and runs[0]["state"] == "succeeded" and runs[0]["hub_mutations"] > 0
        assert runner.request("GET", "runner/work")["agents"] == []
    finally:
        if runner:
            runner.shutdown()
        server.stop()

    status = sender.client.get(f"/v1/messages/{sent['message_id']}/status").json()
    assert status["state"] == "ACKNOWLEDGED"
    got = sender.client.post("/v1/inbox/receive", json={}, headers=_key()).json()["deliveries"]
    assert len(got) == 1
    assert got[0]["message"]["body"] == {"text": "reviewed: the diff"}
    assert got[0]["message"]["correlation_id"] == sent["correlation_id"]
    assert got[0]["message"]["sender_identity"] == f"{PROJECT}/worker"


# ------------------------------------------------------------------ direct provider, model and effort (P10)


def _direct(who: Who | ApiEnv, name: str = "direct", **extra: Any) -> Any:
    fields: dict[str, Any] = {"provider": "codex", "model": "luna-6.1", "effort": "medium", **extra}
    return _add(who, name, profile=None, **fields)


def test_a_participant_is_added_with_provider_model_and_effort_and_no_profile_entry(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)

    res = _direct(world["lead"])

    assert res.status_code == 201, res.text
    view = res.json()
    assert (view["provider"], view["model"], view["effort"]) == ("codex", "luna-6.1", "medium")
    assert view["profile"] == "direct:codex/luna-6.1/medium"
    details = scalar(
        api_env, "SELECT details FROM events WHERE type = 'participant.added' ORDER BY seq DESC LIMIT 1"
    )
    assert json.loads(details)["model"] == "luna-6.1" and json.loads(details)["effort"] == "medium"
    # a profile participant keeps both columns empty
    plain = _add(world["lead"], "plain").json()
    assert plain["model"] is None and plain["effort"] is None and plain["profile"] == CORE_PROFILE


def test_the_model_may_be_named_by_its_catalog_id(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)

    view = _direct(world["lead"], model="gpt-6-luna").json()

    assert view["model"] == "luna-6.1"  # stored as the catalog key


def test_direct_participant_validation_names_what_is_allowed(api_env: ApiEnv, tmp_path: Path) -> None:
    world = _world(api_env, tmp_path)
    lead = world["lead"]

    bad_provider = _direct(lead, provider="nope")
    assert bad_provider.status_code == 422 and "known: " in bad_provider.text
    bad_model = _direct(lead, model="gpt-9")
    assert bad_model.status_code == 422 and "luna-6.1" in bad_model.text
    bad_effort = _direct(lead, effort="high")  # luna-6.1 allows only medium
    assert bad_effort.status_code == 422 and "allowed: medium" in bad_effort.text
    assert _direct(lead, effort="max").status_code == 422
    # a profile and the direct form together, or a partial direct form, or neither: refused
    assert _add(lead, provider="codex", model="luna-6.1", effort="medium").status_code == 422
    assert _add(lead, profile=None, provider="codex", model="luna-6.1").status_code == 422
    assert _add(lead, profile=None).status_code == 422
    # an unknown field is refused, not ignored
    assert _direct(lead, flags="--yolo").status_code == 422
    assert scalar(api_env, "SELECT COUNT(*) FROM agents") == 0


def test_direct_participant_keeps_the_permission_rules_and_idempotency(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)

    assert _direct(world["lead"], approval="full").status_code == 403
    assert _direct(world["peer"]).status_code == 403  # no manage
    key = {"Idempotency-Key": "direct-1"}
    body: dict[str, Any] = {
        "project": PROJECT,
        "name": "direct",
        "role": "dev",
        "provider": "codex",
        "model": "luna-6.1",
        "effort": "medium",
        "runner": "runner.a",
        "workdir": "/work/direct",
    }
    lead = world["lead"].client
    first = lead.post("/v1/participants/headless", json=body, headers=key)
    replay = lead.post("/v1/participants/headless", json=body, headers=key)
    changed = lead.post("/v1/participants/headless", json={**body, "model": "sol-6.1"}, headers=key)
    assert first.status_code == replay.status_code == 201 and first.json() == replay.json()
    assert changed.status_code == 409 and changed.json()["error"] == "idempotency_conflict"
    assert scalar(api_env, "SELECT COUNT(*) FROM events WHERE type = 'participant.added'") == 1


def test_a_direct_participant_starts_runs_with_its_own_model_and_effort(
    api_env: ApiEnv, tmp_path: Path
) -> None:
    world = _world(api_env, tmp_path)
    _direct(world["lead"], model="luna-6.1", effort="medium")
    _send(world["peer"], f"{PROJECT}/direct")

    work = world["runner"].client.get("/v1/runner/work").json()
    assert [a["profile"] for a in work["agents"]] == ["direct:codex/luna-6.1/medium"]
    res = start_run(world["runner"], f"{PROJECT}/direct")

    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["provider"], body["model_id"], body["effort"]) == ("codex", "gpt-6-luna", "medium")


def test_a_catalog_replacement_may_not_remove_the_model_of_a_direct_participant() -> None:
    use = _AgentUse("demo/direct", "dev", "direct:codex/luna-6.1/medium", "codex", "luna-6.1", "medium")
    kept = {"codex": {"models": {"luna-6.1": {"efforts": ["medium", "high"]}}}}
    assert _agent_problems([use], {}, {}, {}, kept) == []
    for gone in (
        {"codex": {"models": {}}},
        {"codex": {"models": {"luna-6.1": {"efforts": ["high"]}}}},
        {},
    ):
        (problem,) = _agent_problems([use], {}, {}, {}, gone)
        assert "luna-6.1" in problem[0] and problem[1] == ["agent demo/direct"]


def test_thub_participant_add_sends_only_the_flags_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[dict[str, Any]] = []

    def fake_request(port: int, token: str, method: str, path: str, body: Any = None, key: Any = None) -> Any:
        sent.append(body)
        return {
            "identity": "demo/w",
            "role": "dev",
            "provider": body.get("provider", "codex"),
            "model": body.get("model"),
            "effort": body.get("effort"),
            "profile": body.get("profile") or "direct:codex/luna-6.1/medium",
            "approval": "workspace",
            "session_policy": "fresh",
        }

    monkeypatch.setattr("trishul_agent_hub.cli._request", fake_request)
    monkeypatch.setenv("HUB_TOKEN", secrets.token_hex(8))
    base = ["participant", "add", "--project", "demo", "--name", "w", "--role", "dev", "--runner", "runner.a"]
    base += ["--workdir", "/work/w", "--data-dir", str(tmp_path / "data")]

    assert hubctl_main([*base, "--provider", "codex", "--model", "luna-6.1", "--effort", "medium"]) == 0
    assert "codex luna-6.1 medium" in capsys.readouterr().out
    assert {k: v for k, v in sent[-1].items() if k in ("profile", "provider", "model", "effort")} == {
        "provider": "codex",
        "model": "luna-6.1",
        "effort": "medium",
    }
    assert hubctl_main([*base, "--profile", "p1"]) == 0
    assert "profile p1" in capsys.readouterr().out
    assert "provider" not in sent[-1] and sent[-1]["profile"] == "p1"
    assert hubctl_main([*base, "--model-flags", "x"]) == 2  # an unknown flag is refused by the parser
