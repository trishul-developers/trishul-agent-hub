"""H2.02: node management and bootstrap."""

from uuid import uuid4

import pytest

from tests.auth.conftest import AuthEnv
from trishul_agent_hub.auth.tokens import generate_token, hash_token
from trishul_agent_hub.errors import DomainValidationError, Forbidden, GuardFailed, IdempotencyConflict


def test_create_node_emits_event_with_real_actor(auth_env: AuthEnv) -> None:
    before = len(auth_env.events())
    node = auth_env.nodes.create_node(
        auth_env.owner, "agent.core-engineer.1", "specialist", "codex", "core-engineer", uuid4().hex
    )
    assert (node.identity, node.kind, node.provider, node.role, node.status) == (
        "agent.core-engineer.1",
        "specialist",
        "codex",
        "core-engineer",
        "active",
    )
    assert node.created_at is not None and node.has_token is False
    assert [(t, e, a) for t, e, a, _ in auth_env.events()[before:]] == [
        ("node.created", "node", auth_env.owner)
    ]


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"provider": "nope", "role": "core-engineer"}, DomainValidationError),
        ({"provider": "codex", "role": "nope"}, DomainValidationError),
        ({"kind": "owner"}, GuardFailed),
        ({"kind": "policy"}, GuardFailed),
        ({"kind": "wizard"}, DomainValidationError),
        ({"identity": ""}, DomainValidationError),
        ({"identity": "has space"}, DomainValidationError),
        ({"identity": "owner"}, GuardFailed),
    ],
)
def test_create_node_rejections(auth_env: AuthEnv, kwargs: dict[str, str], expected: type[Exception]) -> None:
    args = {
        "identity": "x.node",
        "kind": "specialist",
        "provider": "codex",
        "role": "core-engineer",
        **kwargs,
    }
    nodes, events = auth_env.count("nodes"), len(auth_env.events())
    with pytest.raises(expected):
        auth_env.nodes.create_node(auth_env.owner, **args, idempotency_key=uuid4().hex)  # type: ignore[arg-type]
    assert auth_env.count("nodes") == nodes and len(auth_env.events()) == events


def test_create_node_non_owner_forbidden_without_trace(auth_env: AuthEnv) -> None:
    spec = auth_env.node("agent.core-engineer.1")
    nodes, events = auth_env.count("nodes"), len(auth_env.events())
    with pytest.raises(Forbidden):
        auth_env.nodes.create_node(spec, "agent.other.1", "specialist", "codex", "core-engineer", uuid4().hex)
    with pytest.raises(Forbidden):
        auth_env.nodes.list_nodes(spec)
    assert auth_env.count("nodes") == nodes and len(auth_env.events()) == events


def test_create_node_is_idempotent_per_key(auth_env: AuthEnv) -> None:
    a = auth_env.nodes.create_node(auth_env.owner, "a.one", "specialist", "codex", "core-engineer", "k1")
    b = auth_env.nodes.create_node(auth_env.owner, "a.one", "specialist", "codex", "core-engineer", "k1")
    assert a == b and auth_env.count("nodes") == 3
    with pytest.raises(IdempotencyConflict):
        auth_env.nodes.create_node(auth_env.owner, "a.two", "specialist", "codex", "core-engineer", "k1")


def test_list_nodes_hides_token_material(auth_env: AuthEnv) -> None:
    node = auth_env.node("a.one")
    token = generate_token()
    auth_env.tokens.issue_token(auth_env.owner, node, hash_token(token), uuid4().hex)
    nodes = auth_env.nodes.list_nodes(auth_env.owner)
    assert {n.identity for n in nodes} == {"owner", "policy", "a.one"}
    mine = next(n for n in nodes if n.identity == "a.one")
    assert mine.has_token is True and mine.token_issued_at is not None
    assert token not in repr(nodes) and "token_sha256" not in repr(nodes)
    assert "token_sha256" not in mine.to_dict()


def test_bootstrap_creates_nodes_and_tokens_once(auth_env: AuthEnv) -> None:
    written: list[dict[str, str]] = []
    before = len(auth_env.events())
    result = auth_env.nodes.bootstrap(written.append)
    # PLAN_V2 section 5.8: the bootstrap no longer creates the gateway node (was gateway.unity).
    assert set(result.created) == {"controller", "runtime"}
    assert set(result.issued) == {"owner", "controller", "runtime"}
    assert len(written) == 1 and set(written[0]) == set(result.issued)
    kinds = {n.identity: n.kind for n in auth_env.nodes.list_nodes(auth_env.owner)}
    assert kinds["controller"] == "controller" and kinds["runtime"] == "runtime"
    assert "gateway.unity" not in kinds
    for identity, token in written[0].items():
        assert auth_env.tokens.authenticate(token).identity == identity
    new = auth_env.events()[before:]
    assert {t for t, _, _, _ in new} == {"node.created", "token.issued"}
    assert {a for _, _, a, _ in new} == {auth_env.owner}
    assert len(new) == 2 + 3
    assert not any(tok in repr(new) for tok in written[0].values())


def test_bootstrap_rerun_never_reissues(auth_env: AuthEnv) -> None:
    written: list[dict[str, str]] = []
    auth_env.nodes.bootstrap(written.append)
    events = len(auth_env.events())
    again: list[dict[str, str]] = []
    result = auth_env.nodes.bootstrap(again.append)
    assert result.created == () and result.issued == () and again == []
    assert len(auth_env.events()) == events
    for token in written[0].values():
        auth_env.tokens.authenticate(token)


def test_bootstrap_fills_only_never_issued_tokens(auth_env: AuthEnv) -> None:
    written: list[dict[str, str]] = []
    auth_env.nodes.bootstrap(written.append)
    ctrl = next(n for n in auth_env.nodes.list_nodes(auth_env.owner) if n.identity == "controller")
    auth_env.tokens.revoke(auth_env.owner, ctrl.id, uuid4().hex)  # init must not undo revocation
    with auth_env.store.write() as tx:
        tx.execute(
            "UPDATE nodes SET token_sha256 = NULL, token_issued_at = NULL, revoked_at = NULL "
            "WHERE identity = 'runtime'"
        )
    again: list[dict[str, str]] = []
    result = auth_env.nodes.bootstrap(again.append)
    assert result.issued == ("runtime",)
    assert set(again[0]) == {"runtime"}


def test_bootstrap_stores_no_hash_when_token_delivery_fails(auth_env: AuthEnv) -> None:
    def fail(_: dict[str, str]) -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        auth_env.nodes.bootstrap(fail)
    with auth_env.store.read() as rx:
        row = rx.fetchone("SELECT COUNT(*) AS c FROM nodes WHERE token_sha256 IS NOT NULL")
    assert row is not None and row["c"] == 0
