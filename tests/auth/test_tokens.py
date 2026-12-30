"""H2.01: token issue, rotation, revocation and authentication (client-supplied verifier)."""

import hashlib
from uuid import uuid4

import pytest

from tests.auth.conftest import AuthEnv
from trishul_agent_hub.auth.tokens import generate_token, hash_token
from trishul_agent_hub.errors import DomainValidationError, Forbidden, GuardFailed, NotFound, Unauthenticated


def _all_text(env: AuthEnv) -> str:
    chunks: list[str] = []
    with env.store.read() as rx:
        for table in ("nodes", "events", "idempotency_records"):
            for row in rx.fetchall(f"SELECT * FROM {table}"):
                chunks.append(repr(tuple(row)))
    return "\n".join(chunks)


def test_issue_stores_only_the_client_supplied_verifier(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    token = generate_token()
    assert token.startswith("hub_") and len(token) > 40
    issued = auth_env.tokens.issue_token(auth_env.owner, node, hash_token(token), uuid4().hex)
    assert (issued.node_id, issued.identity) == (node, "agent.core-engineer.1")
    assert not hasattr(issued, "token")
    with auth_env.store.read() as rx:
        row = rx.fetchone("SELECT * FROM nodes WHERE id = ?", (node,))
    assert row is not None
    assert row["token_sha256"] == hashlib.sha256(token.encode()).hexdigest()
    assert row["token_issued_at"] is not None
    assert row["revoked_at"] is None
    assert token not in _all_text(auth_env)


def test_authenticate_resolves_the_actor(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    token = auth_env.issue(node)
    actor = auth_env.tokens.authenticate(token)
    assert (actor.node_id, actor.identity, actor.kind) == (node, "agent.core-engineer.1", "specialist")
    assert (actor.provider, actor.role) == ("codex", "core-engineer")


@pytest.mark.parametrize("bad", ["", "hub_unknown", "not-a-token", "Bearer x"])
def test_unknown_token_is_unauthenticated(auth_env: AuthEnv, bad: str) -> None:
    with pytest.raises(Unauthenticated):
        auth_env.tokens.authenticate(bad)


def test_rotation_replaces_the_old_token(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    first = auth_env.issue(node)
    second = auth_env.issue(node)
    assert first != second
    with pytest.raises(Unauthenticated):
        auth_env.tokens.authenticate(first)
    assert auth_env.tokens.authenticate(second).node_id == node


def test_revoke_sets_revoked_at_and_clears_hash(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    token = auth_env.issue(node)
    auth_env.tokens.revoke(auth_env.owner, node, uuid4().hex)
    with pytest.raises(Unauthenticated):
        auth_env.tokens.authenticate(token)
    with auth_env.store.read() as rx:
        row = rx.fetchone("SELECT token_sha256, revoked_at FROM nodes WHERE id = ?", (node,))
    assert row is not None and row["token_sha256"] is None and row["revoked_at"] is not None
    with pytest.raises(GuardFailed):
        auth_env.tokens.revoke(auth_env.owner, node, uuid4().hex)


def test_reissue_after_revoke_clears_revoked_at(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    auth_env.issue(node)
    auth_env.tokens.revoke(auth_env.owner, node, uuid4().hex)
    token = auth_env.issue(node)
    assert auth_env.tokens.authenticate(token).node_id == node
    with auth_env.store.read() as rx:
        row = rx.fetchone("SELECT revoked_at FROM nodes WHERE id = ?", (node,))
    assert row is not None and row["revoked_at"] is None


def test_issue_and_revoke_emit_events_without_secrets(auth_env: AuthEnv) -> None:
    node = auth_env.node("agent.core-engineer.1")
    before = len(auth_env.events())
    token = auth_env.issue(node)
    auth_env.tokens.revoke(auth_env.owner, node, uuid4().hex)
    new = auth_env.events()[before:]
    assert [(t, e, a) for t, e, a, _ in new] == [
        ("token.issued", "node", auth_env.owner),
        ("token.revoked", "node", auth_env.owner),
    ]
    assert token not in repr(new)
    assert hashlib.sha256(token.encode()).hexdigest() not in repr(new)


def test_non_owner_cannot_issue_or_revoke(auth_env: AuthEnv) -> None:
    ctrl = auth_env.node("controller.x", kind="controller", role="controller", provider="claude")
    target = auth_env.node("agent.core-engineer.1")
    auth_env.issue(target)
    events, tokens_before = len(auth_env.events()), _all_text(auth_env)
    with pytest.raises(Forbidden):
        auth_env.tokens.issue_token(ctrl, target, hash_token(generate_token()), uuid4().hex)
    with pytest.raises(Forbidden):
        auth_env.tokens.revoke(ctrl, target, uuid4().hex)
    assert len(auth_env.events()) == events
    assert _all_text(auth_env) == tokens_before


def test_issue_for_unknown_node_and_policy(auth_env: AuthEnv) -> None:
    verifier = hash_token(generate_token())
    with pytest.raises(NotFound):
        auth_env.tokens.issue_token(auth_env.owner, "missing", verifier, uuid4().hex)
    with pytest.raises(GuardFailed):
        auth_env.tokens.issue_token(auth_env.owner, auth_env.policy, verifier, uuid4().hex)


@pytest.mark.parametrize("verifier", ["", "hub_plaintext", "A" * 64, "a" * 63, "g" * 64])
def test_issue_rejects_a_malformed_verifier(auth_env: AuthEnv, verifier: str) -> None:
    node = auth_env.node("agent.core-engineer.1")
    with pytest.raises(DomainValidationError):
        auth_env.tokens.issue_token(auth_env.owner, node, verifier, uuid4().hex)


def test_unique_hash_column(auth_env: AuthEnv) -> None:
    a = auth_env.node("a.one")
    b = auth_env.node("a.two")
    auth_env.issue(a)
    with auth_env.store.read() as rx:
        digest = rx.fetchone("SELECT token_sha256 AS h FROM nodes WHERE id = ?", (a,))
    assert digest is not None
    with pytest.raises(Exception, match="UNIQUE"), auth_env.store.write() as tx:
        tx.execute("UPDATE nodes SET token_sha256 = ? WHERE id = ?", (digest["h"], b))


def test_a_verifier_already_used_by_another_node_is_refused(auth_env: AuthEnv) -> None:
    a = auth_env.node("a.one")
    b = auth_env.node("a.two")
    token = auth_env.issue(a)
    events = len(auth_env.events())
    with pytest.raises(GuardFailed):
        auth_env.tokens.issue_token(auth_env.owner, b, hash_token(token), uuid4().hex)
    assert len(auth_env.events()) == events
    assert auth_env.tokens.authenticate(token).node_id == a
