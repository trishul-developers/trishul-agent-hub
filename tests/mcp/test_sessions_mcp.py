"""M2 over MCP: app credentials join a role as a session, refusals, replace, two chats, waiting."""

import threading
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from tests.agent_helpers import insert_agent, new_runner, scalar
from tests.api.test_messenger_api import _participant
from tests.mcp.conftest import ApiEnv, LiveServer, McpClient, client_for
from trishul_agent_hub.auth.app_credentials import AppCredentialService
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.auth.tokens import TokenService, generate_token, hash_token
from trishul_agent_hub.domain.participants import ParticipantService
from trishul_agent_hub.domain.sessions_join import SessionService
from trishul_agent_hub.domain.tasks import Task, TaskFilter, TaskService
from trishul_agent_hub.errors import SessionEnded, Unauthenticated
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.messages import MessageService
from trishul_agent_hub.store.db import Store


def _issue_app(env: ApiEnv, app: str) -> str:
    token = generate_token()
    AppCredentialService(env.store, env.clock, env.ids).issue(
        env.owner_id, app, "codex", hash_token(token), idempotency_key=uuid4().hex
    )
    return token


def _setup(env: ApiEnv, live: LiveServer, tmp_path: Path) -> McpClient:
    """Register project ``a`` with role ``dev`` and ``other``; return the owner's client."""
    owner = client_for(live, env.owner_token)
    (tmp_path / "a").mkdir()
    owner.ok("project_register", project_dir=str(tmp_path / "a"), name="a", idempotency_key=uuid4().hex)
    for role in ("dev", "other"):
        owner.ok(
            "role_define", project="a", name=role, instructions=f"Be {role}.", idempotency_key=uuid4().hex
        )
    return owner


def _join(app: McpClient, project_dir: Path, role: str = "dev", **extra: object) -> dict:
    return app.ok(
        "session_join",
        role=role,
        project_dir=str(project_dir),
        idempotency_key=uuid4().hex,
        **extra,
    )


def test_join_returns_handle_and_whoami_shows_the_binding(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))

    before = app.ok("whoami")
    assert before["joined"] is False and "how_to_join" in before

    joined = _join(app, tmp_path / "a")
    assert joined["address"] == "a/dev-1"
    assert joined["role"] == "dev" and joined["replaced"] is False
    handle = joined["session"]
    assert handle.count(".") == 1 and len(handle.split(".")[1]) == 32

    me = app.ok("whoami", session=handle)
    assert me["joined"] is True and me["address"] == "a/dev-1" and me["role"] == "dev"


def test_whoami_for_node_token_returns_participant_perspective(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)

    # 1. Owner node token
    owner_view = owner.ok("whoami")
    assert owner_view["joined"] is True
    assert "address" in owner_view
    assert "name" in owner_view
    assert "project" in owner_view
    assert "pending" in owner_view

    # 2. Registered participant node token
    token = generate_token()
    node = NodeService(api_env.store, api_env.clock, api_env.ids, api_env.config).create_participant(
        api_env.owner_id,
        project="a",
        name="worker-1",
        role="dev",
        provider=None,
        idempotency_key=uuid4().hex,
    )
    TokenService(api_env.store, api_env.clock, api_env.ids).issue_token(
        api_env.owner_id, node.id, hash_token(token), uuid4().hex
    )
    worker = client_for(live, token)
    worker_view = worker.ok("whoami")
    assert worker_view["joined"] is True
    assert worker_view["address"] == "a/worker-1"
    assert worker_view["name"] == "worker-1"
    assert worker_view["project"] == "a"
    assert worker_view["role"] == "dev"
    assert worker_view["role_instructions"] == "Be dev."
    assert worker_view["pending"] == 0

    # 3. Message pending count increment
    owner.ok("message_send", to="a/worker-1", body={"text": "hello"}, idempotency_key=uuid4().hex)
    updated_view = worker.ok("whoami")
    assert updated_view["pending"] == 1

    # 4. Unjoined app credential perspective is preserved as joined: False
    app = client_for(live, _issue_app(api_env, "unjoined-app"))
    unjoined_view = app.ok("whoami")
    assert unjoined_view["joined"] is False
    assert "how_to_join" in unjoined_view


def test_refusals_have_their_codes(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]

    not_joined = app.call("inbox_receive", idempotency_key=uuid4().hex)
    assert not_joined.is_error and "not_joined" in not_joined.text

    node = owner.call("whoami", session=handle)
    assert node.is_error and "session_not_applicable" in node.text

    tampered = handle[:-1] + ("0" if handle[-1] != "0" else "1")
    invalid = app.call("inbox_receive", session=tampered, idempotency_key=uuid4().hex)
    assert invalid.is_error and "session_invalid" in invalid.text

    other_app = client_for(live, _issue_app(api_env, "other-app"))
    foreign = other_app.call("inbox_receive", session=handle, idempotency_key=uuid4().hex)
    assert foreign.is_error and "session_invalid" in foreign.text

    unknown_role = app.call(
        "session_join", role="nope", project_dir=str(tmp_path / "a"), idempotency_key=uuid4().hex
    )
    assert unknown_role.is_error and "role_unknown" in unknown_role.text

    (tmp_path / "loose").mkdir()
    unregistered = app.call(
        "session_join", role="dev", project_dir=str(tmp_path / "loose"), idempotency_key=uuid4().hex
    )
    assert unregistered.is_error and "project_not_registered" in unregistered.text

    mismatch = app.call(
        "session_join",
        role="other",
        project_dir=str(tmp_path / "a"),
        name="dev-1",
        idempotency_key=uuid4().hex,
    )
    assert mismatch.is_error and "role_mismatch" in mismatch.text

    in_use = app.call(
        "session_join", role="dev", project_dir=str(tmp_path / "a"), name="dev-1", idempotency_key=uuid4().hex
    )
    assert in_use.is_error and "participant_in_use" in in_use.text

    runner = new_runner(api_env, "runner.hd")
    headless = _participant(api_env, "a", "hd", "dev")
    insert_agent(api_env.store, headless.node_id, runner.node_id)
    headless_join = app.call(
        "session_join", role="dev", project_dir=str(tmp_path / "a"), name="hd", idempotency_key=uuid4().hex
    )
    assert headless_join.is_error and "participant_is_headless" in headless_join.text

    app.ok("session_leave", session=handle, idempotency_key=uuid4().hex)
    ended = app.call("inbox_receive", session=handle, idempotency_key=uuid4().hex)
    assert ended.is_error and "session_ended" in ended.text


def test_replace_takes_over_and_old_handle_ends(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    owner = _setup(api_env, live, tmp_path)
    first = client_for(live, _issue_app(api_env, "my-app"))
    old = _join(first, tmp_path / "a")["session"]

    second = client_for(live, _issue_app(api_env, "other-app"))
    taken = _join(second, tmp_path / "a", name="dev-1", replace=True)
    assert taken["address"] == "a/dev-1" and taken["replaced"] is True
    new = taken["session"]

    dead = first.call("inbox_receive", session=old, idempotency_key=uuid4().hex)
    assert dead.is_error and "session_ended" in dead.text

    owner.ok("message_send", to="a/dev-1", body={"text": "for the new chat"}, idempotency_key=uuid4().hex)
    (delivery,) = second.ok("inbox_receive", session=new, idempotency_key=uuid4().hex)["deliveries"]
    assert delivery["message"]["body"] == {"text": "for the new chat"}


def test_two_chats_under_one_credential_have_separate_inboxes(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    first = _join(app, tmp_path / "a")["session"]
    second_join = _join(app, tmp_path / "a", name="dev-2")
    assert second_join["address"] == "a/dev-2"
    second = second_join["session"]

    owner.ok("message_send", to="a/dev-1", body={"n": 1}, idempotency_key=uuid4().hex)
    owner.ok("message_send", to="a/dev-2", body={"n": 2}, idempotency_key=uuid4().hex)

    (one,) = app.ok("inbox_receive", session=first, idempotency_key=uuid4().hex)["deliveries"]
    (two,) = app.ok("inbox_receive", session=second, idempotency_key=uuid4().hex)["deliveries"]
    assert one["message"]["body"] == {"n": 1}
    assert two["message"]["body"] == {"n": 2}


def test_bindings_survive_a_restart(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    _setup(api_env, live, tmp_path)
    token = _issue_app(api_env, "my-app")
    handle = _join(client_for(live, token), tmp_path / "a")["session"]

    restarted_store = Store(api_env.settings.data_dir / "hub.db")
    try:
        claim_key: bytes = api_env.app.state.claim_key
        actor = TokenService(restarted_store, api_env.clock, api_env.ids).authenticate(token)
        sessions = SessionService(restarted_store, api_env.clock, api_env.ids, claim_key)
        bound = sessions.actor_for_call(actor, handle)
        assert bound.binding_id is not None
        assert sessions.whoami_view(bound)["address"] == "a/dev-1"
    finally:
        restarted_store.close()


def test_inbox_wait_wakes_on_mail_and_lets_a_send_through(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]

    sent: dict[str, float] = {}

    def send_later() -> None:
        time.sleep(0.5)
        started = time.monotonic()
        owner.ok("message_send", to="a/dev-1", body={"text": "wake"}, idempotency_key=uuid4().hex)
        sent["took"] = time.monotonic() - started

    sender = threading.Thread(target=send_later)
    sender.start()
    waited = app.ok("inbox_wait", session=handle, timeout_seconds=20)
    sender.join(timeout=20)

    assert waited["pending"] >= 1
    assert waited["waited_seconds"] < 15
    assert sent["took"] < 5  # the send committed while the wait was open: no write lock is held


def test_inbox_wait_times_out_with_nothing_to_read(api_env: ApiEnv, live: LiveServer, tmp_path: Path) -> None:
    _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]

    waited = app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert waited["pending"] == 0 and waited["waited_seconds"] >= 0.9


def test_inbox_wait_refuses_a_timeout_above_the_cap(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]

    too_long = app.call(
        "inbox_wait", session=handle, timeout_seconds=api_env.settings.inbox_wait_max_seconds + 1
    )
    assert too_long.is_error and "validation_error" in too_long.text


def test_the_safe_wait_of_the_apps_provider_comes_from_the_catalog(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))  # provider "codex": 240 s in the catalog
    joined = _join(app, tmp_path / "a")
    handle = joined["session"]
    assert joined["safe_wait_seconds"] == 240
    assert joined["safe_wait_seconds_by_provider"] == {"claude": 240, "codex": 240}
    seen = app.ok("whoami", session=handle)
    assert seen["safe_wait_seconds"] == 240 and "safe_wait_seconds" in seen["protocol"]
    assert app.ok("whoami")["safe_wait_seconds"] == 240  # not yet joined: the same guidance

    within = app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert within["safe_wait_seconds"] == 240 and "warning" not in within

    # a wait above the safe value is honored up to the hub cap, never truncated, and carries a warning
    owner.ok("message_send", to="a/dev-1", body={"text": "now"}, idempotency_key=uuid4().hex)
    above = app.ok("inbox_wait", session=handle, timeout_seconds=300)
    assert above["pending"] >= 1 and above["safe_wait_seconds"] == 240
    assert "240" in above["warning"] and "300" in above["warning"]


def test_a_provider_without_a_safe_wait_gets_no_hint(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    token = generate_token()
    AppCredentialService(api_env.store, api_env.clock, api_env.ids).issue(
        api_env.owner_id, "other-app", "antigravity", hash_token(token), idempotency_key=uuid4().hex
    )
    app = client_for(live, token)
    handle = _join(app, tmp_path / "a")["session"]
    waited = app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert "safe_wait_seconds" not in waited and "warning" not in waited
    assert app.ok("whoami", session=handle)["safe_wait_seconds"] is None


def test_the_participant_add_tool_takes_provider_model_and_effort(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    new_runner(api_env)
    args = {"project": "a", "name": "viamcp", "role": "dev", "runner": "runner.a", "workdir": "/work/m"}

    added = owner.ok(
        "participant_add",
        **args,
        provider="codex",
        model="luna-6.1",
        effort="medium",
        idempotency_key=uuid4().hex,
    )
    assert (added["provider"], added["model"], added["effort"]) == ("codex", "luna-6.1", "medium")
    both = owner.call(
        "participant_add",
        **{**args, "name": "other", "workdir": "/work/o"},
        profile="codex-sol-6.1-high",
        provider="codex",
        model="luna-6.1",
        effort="medium",
        idempotency_key=uuid4().hex,
    )
    assert both.is_error and "validation_error" in both.text
    bad = owner.call(
        "participant_add",
        **{**args, "name": "third", "workdir": "/work/t"},
        provider="codex",
        model="luna-6.1",
        effort="high",
        idempotency_key=uuid4().hex,
    )
    assert bad.is_error and "validation_error" in bad.text


def test_retiring_a_participant_ends_its_open_session(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]

    owner.ok("participant_remove", address="a/dev-1", idempotency_key=uuid4().hex)

    ended = app.call("inbox_receive", session=handle, idempotency_key=uuid4().hex)
    assert ended.is_error and "session_ended" in ended.text
    waiting = app.call("inbox_wait", session=handle, timeout_seconds=1)
    assert waiting.is_error and "session_ended" in waiting.text
    rejoin = app.call(
        "session_join", role="dev", project_dir=str(tmp_path / "a"), name="dev-1", idempotency_key=uuid4().hex
    )
    assert rejoin.is_error and "guard_failed" in rejoin.text
    binding_id = handle.rpartition(".")[0]
    reason = scalar(api_env, "SELECT end_reason FROM session_bindings WHERE id = ?", (binding_id,))
    assert reason == "participant_retired"


def test_an_actor_resolved_before_its_session_ended_cannot_act(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    _participant(api_env, "a", "hd", "dev")  # a recipient that stays
    token = _issue_app(api_env, "my-app")
    handle = _join(client_for(live, token), tmp_path / "a")["session"]
    claim_key = api_env.app.state.claim_key
    tokens = TokenService(api_env.store, api_env.clock, api_env.ids)
    sessions = SessionService(api_env.store, api_env.clock, api_env.ids, claim_key)
    messages = MessageService(api_env.store, api_env.clock, api_env.ids)
    deliveries = DeliveryService(
        api_env.store, api_env.clock, api_env.ids, max_delivery_attempts=5, claim_key=claim_key
    )
    stale = sessions.actor_for_call(tokens.authenticate(token), handle)

    # a replacing chat ends the first session while the first actor is still in hand
    other_token = _issue_app(api_env, "other-app")
    taken = _join(client_for(live, other_token), tmp_path / "a", name="dev-1", replace=True)
    assert taken["replaced"] is True
    with pytest.raises(SessionEnded):
        messages.send(
            stale.ref,
            "a/hd",
            "message",
            None,
            None,
            None,
            {"text": "late"},
            "answer",
            idempotency_key=uuid4().hex,
        )
    with pytest.raises(SessionEnded):
        deliveries.receive(stale.ref, idempotency_key=uuid4().hex)

    # retiring the participant ends the replacing session the same way
    current = sessions.actor_for_call(tokens.authenticate(other_token), taken["session"])
    ParticipantService(api_env.store, api_env.clock, api_env.ids).remove(
        api_env.owner_id, "a/dev-1", idempotency_key=uuid4().hex
    )
    with pytest.raises(SessionEnded):
        messages.send(
            current.ref,
            "a/hd",
            "message",
            None,
            None,
            None,
            {"text": "late"},
            "answer",
            idempotency_key=uuid4().hex,
        )


def test_reads_write_nothing_and_last_seen_stays_in_memory(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]
    binding_id = handle.rpartition(".")[0]

    def persisted() -> tuple[int, dict[str, object]]:
        """Every event count and every stored column of the binding, last_seen_at included."""
        events = scalar(api_env, "SELECT COUNT(*) FROM events")
        with api_env.store.read() as rx:
            row = rx.fetchone("SELECT * FROM session_bindings WHERE id = ?", (binding_id,))
        assert row is not None
        return events, dict(row)

    def last_seen() -> str | None:
        listed = {p["address"]: p for p in owner.ok("participant_list", project="a")}
        return listed["a/dev-1"]["last_seen_at"]

    app.ok("whoami", session=handle)  # the first call through the session is seen in memory
    before = persisted()
    first_seen = last_seen()
    assert first_seen is not None
    app.ok("inbox_receive", session=handle, idempotency_key=uuid4().hex)
    app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert persisted() == before

    # well past the old one-minute throttle: the in-memory value moves, the stored row does not
    api_env.clock.advance(timedelta(seconds=120))
    app.ok("whoami", session=handle)
    app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert persisted() == before
    seen_later = last_seen()
    assert seen_later is not None and seen_later > first_seen


def test_whoami_refuses_a_session_replaced_between_its_reads(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The race of finding 1: the chat is valid when whoami starts and is replaced while it reads
    its open tasks. The instructions and pending count must not be returned to the ended session.
    """
    _setup(api_env, live, tmp_path)
    token = _issue_app(api_env, "my-app")
    app = client_for(live, token)
    handle = _join(app, tmp_path / "a")["session"]
    assert app.ok("whoami", session=handle)["address"] == "a/dev-1"

    other_token = _issue_app(api_env, "other-app")
    tokens = TokenService(api_env.store, api_env.clock, api_env.ids)
    sessions = SessionService(api_env.store, api_env.clock, api_env.ids, api_env.app.state.claim_key)
    original = TaskService.list_tasks_for

    def replaced_after_the_task_read(
        self: TaskService, actor: str, filter: TaskFilter | None = None
    ) -> list[Task]:
        tasks = original(self, actor, filter)
        sessions.join(
            tokens.authenticate(other_token),
            role="dev",
            idempotency_key=uuid4().hex,
            project_dir=str(tmp_path / "a"),
            name="dev-1",
            replace=True,
        )
        return tasks

    monkeypatch.setattr(TaskService, "list_tasks_for", replaced_after_the_task_read)
    reply = app.call("whoami", session=handle)
    assert reply.is_error and "session_ended" in reply.text
    assert "role_instructions" not in reply.text and "pending" not in reply.text


def test_a_stale_actor_gets_no_session_view_after_replacement(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    token = _issue_app(api_env, "my-app")
    handle = _join(client_for(live, token), tmp_path / "a")["session"]
    tokens = TokenService(api_env.store, api_env.clock, api_env.ids)
    sessions = SessionService(api_env.store, api_env.clock, api_env.ids, api_env.app.state.claim_key)
    stale = sessions.actor_for_call(tokens.authenticate(token), handle)
    assert sessions.whoami_view(stale)["address"] == "a/dev-1"

    sessions.join(
        tokens.authenticate(_issue_app(api_env, "other-app")),
        role="dev",
        idempotency_key=uuid4().hex,
        project_dir=str(tmp_path / "a"),
        name="dev-1",
        replace=True,
    )
    with pytest.raises(SessionEnded):
        sessions.whoami_view(stale)


def test_headless_removal_needs_the_expected_version(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    runner = new_runner(api_env, "runner.hd")
    headless = _participant(api_env, "a", "hd", "dev")
    insert_agent(api_env.store, headless.node_id, runner.node_id)
    version = scalar(api_env, "SELECT version FROM agents WHERE node_id = ?", (headless.node_id,))

    missing = owner.call("participant_remove", address="a/hd", idempotency_key=uuid4().hex)
    assert missing.is_error and "validation_error" in missing.text
    stale = owner.call(
        "participant_remove", address="a/hd", idempotency_key=uuid4().hex, expected_version=version + 1
    )
    assert stale.is_error and "version_conflict" in stale.text
    removed = owner.ok(
        "participant_remove", address="a/hd", idempotency_key=uuid4().hex, expected_version=version
    )
    assert removed == {"address": "a/hd", "status": "retired"}


def test_an_app_registers_defines_the_first_role_and_joins(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    app = client_for(live, _issue_app(api_env, "my-app"))
    (tmp_path / "c").mkdir()
    registered = app.ok(
        "project_register", project_dir=str(tmp_path / "c"), name="c", idempotency_key=uuid4().hex
    )
    assert registered["created"] is True
    app.ok("role_define", project="c", name="dev", instructions="Be dev.", idempotency_key=uuid4().hex)

    second_app = client_for(live, _issue_app(api_env, "other-app"))
    refused = second_app.call(
        "role_define", project="c", name="other", instructions="Be other.", idempotency_key=uuid4().hex
    )
    assert refused.is_error

    joined = _join(app, tmp_path / "c")
    assert joined["address"] == "c/dev-1" and joined["role"] == "dev"


def test_join_replay_returns_the_same_handle_and_a_changed_request_conflicts(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    key = uuid4().hex
    first = app.ok("session_join", role="dev", project_dir=str(tmp_path / "a"), idempotency_key=key)
    replay = app.ok("session_join", role="dev", project_dir=str(tmp_path / "a"), idempotency_key=key)
    assert replay["session"] == first["session"] and replay["address"] == "a/dev-1"
    assert scalar(api_env, "SELECT COUNT(*) FROM session_bindings WHERE ended_at IS NULL") == 1

    changed = app.call("session_join", role="other", project_dir=str(tmp_path / "a"), idempotency_key=key)
    assert changed.is_error and "idempotency_conflict" in changed.text


def test_rotating_or_revoking_a_credential_ends_its_open_sessions(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    _setup(api_env, live, tmp_path)
    first_token = _issue_app(api_env, "my-app")
    old = _join(client_for(live, first_token), tmp_path / "a")
    old_binding = old["session"].rpartition(".")[0]

    second_token = _issue_app(api_env, "my-app")  # a rotation
    reason = scalar(api_env, "SELECT end_reason FROM session_bindings WHERE id = ?", (old_binding,))
    assert reason == "credential_rotated"
    rejoined = _join(client_for(live, second_token), tmp_path / "a", name="dev-1")
    assert rejoined["address"] == "a/dev-1"

    AppCredentialService(api_env.store, api_env.clock, api_env.ids).revoke(
        api_env.owner_id, "my-app", idempotency_key=uuid4().hex
    )
    new_binding = rejoined["session"].rpartition(".")[0]
    reason = scalar(api_env, "SELECT end_reason FROM session_bindings WHERE id = ?", (new_binding,))
    assert reason == "credential_revoked"
    with pytest.raises(Unauthenticated):
        TokenService(api_env.store, api_env.clock, api_env.ids).authenticate(second_token)


def test_an_expired_claim_wakes_a_waiting_chat_and_is_redelivered(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    app = client_for(live, _issue_app(api_env, "my-app"))
    handle = _join(app, tmp_path / "a")["session"]
    owner.ok("message_send", to="a/dev-1", body={"text": "claimed"}, idempotency_key=uuid4().hex)
    (claimed,) = app.ok("inbox_receive", session=handle, visibility_seconds=60, idempotency_key=uuid4().hex)[
        "deliveries"
    ]

    quiet = app.ok("inbox_wait", session=handle, timeout_seconds=1)
    assert quiet["pending"] == 0

    def expire_later() -> None:
        time.sleep(0.5)
        api_env.clock.advance(timedelta(seconds=120))

    expirer = threading.Thread(target=expire_later)
    expirer.start()
    waited = app.ok("inbox_wait", session=handle, timeout_seconds=20)
    expirer.join(timeout=20)
    assert waited["pending"] == 1 and waited["waited_seconds"] < 15

    (again,) = app.ok("inbox_receive", session=handle, idempotency_key=uuid4().hex)["deliveries"]
    assert again["delivery_id"] == claimed["delivery_id"]
    assert again["claim_token"] != claimed["claim_token"]


def test_an_interrupted_claim_is_recovered_by_a_replacing_chat(
    api_env: ApiEnv, live: LiveServer, tmp_path: Path
) -> None:
    owner = _setup(api_env, live, tmp_path)
    first = client_for(live, _issue_app(api_env, "my-app"))
    old = _join(first, tmp_path / "a")["session"]
    sent = owner.ok("message_send", to="a/dev-1", body={"text": "interrupted"}, idempotency_key=uuid4().hex)
    (claimed,) = first.ok("inbox_receive", session=old, idempotency_key=uuid4().hex)["deliveries"]

    # the first chat dies without acknowledging; a new chat takes the participant over
    second = client_for(live, _issue_app(api_env, "other-app"))
    taken = _join(second, tmp_path / "a", name="dev-1", replace=True)
    api_env.clock.advance(timedelta(seconds=1000))
    (again,) = second.ok("inbox_receive", session=taken["session"], idempotency_key=uuid4().hex)["deliveries"]
    assert again["delivery_id"] == claimed["delivery_id"]
    assert again["claim_token"] != claimed["claim_token"]
    assert owner.ok("message_status", message_id=sent["message_id"])["attempts"] == 2

    stale = second.call(
        "message_ack",
        delivery_id=again["delivery_id"],
        claim_token=claimed["claim_token"],
        expected_version=again["version"],
        idempotency_key=uuid4().hex,
        session=taken["session"],
    )
    assert stale.is_error and "stale_claim" in stale.text
    second.ok(
        "message_ack",
        delivery_id=again["delivery_id"],
        claim_token=again["claim_token"],
        expected_version=again["version"],
        idempotency_key=uuid4().hex,
        session=taken["session"],
    )
