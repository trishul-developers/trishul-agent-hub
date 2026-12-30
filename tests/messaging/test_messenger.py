"""The messenger core (M1): addresses, roles, participants, task-free messages, dead-letter notices.

Each test is tagged with the scenario number (S#) of PLAN section 4 that it proves.
"""

import shutil
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.delivery_helpers import ack, receive
from trishul_agent_hub.auth.nodes import NodeService
from trishul_agent_hub.clock import FakeClock
from trishul_agent_hub.config.loader import load_project
from trishul_agent_hub.domain.artifacts import ArtifactService
from trishul_agent_hub.domain.events import read_events, read_events_for
from trishul_agent_hub.domain.participants import ParticipantService
from trishul_agent_hub.domain.projects import ProjectService
from trishul_agent_hub.domain.reviews import ReviewService
from trishul_agent_hub.domain.roles import RoleService
from trishul_agent_hub.domain.tasks import TaskFields, TaskService
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    GuardFailed,
    IdempotencyConflict,
    NotFound,
    NotSender,
    ProjectInUse,
    ProjectNameTaken,
    ProjectNotRegistered,
    ProjectRootTaken,
    RecipientNotAddressable,
    ReplyToNotYours,
    RoleUnknown,
    StaleClaim,
    VersionConflict,
)
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.deliveries import DeliveryService
from trishul_agent_hub.messaging.messages import MessageService, SendResult
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
CLAIM_KEY = bytes(range(32))
TRISHUL_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "trishul"


def _key() -> str:
    return uuid4().hex


@dataclass
class World:
    """Two registered projects ``a`` and ``b`` with participants, on one store."""

    store: Store
    clock: FakeClock
    ids: IdFactory
    nodes: NodeService
    tasks: TaskService
    projects: ProjectService
    roles: RoleService
    participants: ParticipantService
    messages: MessageService
    deliveries: DeliveryService
    owner: str
    policy: str
    controller: str | None
    a_dir: Path
    b_dir: Path
    ids_by_address: dict[str, str]

    def node(self, address: str) -> str:
        return self.ids_by_address[address]

    def add(self, project: str, name: str, role: str) -> str:
        created = self.nodes.create_participant(self.owner, project, name, role, None, _key())
        self.ids_by_address[created.identity] = created.id
        return created.id

    def send(
        self,
        actor: str,
        to: str | None,
        body: dict[str, Any] | None = None,
        *,
        key: str | None = None,
        correlation_id: str | None = None,
        reply_to: str | None = None,
        task_id: str | None = None,
        type: str = "message",
    ) -> SendResult:
        return self.messages.send(
            actor,
            to,
            type,
            task_id,
            correlation_id,
            None,
            body if body is not None else {"text": "hello"},
            "answer",
            reply_to=reply_to,
            idempotency_key=key if key is not None else _key(),
        )

    def receive(self, actor: str, **kw: Any) -> list[Any]:
        return receive(self.deliveries, actor, **kw)  # type: ignore[no-untyped-call, no-any-return]

    def row(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        with self.store.read() as rx:
            return rx.fetchone(sql, params)

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self.store.read() as rx:
            return rx.fetchall(sql, params)

    def events(self, prefix: str) -> list[Any]:
        with self.store.read() as rx:
            page = read_events(rx, 0, limit=100_000)
        return [e for e in page.events if e.type.startswith(prefix)]


def _build(tmp_path: Path, *, controller: bool) -> Iterator[World]:
    clock = FakeClock(START, timedelta(milliseconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    migrate(store, ids, clock)
    config = load_project(TRISHUL_DIR)
    with store.read() as rx:
        owner = rx.fetchone("SELECT id FROM nodes WHERE identity = 'owner'")
        policy = rx.fetchone("SELECT id FROM nodes WHERE identity = 'policy'")
    assert owner is not None and policy is not None
    nodes = NodeService(store, clock, ids, config)
    projects = ProjectService(store, clock, ids)
    roles = RoleService(store, clock, ids)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    controller_id: str | None = None
    if controller:
        controller_id = nodes.create_node(
            owner["id"], "controller", "controller", "claude", "controller", _key()
        ).id
    world = World(
        store=store,
        clock=clock,
        ids=ids,
        nodes=nodes,
        tasks=TaskService(store, clock, ids),
        projects=projects,
        roles=roles,
        participants=ParticipantService(store, clock, ids),
        messages=MessageService(store, clock, ids),
        deliveries=DeliveryService(store, clock, ids, max_delivery_attempts=5, claim_key=CLAIM_KEY),
        owner=owner["id"],
        policy=policy["id"],
        controller=controller_id,
        a_dir=tmp_path / "a",
        b_dir=tmp_path / "b",
        ids_by_address={},
    )
    for name, directory in (("a", world.a_dir), ("b", world.b_dir)):
        projects.register(world.owner, directory, name, idempotency_key=_key())
        roles.define(world.owner, name, "lead", "Lead the project.", True, idempotency_key=_key())
        roles.define(world.owner, name, "dev", "Do the work.", False, idempotency_key=_key())
    world.add("a", "x", "dev")
    world.add("a", "lead", "lead")
    world.add("b", "y", "dev")
    yield world
    store.close()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    yield from _build(tmp_path, controller=True)


@pytest.fixture
def bare_world(tmp_path: Path) -> Iterator[World]:
    """The same, with no controller node at all."""
    yield from _build(tmp_path, controller=False)


# ---------------------------------------------------------------- S4 S5 S7 S8


def test_s4_messages_to_specialist_manager_and_controller_are_delivered_and_read(world: World) -> None:
    sender = world.node("b/y")
    targets = {"a/x": world.node("a/x"), "a/lead": world.node("a/lead"), "controller": world.controller}
    for address, node in targets.items():
        assert node is not None
        sent = world.send(sender, address, {"text": f"to {address}"})
        assert sent.state == "PENDING" and sent.recipient == address
        (got,) = world.receive(node)
        assert got.message["body"] == {"text": f"to {address}"}
        assert got.message["type"] == "message" and got.message["task_id"] is None
        ack(world.deliveries, node, got.delivery_id, got.claim_token)
        status = world.messages.message_status(sender, sent.message_id)
        assert status["state"] == "ACKNOWLEDGED" and status["recipient"] == address


def test_s5_two_participants_with_one_role_get_separate_deliveries(world: World) -> None:
    second = world.add("a", "x2", "dev")
    first = world.node("a/x")
    sender = world.node("b/y")
    world.send(sender, "a/x", {"for": "x"})
    world.send(sender, "a/x2", {"for": "x2"})
    (got_first,) = world.receive(first)
    (got_second,) = world.receive(second)
    assert got_first.message["body"] == {"for": "x"}
    assert got_second.message["body"] == {"for": "x2"}
    assert got_first.delivery_id != got_second.delivery_id
    assert world.receive(first) == [] and world.receive(second) == []


def test_s7_s8_two_projects_message_reply_and_no_bare_name_across_projects(world: World) -> None:
    x, y = world.node("a/x"), world.node("b/y")
    sent = world.send(x, "b/y", {"q": "ready?"})
    assert sent.correlation_id == sent.message_id
    (request,) = world.receive(y)
    assert request.message["sender_identity"] == "a/x"
    # a bare name resolves only in the sender's own project
    with pytest.raises(RecipientNotAddressable):
        world.send(x, "y")
    # the reply needs no recipient and keeps the thread
    reply = world.send(y, None, {"a": "yes"}, reply_to=sent.message_id)
    assert reply.recipient == "a/x" and reply.correlation_id == sent.correlation_id
    (answer,) = world.receive(x)
    assert answer.message["body"] == {"a": "yes"} and answer.message["sender_identity"] == "b/y"
    stored = world.row("SELECT reply_to FROM messages WHERE id = ?", (reply.message_id,))
    assert stored["reply_to"] == sent.message_id
    # a bare name inside the project does resolve
    world.send(x, "lead")
    assert len(world.receive(world.node("a/lead"))) == 1


def test_a_reply_to_a_message_that_was_not_delivered_to_the_caller_is_refused(world: World) -> None:
    sent = world.send(world.node("a/x"), "b/y")
    with pytest.raises(ReplyToNotYours):
        world.send(world.node("a/lead"), None, reply_to=sent.message_id)
    with pytest.raises(ReplyToNotYours):
        world.send(world.node("a/x"), "b/y", reply_to=sent.message_id)  # the sender was not a recipient
    with pytest.raises(ReplyToNotYours):
        world.send(world.node("b/y"), "a/x", reply_to="no-such-message")


def test_unaddressable_recipients_are_refused(world: World) -> None:
    x = world.node("a/x")
    for address in ("a/nobody", "nobody/x", "policy", "runtime", "a/"):
        with pytest.raises(RecipientNotAddressable):
            world.send(x, address)
    world.participants.remove(world.owner, "b/y", idempotency_key=_key())
    with pytest.raises(RecipientNotAddressable):
        world.send(x, "b/y")
    with pytest.raises(DomainValidationError):
        world.send(x, None)


# -------------------------------------------------------------- S9 isolation


def test_s9_a_message_from_another_project_grants_no_access_to_its_records(
    world: World, tmp_path: Path
) -> None:
    controller = world.controller
    assert controller is not None
    project_a = world.row("SELECT id FROM projects WHERE name = 'a'")["id"]
    task = world.tasks.create_task(
        controller,
        project_a,
        TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=_key(),
    )
    artifacts = ArtifactService(world.store, tmp_path / "data", world.clock, world.ids)
    artifact = artifacts.put(controller, b"secret", "note", task_id=task.id, idempotency_key=_key())
    reviews = ReviewService(world.store, world.clock, world.ids, world.tasks, ())
    x, y = world.node("a/x"), world.node("b/y")
    world.send(
        x,
        "b/y",
        {"task": task.id, "artifact": artifact.id, "events": "task"},
    )
    (delivered,) = world.receive(y)
    assert delivered.message["body"]["task"] == task.id  # the message itself reads fine

    def events_read() -> object:
        with world.store.read() as rx:
            page = read_events_for(rx, y, 0, "task", task.id)
        return page

    refused: dict[str, Callable[[], object]] = {
        "task_get": lambda: world.tasks.get_task_for(y, task.id),
        "review_list": lambda: reviews.list_reviews(y, task.id),
        "artifact_get": lambda: artifacts.get_for(y, artifact.id),
        "events_read": events_read,
    }
    for name, call in refused.items():
        with pytest.raises(Forbidden):
            call()
        assert name  # table test: the name shows in the failure report
    # role_list shows the roles of a but never their instructions to a participant of b
    foreign = world.roles.list_roles(y, "a")
    assert {r["name"] for r in foreign} == {"dev", "lead"}
    assert all("instructions" not in r for r in foreign)
    # the controller still reads all of them, and a participant of project a reads its own roles
    assert world.tasks.get_task_for(controller, task.id).id == task.id
    own = world.roles.list_roles(x, "a")
    assert {r["name"] for r in own} == {"dev", "lead"} and all("instructions" in r for r in own)


# ----------------------------------------------- S10 S11 S12 S13 delivery state


def test_s10_a_message_to_a_participant_that_never_receives_stays_pending(world: World) -> None:
    sent = world.send(world.node("a/x"), "b/y")
    for _ in range(3):
        world.clock.advance(timedelta(days=1))
        status = world.messages.message_status(world.node("a/x"), sent.message_id)
        assert status["state"] == "PENDING" and status["attempts"] == 0
        assert status["claimed_at"] is None and status["dead_lettered_at"] is None
    listed = {p["address"]: p for p in world.participants.list_participants(world.owner, "b")}
    assert listed["b/y"]["pending"] == 1 and listed["b/y"]["waiting"] is False


def test_s11_a_restart_keeps_a_pending_message(world: World, tmp_path: Path) -> None:
    sent = world.send(world.node("a/x"), "b/y", {"keep": "me"})
    world.store.close()
    reopened = Store(tmp_path / "hub.db")
    try:
        messages = MessageService(reopened, world.clock, world.ids)
        deliveries = DeliveryService(
            reopened, world.clock, world.ids, max_delivery_attempts=5, claim_key=CLAIM_KEY
        )
        status = messages.message_status(world.node("a/x"), sent.message_id)
        assert status["state"] == "PENDING"
        (got,) = receive(deliveries, world.node("b/y"))  # type: ignore[no-untyped-call]
        assert got.message["body"] == {"keep": "me"}
    finally:
        reopened.close()


def test_s12_same_key_same_send_returns_the_stored_result_and_a_changed_body_conflicts(
    world: World,
) -> None:
    x = world.node("a/x")
    first = world.send(x, "b/y", {"n": 1}, key="k-1")
    again = world.send(x, "b/y", {"n": 1}, key="k-1")
    assert again == first
    assert len(world.rows("SELECT id FROM messages WHERE sender_node = ?", (x,))) == 1
    with pytest.raises(IdempotencyConflict):
        world.send(x, "b/y", {"n": 2}, key="k-1")
    assert len(world.events("message.sent")) == 1


def test_a_replayed_send_is_refused_once_the_recipient_is_gone(world: World) -> None:
    x = world.node("a/x")
    world.send(x, "b/y", key="k-2")
    world.participants.remove(world.owner, "b/y", idempotency_key=_key())
    with pytest.raises(RecipientNotAddressable):
        world.send(x, "b/y", key="k-2")


def test_s13_an_expired_claim_is_reclaimed_with_a_new_token_and_the_old_one_is_stale(
    world: World,
) -> None:
    y = world.node("b/y")
    sent = world.send(world.node("a/x"), "b/y")
    (first,) = world.receive(y, visibility_seconds=60)
    assert world.receive(y) == []
    world.clock.advance(timedelta(seconds=61))
    (second,) = world.receive(y, visibility_seconds=60)
    assert second.delivery_id == first.delivery_id == sent.delivery_id
    assert second.claim_token != first.claim_token and second.attempts == 2
    with pytest.raises(StaleClaim):
        ack(world.deliveries, y, first.delivery_id, first.claim_token)  # type: ignore[no-untyped-call]
    ack(world.deliveries, y, second.delivery_id, second.claim_token)  # type: ignore[no-untyped-call]
    assert world.messages.message_status(world.node("a/x"), sent.message_id)["attempts"] == 2


# ----------------------------------------------------------------------- S14


def _exhaust(world: World, recipient: str) -> None:
    for _ in range(5):
        assert len(world.receive(recipient, visibility_seconds=30)) == 1
        world.clock.advance(timedelta(seconds=31))
    assert world.receive(recipient) == []  # the sixth receive dead-letters the delivery


def test_s14_dead_letter_notifies_the_sender_and_works_with_no_controller(bare_world: World) -> None:
    world = bare_world
    assert world.controller is None
    x, y = world.node("a/x"), world.node("b/y")
    sent = world.send(x, "b/y", {"n": 1}, correlation_id="thread-9")
    _exhaust(world, y)
    status = world.messages.message_status(x, sent.message_id)
    assert status["state"] == "DEAD_LETTER" and status["attempts"] == 6 and status["dead_lettered_at"]
    assert len(world.events("delivery.dead_lettered")) == 1
    assert world.rows("SELECT id FROM escalations") == []  # task-free: no escalation
    (notice,) = world.receive(x)
    assert notice.message["type"] == "delivery_failed" and notice.message["sender_identity"] == "policy"
    assert notice.message["body"] == {"message_id": sent.message_id, "recipient": "b/y", "attempts": 6}
    assert notice.message["correlation_id"] == "thread-9"
    stored = world.row("SELECT reply_to FROM messages WHERE id = ?", (notice.message["id"],))
    assert stored["reply_to"] == sent.message_id
    # the notice is not itself reported when it cannot be delivered, and a late ack changes nothing
    with pytest.raises(StaleClaim):
        ack(world.deliveries, y, sent.delivery_id, "x" * 20)  # type: ignore[no-untyped-call]
    world.clock.advance(timedelta(days=1))
    assert world.receive(y) == []
    assert len(world.rows("SELECT id FROM messages WHERE type = 'delivery_failed'")) == 1


def test_dead_letter_of_a_notice_or_an_owner_message_sends_no_further_notice(world: World) -> None:
    owner_message = world.send(world.owner, "b/y")
    _exhaust(world, world.node("b/y"))
    assert world.messages.message_status(world.owner, owner_message.message_id)["state"] == "DEAD_LETTER"
    assert world.rows("SELECT id FROM messages WHERE type = 'delivery_failed'") == []
    # a notice that the sender never reads dead-letters without another notice
    world.send(world.node("a/x"), "b/y")
    _exhaust(world, world.node("b/y"))
    assert len(world.rows("SELECT id FROM messages WHERE type = 'delivery_failed'")) == 1
    _exhaust(world, world.node("a/x"))
    assert len(world.rows("SELECT id FROM messages WHERE type = 'delivery_failed'")) == 1


def test_a_task_bound_dead_letter_still_escalates_to_the_controller(world: World) -> None:
    controller = world.controller
    assert controller is not None
    project_a = world.row("SELECT id FROM projects WHERE name = 'a'")["id"]
    x = world.node("a/x")
    task = world.tasks.create_task(
        controller,
        project_a,
        TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=_key(),
    )
    task = world.tasks.transition(controller, task.id, "READY", task.version, idempotency_key=_key())
    task = world.tasks.assign(controller, task.id, x, None, task.version, idempotency_key=_key())
    lead = world.node("a/lead")
    world.tasks.set_participants(controller, task.id, [lead], task.version, idempotency_key=_key())
    sent = world.send(
        x, "a/lead", {"question": "?"}, task_id=task.id, correlation_id="t1", type="clarification_request"
    )
    _exhaust(world, lead)
    assert world.messages.message_status(x, sent.message_id)["state"] == "DEAD_LETTER"
    escalation = world.row("SELECT * FROM escalations WHERE cause = 'dead_letter'")
    assert escalation["task_id"] == task.id
    assert len(world.rows("SELECT id FROM messages WHERE type = 'delivery_failed'")) == 1


def test_s14_a_task_bound_dead_letter_with_no_controller_notifies_the_sender_only(bare_world: World) -> None:
    world = bare_world
    assert world.controller is None
    project_a = world.row("SELECT id FROM projects WHERE name = 'a'")["id"]
    x = world.node("a/x")
    task = world.tasks.create_task(
        world.owner,
        project_a,
        TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=_key(),
    )
    task = world.tasks.transition(world.owner, task.id, "READY", task.version, idempotency_key=_key())
    task = world.tasks.assign(world.owner, task.id, x, None, task.version, idempotency_key=_key())
    lead = world.node("a/lead")
    world.tasks.set_participants(world.owner, task.id, [lead], task.version, idempotency_key=_key())
    sent = world.send(
        x, "a/lead", {"question": "?"}, task_id=task.id, correlation_id="t2", type="clarification_request"
    )
    _exhaust(world, lead)
    assert world.messages.message_status(x, sent.message_id)["state"] == "DEAD_LETTER"
    assert len(world.events("delivery.dead_lettered")) == 1
    assert world.rows("SELECT id FROM escalations") == []  # no controller: no escalation
    (notice,) = world.receive(x)
    assert notice.message["type"] == "delivery_failed" and notice.message["sender_identity"] == "policy"
    assert notice.message["body"]["message_id"] == sent.message_id


def test_a_task_bound_send_must_stay_in_the_tasks_project(world: World) -> None:
    controller = world.controller
    assert controller is not None
    project_a = world.row("SELECT id FROM projects WHERE name = 'a'")["id"]
    x = world.node("a/x")
    task = world.tasks.create_task(
        controller,
        project_a,
        TaskFields(kind="impl", title="t", objective="do it", acceptance=["ok"], risk_tier="tier2"),
        idempotency_key=_key(),
    )
    task = world.tasks.transition(controller, task.id, "READY", task.version, idempotency_key=_key())
    task = world.tasks.assign(controller, task.id, x, None, task.version, idempotency_key=_key())
    with pytest.raises(Forbidden):
        world.send(x, "b/y", task_id=task.id, correlation_id="t", type="clarification_request")


# ------------------------------------------------------------ message_status


def test_message_status_is_for_the_sender_only(world: World) -> None:
    sent = world.send(world.node("a/x"), "b/y")
    for other in (world.node("b/y"), world.node("a/lead"), world.owner):
        with pytest.raises(NotSender):
            world.messages.message_status(other, sent.message_id)
    status = world.messages.message_status(world.node("a/x"), sent.message_id)
    assert set(status) == {
        "message_id",
        "delivery_id",
        "recipient",
        "state",
        "attempts",
        "created_at",
        "visible_after",
        "claimed_at",
        "acked_at",
        "dead_lettered_at",
    }


def test_pending_deliveries_stay_visible_after_the_recipient_is_removed(world: World) -> None:
    sent = world.send(world.node("a/x"), "b/y")
    world.participants.remove(world.owner, "b/y", idempotency_key=_key())
    status = world.messages.message_status(world.node("a/x"), sent.message_id)
    assert status["state"] == "PENDING" and status["recipient"] == "b/y"


# --------------------------------------------------------------------- roles


def test_a_role_is_defined_updated_with_expected_version_and_conflicts(world: World) -> None:
    created = world.roles.define(world.owner, "a", "qa", "Test things.", False, idempotency_key=_key())
    assert created["version"] == 1 and created["created"] is True
    updated = world.roles.define(
        world.owner, "a", "qa", "Test more things.", True, expected_version=1, idempotency_key=_key()
    )
    assert updated["version"] == 2 and updated["manage"] is True and updated["created"] is False
    with pytest.raises(VersionConflict):
        world.roles.define(world.owner, "a", "qa", "stale", False, expected_version=1, idempotency_key=_key())
    with pytest.raises(GuardFailed):  # an existing role needs expected_version
        world.roles.define(world.owner, "a", "qa", "no version", False, idempotency_key=_key())
    assert [e.type for e in world.events("role.")][-2:] == ["role.defined", "role.updated"]
    # the same key returns the same result without a second event
    first = world.roles.define(world.owner, "a", "ops", "Run it.", False, idempotency_key="same-key")
    again = world.roles.define(world.owner, "a", "ops", "Run it.", False, idempotency_key="same-key")
    assert again == first and again["version"] == 1
    assert len([e for e in world.events("role.") if e.details["name"] == "ops"]) == 1


def test_only_a_manager_or_the_owner_defines_roles_and_the_first_role_is_open(world: World) -> None:
    lead, dev = world.node("a/lead"), world.node("a/x")
    with pytest.raises(Forbidden):
        world.roles.define(dev, "a", "qa", "no", False, idempotency_key=_key())
    with pytest.raises(Forbidden):  # a manager of another project does not manage this one
        world.roles.define(lead, "b", "qa", "no", False, idempotency_key=_key())
    made = world.roles.define(lead, "a", "qa", "yes", False, idempotency_key=_key())
    assert made["name"] == "qa"
    # an empty project accepts its first role from any authenticated caller
    (world.a_dir.parent / "c").mkdir()
    world.projects.register(world.owner, world.a_dir.parent / "c", "c", idempotency_key=_key())
    first = world.roles.define(dev, "c", "builder", "Build.", True, idempotency_key=_key())
    assert first["created"] is True
    with pytest.raises(Forbidden):  # from the second role on the rule is the manage check
        world.roles.define(world.node("b/y"), "c", "other", "no", False, idempotency_key=_key())


def test_a_participant_needs_a_defined_role_and_a_free_name(world: World) -> None:
    with pytest.raises(RoleUnknown):
        world.nodes.create_participant(world.owner, "a", "z", "ghost", None, _key())
    with pytest.raises(GuardFailed):
        world.nodes.create_participant(world.owner, "a", "x", "dev", None, _key())
    for bad in ("Owner", "controller", "a b", ""):
        with pytest.raises(DomainValidationError):
            world.nodes.create_participant(world.owner, "a", bad, "dev", None, _key())
    with pytest.raises(Forbidden):
        world.nodes.create_participant(world.node("a/lead"), "a", "z", "dev", None, _key())


# ------------------------------------------------------------- participants


def test_participants_are_listed_and_removed_by_a_manager_or_the_owner(world: World) -> None:
    listed = world.participants.list_participants(world.node("a/x"), "a")
    assert [p["address"] for p in listed] == ["a/lead", "a/x"]
    entry = listed[1]
    assert entry["role"] == "dev" and entry["status"] == "active" and entry["waiting"] is False
    with pytest.raises(Forbidden):
        world.participants.remove(world.node("a/x"), "a/lead", idempotency_key=_key())
    with pytest.raises(Forbidden):
        world.participants.remove(world.node("a/lead"), "b/y", idempotency_key=_key())
    removed = world.participants.remove(world.node("a/lead"), "a/x", idempotency_key=_key())
    assert removed["address"] == "a/x"
    assert [p["address"] for p in world.participants.list_participants(world.owner, "a")] == ["a/lead"]
    both = world.participants.list_participants(world.owner, "a", include_retired=True)
    assert [p["address"] for p in both] == ["a/lead", "a/x"]
    with pytest.raises(GuardFailed):
        world.participants.remove(world.owner, "a/x", idempotency_key=_key())
    assert len(world.events("participant.removed")) == 1


# ------------------------------------------------------------------ projects


def _git(directory: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=directory,
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_project_register_is_idempotent_across_a_worktree_and_its_main_checkout(
    world: World, tmp_path: Path
) -> None:
    main = tmp_path / "repo"
    main.mkdir()
    _git(main, "init", "-q")
    _git(main, "commit", "-q", "--allow-empty", "-m", "first")
    linked = tmp_path / "repo-wt"
    _git(main, "worktree", "add", "-q", str(linked), "-b", "side")
    sub = main / "deep" / "er"
    sub.mkdir(parents=True)

    first = world.projects.register(world.owner, main, idempotency_key=_key())
    from_worktree = world.projects.register(world.owner, linked, idempotency_key=_key())
    from_subdir = world.projects.register(world.owner, sub, "ignored-name", idempotency_key=_key())
    assert first["created"] is True and first["name"] == "repo"
    assert from_worktree["created"] is False and from_subdir["created"] is False
    assert from_worktree["id"] == from_subdir["id"] == first["id"]
    assert len(world.events("project.registered")) == 3  # a, b and repo
    assert world.projects.resolve(project_dir=linked)["id"] == first["id"]
    assert world.projects.resolve(name="repo")["id"] == first["id"]


def test_project_names_are_unique_per_root_and_a_directory_outside_git_is_its_own_root(
    world: World, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(ProjectNameTaken):
        world.projects.register(world.owner, other, "a", idempotency_key=_key())
    made = world.projects.register(world.owner, other, idempotency_key=_key())
    assert made["name"] == "other" and made["created"] is True
    same = world.projects.register(world.owner, other, idempotency_key=_key())
    assert same["created"] is False and same["id"] == made["id"]
    with pytest.raises(DomainValidationError):
        world.projects.register(world.owner, tmp_path / "missing", idempotency_key=_key())
    with pytest.raises(DomainValidationError):
        world.projects.register(world.owner, other, "Bad Name", idempotency_key=_key())
    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    with pytest.raises(ProjectNotRegistered):
        world.projects.resolve(project_dir=unregistered)
    assert [p["name"] for p in world.projects.list_projects(world.node("a/x"))] == ["a", "b", "other"]


# ------------------------------------------------- project update and remove (P9)


def _version(world: World, name: str) -> int:
    return int(world.projects.resolve(name=name)["version"])


def test_project_list_shows_state_and_version(world: World) -> None:
    listed = world.projects.list_projects(world.owner)
    assert [(p["name"], p["version"], p["state"]) for p in listed] == [("a", 1, "active"), ("b", 1, "active")]
    assert listed[0]["former_name"] is None and listed[0]["retired_at"] is None


def test_update_moves_the_root_with_a_version_an_event_and_replays_by_key(
    world: World, tmp_path: Path
) -> None:
    moved = tmp_path / "moved"
    moved.mkdir()
    done = world.projects.update(world.owner, "a", moved, 1, idempotency_key="u1")
    assert done["changed"] is True and done["version"] == 2 and Path(done["repo_path"]) == moved.resolve()
    assert world.projects.resolve(project_dir=moved)["id"] == done["id"]
    with pytest.raises(ProjectNotRegistered):  # the old root no longer names the project
        world.projects.resolve(project_dir=world.a_dir)
    event = world.events("project.updated")
    assert (
        len(event) == 1 and event[0].details["name"] == "a" and event[0].details["from_root"] != done["root"]
    )
    # the same key with the same request is the stored result: no second change, no second event
    assert world.projects.update(world.owner, "a", moved, 1, idempotency_key="u1") == done
    assert _version(world, "a") == 2 and len(world.events("project.updated")) == 1
    # the same key with another request conflicts
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(IdempotencyConflict):
        world.projects.update(world.owner, "a", other, 1, idempotency_key="u1")
    # a stale version conflicts and changes nothing
    with pytest.raises(VersionConflict):
        world.projects.update(world.owner, "a", other, 1, idempotency_key=_key())
    assert _version(world, "a") == 2


def test_update_applies_the_registration_rules_and_a_same_root_changes_nothing(
    world: World, tmp_path: Path
) -> None:
    with pytest.raises(ProjectRootTaken) as taken:
        world.projects.update(world.owner, "a", world.b_dir, 1, idempotency_key=_key())
    assert taken.value.details["project"] == "b"
    with pytest.raises(DomainValidationError):
        world.projects.update(world.owner, "a", tmp_path / "missing", 1, idempotency_key=_key())
    for bad in (0, -1, True):
        with pytest.raises(DomainValidationError):
            world.projects.update(world.owner, "a", world.a_dir, bad, idempotency_key=_key())
    with pytest.raises(NotFound):
        world.projects.update(world.owner, "nope", world.a_dir, 1, idempotency_key=_key())
    same = world.projects.update(world.owner, "a", world.a_dir, 1, idempotency_key=_key())
    assert same["changed"] is False and same["version"] == 1
    assert world.events("project.updated") == []


def test_only_the_owner_or_the_projects_own_manager_updates_or_removes_a_project(
    world: World, tmp_path: Path
) -> None:
    dev, lead, other_lead = world.node("a/x"), world.node("a/lead"), world.add("b", "boss", "lead")
    target = tmp_path / "target"
    target.mkdir()
    for refused in (dev, other_lead, world.policy):  # a member, a manager of another project, a built-in node
        with pytest.raises(Forbidden):
            world.projects.update(refused, "a", target, 1, idempotency_key=_key())
        with pytest.raises(Forbidden):
            world.projects.remove(refused, "a", 1, idempotency_key=_key())
    assert _version(world, "a") == 1 and world.events("project.updated") == []
    assert world.projects.update(lead, "a", target, 1, idempotency_key=_key())["version"] == 2
    assert world.projects.update(world.owner, "b", world.b_dir, 1, idempotency_key=_key())["changed"] is False


def test_remove_is_refused_while_participants_are_live_and_lists_them(world: World) -> None:
    with pytest.raises(ProjectInUse) as busy:
        world.projects.remove(world.owner, "a", 1, idempotency_key=_key())
    listed = {p["address"]: p for p in busy.value.details["participants"]}
    assert set(listed) == {"a/lead", "a/x"} and "a/x" in str(busy.value)
    assert listed["a/x"]["pending_deliveries"] == 0 and listed["a/x"]["bound_sessions"] == 0
    world.send(world.owner, "a/x")
    with pytest.raises(ProjectInUse) as pending:
        world.projects.remove(world.owner, "a", 1, idempotency_key=_key())
    assert {p["address"]: p["pending_deliveries"] for p in pending.value.details["participants"]}["a/x"] == 1
    assert world.events("project.removed") == [] and _version(world, "a") == 1


def test_remove_retires_the_project_and_frees_its_name_and_root(world: World) -> None:
    old = world.projects.resolve(name="a")
    for address in ("a/x", "a/lead"):
        world.participants.remove(world.owner, address, idempotency_key=_key())
    with pytest.raises(VersionConflict):
        world.projects.remove(world.owner, "a", 7, idempotency_key=_key())
    gone = world.projects.remove(world.owner, "a", 1, idempotency_key="r1")
    assert gone["state"] == "retired" and gone["version"] == 2 and gone["former_name"] == "a"
    assert gone["root"] is None and gone["name"] == f"a~{old['id']}" and gone["retired_at"] is not None
    removed = world.events("project.removed")
    assert len(removed) == 1 and removed[0].details == {"name": "a", "root": old["root"]}
    # nothing is deleted: the row, its roles and its retired participants stay
    assert world.row("SELECT COUNT(*) AS n FROM roles WHERE project_id = ?", (old["id"],))["n"] == 2
    assert world.row("SELECT COUNT(*) AS n FROM nodes WHERE project_id = ?", (old["id"],))["n"] == 2
    # listed only on request; the old name and root answer nothing
    assert [p["name"] for p in world.projects.list_projects(world.owner)] == ["b"]
    everything = world.projects.list_projects(world.owner, include_retired=True)
    assert [(p["name"], p["state"]) for p in everything] == [(gone["name"], "retired"), ("b", "active")]
    with pytest.raises(NotFound):
        world.projects.resolve(name="a")
    with pytest.raises(ProjectNotRegistered):
        world.projects.resolve(project_dir=world.a_dir)
    # a retried remove (the answer was lost) gets the stored result; a new key finds no project
    assert world.projects.remove(world.owner, "a", 1, idempotency_key="r1") == gone
    assert len(world.events("project.removed")) == 1
    with pytest.raises(NotFound):
        world.projects.remove(world.owner, "a", 2, idempotency_key=_key())
    with pytest.raises(IdempotencyConflict):
        world.projects.remove(world.owner, "a", 5, idempotency_key="r1")


def test_a_removed_project_can_be_registered_again_under_the_same_name_and_root(world: World) -> None:
    old = world.projects.resolve(name="b")
    world.participants.remove(world.owner, "b/y", idempotency_key=_key())
    world.projects.remove(world.owner, "b", 1, idempotency_key=_key())
    again = world.projects.register(world.owner, world.b_dir, "b", idempotency_key=_key())
    assert again["created"] is True and again["id"] != old["id"] and again["version"] == 1
    assert again["name"] == "b" and again["state"] == "active"
    assert len(world.events("project.registered")) == 3
    # another project may take a freed name with a new root as well
    world.participants.remove(world.owner, "a/x", idempotency_key=_key())
    world.participants.remove(world.owner, "a/lead", idempotency_key=_key())
    world.projects.remove(world.owner, "a", 1, idempotency_key=_key())
    fresh = world.a_dir.parent / "fresh"
    fresh.mkdir()
    assert world.projects.register(world.owner, fresh, "a", idempotency_key=_key())["created"] is True


def test_open_tasks_and_the_served_catalog_keep_a_project_from_being_retired(world: World) -> None:
    project = world.projects.resolve(name="b")
    world.participants.remove(world.owner, "b/y", idempotency_key=_key())
    with world.store.write() as tx:
        tx.execute(
            "INSERT INTO tasks (id, project_id, kind, title, objective, acceptance, risk_tier, status, "
            "created_at, updated_at) VALUES ('t1', ?, 'implement', 't', 'o', '[]', 'tier1', 'CREATED', "
            "'2026-11-03T09:00:00.000Z', '2026-11-03T09:00:00.000Z')",
            (project["id"],),
        )
    with pytest.raises(ProjectInUse) as open_task:
        world.projects.remove(world.owner, "b", 1, idempotency_key=_key())
    assert open_task.value.details == {"open_tasks": 1}
    with world.store.write() as tx:
        tx.execute("UPDATE tasks SET status = 'CANCELLED' WHERE id = 't1'")
        tx.execute("UPDATE projects SET config_hash = 'abc' WHERE id = ?", (project["id"],))
    with pytest.raises(ProjectInUse) as served:
        world.projects.remove(world.owner, "b", 1, idempotency_key=_key())
    assert set(served.value.details) == {"catalog"}


def test_a_retried_update_returns_the_stored_result_after_the_destination_is_gone(
    world: World, tmp_path: Path
) -> None:
    moved = tmp_path / "moved"
    moved.mkdir()
    done = world.projects.update(world.owner, "a", moved, 1, idempotency_key="lost-answer")
    moved.rmdir()  # the first call succeeded; the folder disappears before the retry
    assert world.projects.update(world.owner, "a", moved, 1, idempotency_key="lost-answer") == done
    assert len(world.events("project.updated")) == 1
    with pytest.raises(DomainValidationError):  # a new operation still validates the directory
        world.projects.update(world.owner, "a", moved, 2, idempotency_key=_key())
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(IdempotencyConflict):  # the same key with another directory is a conflict
        world.projects.update(world.owner, "a", other, 1, idempotency_key="lost-answer")
