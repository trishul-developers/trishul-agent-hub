"""AV.6: the scoped cases of the agent, session, route and run rules (PLAN_V2 sections 5.2 and 5.3).

The unscoped matrix rows live in ``test_permission_matrix``; here are the cases that depend on the
caller's own provider, the role's ``orchestrator_may_manage`` flag, the approval ceiling and the runner.
"""

import secrets
from collections.abc import Callable
from typing import Any

import pytest
import yaml

from tests.agent_helpers import new_agent, new_runner, post
from tests.api.conftest import ApiEnv, api_env
from trishul_agent_hub.auth.permissions import Actor, Context, Operation, authorize
from trishul_agent_hub.errors import Forbidden

__all__ = ["api_env"]

ME = "node-me"
OTHER = "node-other"


def _actor(kind: str, provider: str | None = "claude") -> Actor:
    return Actor(node_id=ME, identity=f"id.{kind}", kind=kind, provider=provider, role=None)


def _allowed(actor: Actor, op: Operation, ctx: Context) -> bool:
    try:
        authorize(actor, op, ctx)
    except Forbidden:
        return False
    return True


MANAGE = [Operation.AGENT_CREATE, Operation.AGENT_UPDATE, Operation.AGENT_RESUME, Operation.AGENT_RETIRE]


@pytest.mark.parametrize("op", [*MANAGE, Operation.AGENT_PAUSE])
def test_orchestrator_manages_only_its_own_provider_on_manageable_roles_within_its_ceiling(
    op: Operation,
) -> None:
    orchestrator = _actor("orchestrator", "claude")
    good = Context(target_provider="claude", role_manageable=True, approval_within_ceiling=True)

    assert _allowed(orchestrator, op, good)
    assert not _allowed(
        orchestrator, op, Context(target_provider="codex", role_manageable=True, approval_within_ceiling=True)
    )
    assert not _allowed(
        orchestrator,
        op,
        Context(target_provider="claude", role_manageable=False, approval_within_ceiling=True),
    )
    assert not _allowed(
        orchestrator,
        op,
        Context(target_provider="claude", role_manageable=True, approval_within_ceiling=False),
    )
    assert not _allowed(orchestrator, op, Context(role_manageable=True, approval_within_ceiling=True))
    assert not _allowed(_actor("orchestrator", None), op, good)


@pytest.mark.parametrize("kind", ["specialist", "policy", "gateway", "runtime"])
def test_other_kinds_never_manage_agents_even_in_a_good_context(kind: str) -> None:
    good = Context(target_provider="claude", role_manageable=True, approval_within_ceiling=True)

    for op in MANAGE:
        assert not _allowed(_actor(kind), op, good)


def test_orchestrator_never_binds_or_sets_providers_and_only_reads_sessions_of_its_provider() -> None:
    orchestrator = _actor("orchestrator", "claude")
    good = Context(target_provider="claude", role_manageable=True, approval_within_ceiling=True)

    assert not _allowed(orchestrator, Operation.AGENT_BIND, good)
    assert not _allowed(orchestrator, Operation.PROVIDER_SET, Context(requested_state="paused"))
    mine = Context(target_node=OTHER, target_provider="claude")
    theirs = Context(target_node=OTHER, target_provider="codex")
    for op in (Operation.SESSION_READ, Operation.SESSION_ARCHIVE, Operation.TASK_ROUTE):
        assert _allowed(orchestrator, op, mine)
        assert not _allowed(orchestrator, op, theirs)


def test_a_specialist_reads_only_its_own_sessions() -> None:
    specialist = _actor("specialist", "claude")

    assert _allowed(specialist, Operation.SESSION_READ, Context(target_node=ME, target_provider="claude"))
    assert not _allowed(
        specialist, Operation.SESSION_READ, Context(target_node=OTHER, target_provider="claude")
    )
    assert not _allowed(
        specialist, Operation.SESSION_ARCHIVE, Context(target_node=ME, target_provider="claude")
    )


def test_controller_sets_only_paused_or_available() -> None:
    controller = _actor("controller")

    assert _allowed(controller, Operation.PROVIDER_SET, Context(requested_state="paused"))
    assert _allowed(controller, Operation.PROVIDER_SET, Context(requested_state="available"))
    assert not _allowed(controller, Operation.PROVIDER_SET, Context(requested_state="exhausted"))
    assert not _allowed(controller, Operation.PROVIDER_SET, Context(requested_state="unknown"))


@pytest.mark.parametrize("op", [Operation.RUN_START, Operation.RUN_FINISH, Operation.AGENT_PAUSE])
def test_a_runtime_acts_only_on_agents_placed_on_itself(op: Operation) -> None:
    runtime = _actor("runtime", None)

    assert _allowed(runtime, op, Context(target_runner_node=ME))
    assert not _allowed(runtime, op, Context(target_runner_node=OTHER))
    assert not _allowed(runtime, op, Context(target_runner_node=None))
    assert not _allowed(_actor("specialist"), op, Context(target_runner_node=ME))


def test_a_runtime_may_pause_but_not_resume_or_retire_its_own_agents() -> None:
    runtime = _actor("runtime", None)
    own = Context(
        target_runner_node=ME, target_provider="claude", role_manageable=True, approval_within_ceiling=True
    )

    assert _allowed(runtime, Operation.AGENT_PAUSE, own)
    for op in (
        Operation.AGENT_RESUME,
        Operation.AGENT_RETIRE,
        Operation.AGENT_UPDATE,
        Operation.AGENT_CREATE,
    ):
        assert not _allowed(runtime, op, own)


def test_attempt_rights_follow_the_runner_of_the_task_owners_agent() -> None:
    runtime = _actor("runtime", None)
    owned = Context(has_task=True, task_owner_node=OTHER, owner_runner_node=ME)
    elsewhere = Context(has_task=True, task_owner_node=OTHER, owner_runner_node=OTHER)
    no_agent = Context(has_task=True, task_owner_node=OTHER, owner_runner_node=None)

    for op in (Operation.ATTEMPT_START, Operation.ATTEMPT_FAIL):
        assert _allowed(runtime, op, owned)
        assert not _allowed(runtime, op, elsewhere)
        assert not _allowed(runtime, op, no_agent)
    assert not _allowed(runtime, Operation.ATTEMPT_SUBMIT_CANDIDATE, owned)


# ------------------------------------------------------------------ service level (REST)


def _catalog_edit(env: ApiEnv, name: str, mutate: Callable[[Any], None]) -> None:
    live = env.client.get("/v1/catalog").json()
    data = yaml.safe_load(live["files"][name])
    mutate(data)
    res = post(
        env.client,
        "/v1/catalog/apply",
        {
            "files": {name: yaml.safe_dump(data, sort_keys=True)},
            "expected_sha256": live["sha256"],
            "note": "t",
        },
    )
    assert res.status_code == 200, res.text


def _manageable(env: ApiEnv, *roles: str, approval: str | None = None) -> None:
    def mutate(data: dict[str, dict[str, dict[str, object]]]) -> None:
        for role in roles:
            data["roles"][role]["orchestrator_may_manage"] = True
            if approval is not None:
                data["roles"][role]["approval"] = approval

    _catalog_edit(env, "roles.yaml", mutate)


def test_controller_cannot_widen_agent_approval_without_the_owner(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    _catalog_edit(api_env, "roles.yaml", lambda d: d["roles"]["performance"].__setitem__("approval", "full"))
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    version = api_env.client.get("/v1/agents/agent.core-engineer.1").json()["version"]

    denied = controller.client.patch(
        "/v1/agents/agent.core-engineer.1",
        json={"expected_version": version, "role": "performance"},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )

    assert denied.status_code == 403
    assert denied.json()["error"] == "owner_approval_required"
    assert denied.json()["details"]["fields"] == ["role.approval"]
    assert denied.json()["details"]["escalation_id"] is None
    assert api_env.client.get("/v1/agents/agent.core-engineer.1").json()["role"] == "core-engineer"
    owner = api_env.client.patch(
        "/v1/agents/agent.core-engineer.1",
        json={"expected_version": version, "role": "performance"},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    assert owner.status_code == 200 and owner.json()["role"] == "performance"


def test_controller_may_move_an_agent_to_a_role_that_does_not_widen_approval(api_env: ApiEnv) -> None:
    new_runner(api_env)
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    version = api_env.client.get("/v1/agents/agent.core-engineer.1").json()["version"]

    res = controller.client.patch(
        "/v1/agents/agent.core-engineer.1",
        json={"expected_version": version, "role": "performance"},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )

    assert res.status_code == 200, res.text


def test_controller_can_neither_bind_nor_set_a_provider_exhausted(api_env: ApiEnv) -> None:
    controller = api_env.add_node("agent.controller.1", kind="controller", provider="claude", role=None)
    api_env.add_node("agent.controller.2", kind="controller", provider="claude", role=None)

    bound = post(
        controller.client,
        "/v1/agents/bind",
        {"identity": "agent.controller.2", "profile": "claude-sonnet-5.5-medium", "mode": "interactive"},
    )
    exhausted = controller.client.put(
        "/v1/providers/claude",
        json={"state": "exhausted", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )
    paused = controller.client.put(
        "/v1/providers/claude",
        json={"state": "paused", "expected_version": 0},
        headers={"Idempotency-Key": secrets.token_hex(8)},
    )

    assert bound.status_code == 403
    assert exhausted.status_code == 403
    assert paused.status_code == 200


def test_orchestrator_scope_over_rest(api_env: ApiEnv) -> None:
    _manageable(api_env, "core-engineer", approval="read_only")
    _manageable(api_env, "presentation-engineer")
    new_runner(api_env)
    orchestrator = api_env.add_node("agent.orchestrator.1", kind="orchestrator", provider="codex", role=None)
    claude_orchestrator = api_env.add_node(
        "agent.orchestrator.2", kind="orchestrator", provider="claude", role=None
    )
    body = {
        "identity": "agent.core-engineer.1",
        "role": "core-engineer",
        "profile": "codex-sol-6.1-high",
        "mode": "headless",
        "runner": "runner.a",
        "workdir": "/work/one",
    }

    own = post(orchestrator.client, "/v1/agents", body)
    other_provider = post(
        claude_orchestrator.client,
        "/v1/agents",
        {**body, "identity": "agent.core-engineer.2", "workdir": "/work/two"},
    )
    wider = post(
        orchestrator.client,
        "/v1/agents",
        {
            **body,
            "identity": "agent.presentation-engineer.1",
            "role": "presentation-engineer",
            "workdir": "/work/three",
        },
    )
    unmanageable = post(
        orchestrator.client,
        "/v1/agents",
        {**body, "identity": "agent.performance.1", "role": "performance", "workdir": "/work/four"},
    )

    assert own.status_code == 201, own.text
    assert other_provider.status_code == 403
    assert wider.status_code == 403
    assert unmanageable.status_code == 403
    listed = api_env.client.get("/v1/agents").json()
    assert [a["identity"] for a in listed] == ["agent.core-engineer.1"]


def test_a_runtime_can_pause_only_its_own_agents_over_rest(api_env: ApiEnv) -> None:
    mine = new_runner(api_env, "runner.a")
    theirs = new_runner(api_env, "runner.b")
    new_agent(api_env, "runner.a", "agent.core-engineer.1")
    version = api_env.client.get("/v1/agents/agent.core-engineer.1").json()["version"]

    assert (
        post(
            theirs.client, "/v1/agents/agent.core-engineer.1/pause", {"expected_version": version}
        ).status_code
        == 403
    )
    assert (
        post(mine.client, "/v1/agents/agent.core-engineer.1/pause", {"expected_version": version}).status_code
        == 200
    )
    assert (
        post(
            mine.client, "/v1/agents/agent.core-engineer.1/resume", {"expected_version": version + 1}
        ).status_code
        == 403
    )
