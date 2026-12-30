"""A2.1: every operation x node kind matches the H2.03 matrix."""

import pytest

from trishul_agent_hub.auth.permissions import PERMISSIONS, Actor, Context, Operation, authorize
from trishul_agent_hub.errors import Forbidden

KINDS = ("owner", "controller", "policy", "runtime", "gateway", "orchestrator", "specialist")
OWNER_CTRL = {"owner", "controller"}
OWNER_CTRL_POLICY = {"owner", "controller", "policy"}
ME = "node-me"
OTHER = "node-other"


def actor(kind: str, provider: str | None = None, role: str | None = None) -> Actor:
    return Actor(node_id=ME, identity=f"id.{kind}", kind=kind, provider=provider, role=role)


# Context in which the actor is neither task owner nor participant of the task involved.
STRANGER = Context(has_task=True, task_owner_node=OTHER, participants=frozenset({"node-peer"}))


def send(message_type: str) -> Context:
    return Context(has_task=True, task_owner_node=OTHER, message_type=message_type)


PLAIN: list[tuple[Operation, Context, set[str]]] = [
    (Operation.TASK_CREATE, Context(), OWNER_CTRL),
    (Operation.TASK_CREATE_SUBTASK, STRANGER, OWNER_CTRL),
    (Operation.TASK_ASSIGN, STRANGER, OWNER_CTRL),
    (Operation.TASK_UNASSIGN, STRANGER, OWNER_CTRL),
    (Operation.TASK_SET_PRIORITY, STRANGER, OWNER_CTRL),
    (Operation.TASK_ADD_DEPENDENCY, STRANGER, OWNER_CTRL),
    (Operation.TASK_SET_PARTICIPANTS, STRANGER, OWNER_CTRL),
    (Operation.TASK_BLOCK, STRANGER, OWNER_CTRL),
    (Operation.TASK_TRANSITION, STRANGER, OWNER_CTRL_POLICY),
    (Operation.TASK_ACCEPT, STRANGER, OWNER_CTRL),
    # PLAN_V2 section 5.2: a runtime may start or fail attempts only for agents it runs, so a stranger
    # context allows no kind (was {"runtime"}); the runs-this-agent case is in test_agent_permissions.
    (Operation.ATTEMPT_START, STRANGER, set()),
    (Operation.ATTEMPT_FAIL, STRANGER, set()),
    (Operation.ATTEMPT_SUBMIT_CANDIDATE, STRANGER, set()),
    (Operation.MESSAGE_SEND, send("status_notice"), OWNER_CTRL),
    (Operation.MESSAGE_SEND, send("task_assignment"), OWNER_CTRL_POLICY),
    (Operation.MESSAGE_SEND, send("dependency_ready"), OWNER_CTRL_POLICY),
    (Operation.INBOX_RECEIVE, Context(recipient_node=OTHER), set()),
    (Operation.DELIVERY_ACK, Context(recipient_node=OTHER), set()),
    (Operation.ESCALATION_RAISE, STRANGER, OWNER_CTRL_POLICY),
    (Operation.ESCALATION_RESOLVE, Context(audience="controller"), OWNER_CTRL),
    (Operation.ESCALATION_RESOLVE, Context(has_task=True, audience="owner"), {"owner"}),
    (Operation.ESCALATION_RESOLVE, Context(has_task=False, audience="owner"), OWNER_CTRL),
    (Operation.NODE_CREATE, Context(), {"owner"}),
    (Operation.NODE_LIST, Context(), {"owner"}),
    (Operation.TOKEN_ISSUE, Context(), {"owner"}),
    (Operation.TOKEN_REVOKE, Context(), {"owner"}),
    (Operation.TASK_READ, STRANGER, OWNER_CTRL_POLICY),
    (Operation.EVENTS_READ, STRANGER, OWNER_CTRL_POLICY),
    (Operation.ARTIFACT_PUT, STRANGER, OWNER_CTRL_POLICY),
    (Operation.ARTIFACT_READ, STRANGER, OWNER_CTRL_POLICY),
    (Operation.ARTIFACT_PUT, Context(has_task=False), OWNER_CTRL),
    (Operation.ARTIFACT_READ, Context(has_task=False), OWNER_CTRL),
    (Operation.REVIEW_SUBMIT, STRANGER, set()),
    (Operation.REVIEW_READ, STRANGER, OWNER_CTRL_POLICY),
    (Operation.CATALOG_READ, Context(), set(KINDS)),
    (Operation.CATALOG_VALIDATE, Context(), {"owner", "controller", "orchestrator"}),
    (Operation.CATALOG_APPLY, Context(), OWNER_CTRL),
    # PLAN_V2 sections 5.2 and 5.3 (scoped cases for orchestrators and runtimes: test_agent_permissions)
    (Operation.AGENT_CREATE, Context(), OWNER_CTRL),
    (Operation.AGENT_BIND, Context(), {"owner"}),
    (Operation.AGENT_UPDATE, Context(), OWNER_CTRL),
    (Operation.AGENT_PAUSE, Context(), OWNER_CTRL),
    (Operation.AGENT_RESUME, Context(), OWNER_CTRL),
    (Operation.AGENT_RETIRE, Context(), OWNER_CTRL),
    (Operation.AGENT_READ, Context(), set(KINDS)),
    (Operation.SESSION_READ, Context(target_node=OTHER, target_provider="prov"), OWNER_CTRL),
    (Operation.SESSION_ARCHIVE, Context(target_node=OTHER, target_provider="prov"), OWNER_CTRL),
    (Operation.PROVIDER_READ, Context(), set(KINDS)),
    (Operation.PROVIDER_SET, Context(requested_state="exhausted"), {"owner"}),
    (Operation.TASK_ROUTE, Context(target_provider="prov"), OWNER_CTRL),
    (Operation.RUNNER_HELLO, Context(), {"runtime"}),
    (Operation.RUNNER_WORK, Context(), {"runtime"}),
    (Operation.RUN_START, Context(target_runner_node=OTHER), set()),
    (Operation.RUN_FINISH, Context(target_runner_node=OTHER), set()),
    (Operation.RUN_LIST, Context(), {"runtime"}),
    # messenger (M1): task-free sends are for conversing kinds; the project rules need a context to grant more
    (Operation.MESSAGE_SEND, Context(), {"owner", "controller", "orchestrator", "specialist"}),
    (Operation.MESSAGE_STATUS, Context(message_sender=OTHER), set()),
    (Operation.PROJECT_REGISTER, Context(), set(KINDS)),
    (Operation.PROJECT_LIST, Context(), set(KINDS)),
    (Operation.PROJECT_UPDATE, Context(), {"owner"}),
    (Operation.PROJECT_REMOVE, Context(), {"owner"}),
    (Operation.ROLE_DEFINE, Context(), {"owner"}),
    (Operation.ROLE_LIST, Context(), set(KINDS)),
    (Operation.ROLE_READ_INSTRUCTIONS, Context(), {"owner"}),
    (Operation.PARTICIPANT_LIST, Context(), set(KINDS)),
    (Operation.PARTICIPANT_REMOVE, Context(), {"owner"}),
    # messenger (M2): app credentials and sessions. A plain node token never joins or leaves a session.
    (Operation.APP_CREDENTIAL_ISSUE, Context(), {"owner"}),
    (Operation.APP_CREDENTIAL_REVOKE, Context(), {"owner"}),
    (Operation.BINDING_LIST, Context(), {"owner"}),
    (Operation.BINDING_END, Context(), {"owner"}),
    (Operation.SESSION_JOIN, Context(), set()),
    (Operation.SESSION_LEAVE, Context(), set()),
    (Operation.INBOX_WAIT, Context(recipient_node=ME), set(KINDS)),
    (Operation.INBOX_WAIT, Context(recipient_node=OTHER), set()),
]


def _cases() -> list[tuple[Operation, Context, str, bool]]:
    return [(op, ctx, kind, kind in allowed) for op, ctx, allowed in PLAIN for kind in KINDS]


@pytest.mark.parametrize(("op", "ctx", "kind", "allowed"), _cases())
def test_matrix_plain_actor(op: Operation, ctx: Context, kind: str, allowed: bool) -> None:
    if allowed:
        authorize(actor(kind), op, ctx)
    else:
        with pytest.raises(Forbidden) as info:
            authorize(actor(kind), op, ctx)
        assert info.value.operation == op.value


def test_every_operation_has_a_rule() -> None:
    assert set(PERMISSIONS) == set(Operation)
    assert {op for op, _, _ in PLAIN} == set(Operation)


OWNS = Context(has_task=True, task_owner_node=ME)
PARTICIPANT = Context(has_task=True, task_owner_node=OTHER, participants=frozenset({ME}))


@pytest.mark.parametrize("kind", ["specialist", "orchestrator", "runtime", "gateway"])
def test_task_owner_rights(kind: str) -> None:
    for op in (
        Operation.TASK_BLOCK,
        Operation.ATTEMPT_START,
        Operation.ATTEMPT_FAIL,
        Operation.ATTEMPT_SUBMIT_CANDIDATE,
        Operation.TASK_READ,
        Operation.EVENTS_READ,
        Operation.ESCALATION_RAISE,
        Operation.ARTIFACT_PUT,
        Operation.ARTIFACT_READ,
        Operation.REVIEW_READ,
    ):
        authorize(actor(kind), op, OWNS)
    authorize(
        actor(kind),
        Operation.MESSAGE_SEND,
        Context(has_task=True, task_owner_node=ME, message_type="status_notice"),
    )
    # owning a task never grants accept, review, assign, participants, transitions or node management
    for op in (
        Operation.TASK_ACCEPT,
        Operation.REVIEW_SUBMIT,
        Operation.TASK_ASSIGN,
        Operation.TASK_UNASSIGN,
        Operation.TASK_SET_PARTICIPANTS,
        Operation.TASK_TRANSITION,
        Operation.NODE_CREATE,
        Operation.TOKEN_ISSUE,
    ):
        with pytest.raises(Forbidden):
            authorize(actor(kind), op, OWNS)
    with pytest.raises(Forbidden):
        authorize(
            actor(kind),
            Operation.MESSAGE_SEND,
            Context(has_task=True, task_owner_node=ME, message_type="task_assignment"),
        )


@pytest.mark.parametrize("kind", ["specialist", "orchestrator"])
def test_participant_rights(kind: str) -> None:
    for op in (
        Operation.TASK_READ,
        Operation.EVENTS_READ,
        Operation.ESCALATION_RAISE,
        Operation.ARTIFACT_PUT,
        Operation.REVIEW_READ,
    ):
        authorize(actor(kind), op, PARTICIPANT)
    authorize(
        actor(kind),
        Operation.MESSAGE_SEND,
        Context(has_task=True, participants=frozenset({ME}), message_type="clarification_request"),
    )
    for op in (Operation.TASK_BLOCK, Operation.ATTEMPT_START, Operation.ATTEMPT_SUBMIT_CANDIDATE):
        with pytest.raises(Forbidden):
            authorize(actor(kind), op, PARTICIPANT)


def test_recipient_only() -> None:
    for op in (Operation.INBOX_RECEIVE, Operation.DELIVERY_ACK):
        authorize(actor("specialist"), op, Context(recipient_node=ME))
        with pytest.raises(Forbidden):
            authorize(actor("owner"), op, Context(recipient_node=OTHER))


def test_subtask_rules() -> None:
    parent = Context(has_task=True, task_owner_node=OTHER, task_owner_provider="claude")
    authorize(actor("orchestrator", provider="claude"), Operation.TASK_CREATE_SUBTASK, parent)
    with pytest.raises(Forbidden):
        authorize(actor("orchestrator", provider="codex"), Operation.TASK_CREATE_SUBTASK, parent)
    with pytest.raises(Forbidden):
        authorize(actor("orchestrator", provider=None), Operation.TASK_CREATE_SUBTASK, Context(has_task=True))
    can = Context(has_task=True, task_owner_node=ME, role_task_kinds=frozenset({"implement", "subtask"}))
    authorize(actor("specialist", role="core-engineer"), Operation.TASK_CREATE_SUBTASK, can)
    for ctx in (
        Context(has_task=True, task_owner_node=ME, role_task_kinds=frozenset({"implement"})),
        Context(has_task=True, task_owner_node=OTHER, role_task_kinds=frozenset({"implement", "subtask"})),
    ):
        with pytest.raises(Forbidden):
            authorize(actor("specialist", role="core-engineer"), Operation.TASK_CREATE_SUBTASK, ctx)


def test_escalation_resolve_unknown_audience_denied() -> None:
    with pytest.raises(Forbidden):
        authorize(actor("owner"), Operation.ESCALATION_RESOLVE, Context(audience=None))


@pytest.mark.parametrize("kind", KINDS)
def test_review_submit_needs_a_reviewer_capable_participant_who_is_not_the_owner(kind: str) -> None:
    reviewer_capable = kind == "specialist"
    both = Context(has_task=True, task_owner_node=ME, participants=frozenset({ME}))
    with pytest.raises(Forbidden):
        authorize(actor(kind), Operation.REVIEW_SUBMIT, both)  # the owner never reviews its own task
    with pytest.raises(Forbidden):
        authorize(actor(kind), Operation.REVIEW_SUBMIT, OWNS)
    with pytest.raises(Forbidden):
        authorize(actor(kind), Operation.REVIEW_SUBMIT, STRANGER)
    if reviewer_capable:
        authorize(actor(kind), Operation.REVIEW_SUBMIT, PARTICIPANT)
    else:
        with pytest.raises(Forbidden):
            authorize(actor(kind), Operation.REVIEW_SUBMIT, PARTICIPANT)


def test_accept_is_the_transition_to_accepted_and_stays_owner_and_controller_only() -> None:
    assert Operation.TASK_ACCEPT.value == "task.transition.accept"
    for kind in KINDS:
        if kind in OWNER_CTRL:
            authorize(actor(kind), Operation.TASK_ACCEPT, STRANGER)
        else:
            with pytest.raises(Forbidden):
                authorize(actor(kind), Operation.TASK_ACCEPT, STRANGER)


@pytest.mark.parametrize("kind", KINDS)
def test_messenger_project_rules_grant_by_fact_not_by_kind(kind: str) -> None:
    manager = Context(actor_manages=True)
    empty = Context(project_is_empty=True)
    member = Context(same_project=True)
    for op, ctx in (
        (Operation.ROLE_DEFINE, manager),
        (Operation.ROLE_DEFINE, empty),  # the bootstrap: the first role of an empty project
        (Operation.PARTICIPANT_REMOVE, manager),
        (Operation.PROJECT_UPDATE, manager),
        (Operation.PROJECT_REMOVE, manager),
        (Operation.ROLE_READ_INSTRUCTIONS, member),
        (Operation.MESSAGE_STATUS, Context(message_sender=ME)),
    ):
        authorize(actor(kind), op, ctx)
    if kind != "owner":
        with pytest.raises(Forbidden):
            authorize(actor(kind), Operation.PARTICIPANT_REMOVE, empty)  # the bootstrap covers roles only
        for op in (Operation.PROJECT_UPDATE, Operation.PROJECT_REMOVE):
            for refused in (empty, member, Context()):  # members without manage, strangers, empty projects
                with pytest.raises(Forbidden):
                    authorize(actor(kind), op, refused)
