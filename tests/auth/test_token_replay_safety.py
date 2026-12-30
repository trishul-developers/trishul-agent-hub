"""Acceptance checks for node and token mutations: keys, replay, authorization order, secrets."""

from uuid import uuid4

import pytest

from tests.auth.conftest import AuthEnv
from trishul_agent_hub.auth.nodes import Node
from trishul_agent_hub.auth.tokens import generate_token, hash_token
from trishul_agent_hub.errors import (
    DomainValidationError,
    Forbidden,
    IdempotencyConflict,
    Unauthenticated,
)


def _create(env: AuthEnv, actor: str, identity: str, key: str) -> Node:
    return env.nodes.create_node(actor, identity, "specialist", "codex", "core-engineer", key)


def _cache_and_events(env: AuthEnv) -> str:
    chunks: list[str] = []
    with env.store.read() as rx:
        for table in ("events", "idempotency_records"):
            chunks.extend(repr(tuple(row)) for row in rx.fetchall(f"SELECT * FROM {table}"))
    return "\n".join(chunks)


def _demote_owner(env: AuthEnv) -> None:
    """Remove the owner authority after the owner has already used its idempotency keys."""
    with env.store.write() as tx:
        tx.execute("UPDATE nodes SET kind = 'specialist' WHERE id = ?", (env.owner,))


# --- keys are required -------------------------------------------------------------------


@pytest.mark.parametrize("key", ["", " ", "\t\n"])
def test_create_issue_and_revoke_reject_a_blank_key(auth_env: AuthEnv, key: str) -> None:
    node = auth_env.node("key.agent")
    auth_env.issue(node)
    nodes, events = auth_env.count("nodes"), len(auth_env.events())
    cache = auth_env.count("idempotency_records")
    with pytest.raises(DomainValidationError):
        _create(auth_env, auth_env.owner, "key.other", key)
    with pytest.raises(DomainValidationError):
        auth_env.tokens.issue_token(auth_env.owner, node, hash_token(generate_token()), key)
    with pytest.raises(DomainValidationError):
        auth_env.tokens.revoke(auth_env.owner, node, key)
    assert auth_env.count("nodes") == nodes and len(auth_env.events()) == events
    assert auth_env.count("idempotency_records") == cache


# --- replay returns the stored public result ---------------------------------------------


def test_replays_return_the_stored_public_result_without_new_effects(auth_env: AuthEnv) -> None:
    node = _create(auth_env, auth_env.owner, "replay.agent", "create-1")
    assert _create(auth_env, auth_env.owner, "replay.agent", "create-1") == node
    verifier = hash_token(generate_token())
    issued = auth_env.tokens.issue_token(auth_env.owner, node.id, verifier, "issue-1")
    assert auth_env.tokens.issue_token(auth_env.owner, node.id, verifier, "issue-1") == issued
    assert auth_env.tokens.revoke(auth_env.owner, node.id, "revoke-1") is None
    assert auth_env.tokens.revoke(auth_env.owner, node.id, "revoke-1") is None  # no GuardFailed
    types = [t for t, *_ in auth_env.events()]
    assert types.count("node.created") == 1
    assert types.count("token.issued") == 1
    assert types.count("token.revoked") == 1
    assert auth_env.count("nodes") == 3  # owner, policy, replay.agent


def test_issue_replay_does_not_restore_rotated_or_revoked_token(auth_env: AuthEnv) -> None:
    node = auth_env.node("replay.agent")
    first, second = generate_token(), generate_token()
    initial = auth_env.tokens.issue_token(auth_env.owner, node, hash_token(first), "issue-1")
    auth_env.tokens.issue_token(auth_env.owner, node, hash_token(second), "issue-2")
    assert auth_env.tokens.issue_token(auth_env.owner, node, hash_token(first), "issue-1") == initial
    with pytest.raises(Unauthenticated):
        auth_env.tokens.authenticate(first)
    assert auth_env.tokens.authenticate(second).node_id == node
    auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")
    assert auth_env.tokens.issue_token(auth_env.owner, node, hash_token(first), "issue-1") == initial
    assert auth_env.tokens.issue_token(auth_env.owner, node, hash_token(second), "issue-2")
    for token in (first, second):
        with pytest.raises(Unauthenticated):
            auth_env.tokens.authenticate(token)
    with auth_env.store.read() as rx:
        row = rx.fetchone("SELECT token_sha256, revoked_at FROM nodes WHERE id = ?", (node,))
    assert row is not None and row["token_sha256"] is None and row["revoked_at"] is not None


def test_revoke_replay_does_not_revoke_a_later_token(auth_env: AuthEnv) -> None:
    node = auth_env.node("replay.agent")
    auth_env.issue(node)
    auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")
    later = auth_env.issue(node)
    auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")  # historical replay: a no-op
    assert auth_env.tokens.authenticate(later).node_id == node


# --- same key, different request ---------------------------------------------------------


def test_the_same_key_with_a_different_request_conflicts(auth_env: AuthEnv) -> None:
    node = auth_env.node("conflict.agent")
    other = auth_env.node("conflict.other")
    first, second = generate_token(), generate_token()
    _create(auth_env, auth_env.owner, "conflict.one", "create-1")
    auth_env.tokens.issue_token(auth_env.owner, node, hash_token(first), "issue-1")
    auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")
    events, nodes = len(auth_env.events()), auth_env.count("nodes")
    with pytest.raises(IdempotencyConflict):
        _create(auth_env, auth_env.owner, "conflict.two", "create-1")
    with pytest.raises(IdempotencyConflict):
        auth_env.tokens.issue_token(auth_env.owner, node, hash_token(second), "issue-1")
    with pytest.raises(IdempotencyConflict):
        auth_env.tokens.issue_token(auth_env.owner, other, hash_token(first), "issue-1")
    with pytest.raises(IdempotencyConflict):
        auth_env.tokens.revoke(auth_env.owner, other, "revoke-1")
    assert len(auth_env.events()) == events and auth_env.count("nodes") == nodes


# --- authorization is checked against current state before any cache read -----------------


def test_a_demoted_actor_is_refused_instead_of_served_a_cached_result(auth_env: AuthEnv) -> None:
    node = auth_env.node("demoted.agent")
    verifier = hash_token(generate_token())
    _create(auth_env, auth_env.owner, "demoted.one", "create-1")
    auth_env.tokens.issue_token(auth_env.owner, node, verifier, "issue-1")
    auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")  # all three results are now cached
    _demote_owner(auth_env)
    events, cache = len(auth_env.events()), auth_env.count("idempotency_records")
    with pytest.raises(Forbidden):
        _create(auth_env, auth_env.owner, "demoted.one", "create-1")
    with pytest.raises(Forbidden):
        auth_env.tokens.issue_token(auth_env.owner, node, verifier, "issue-1")
    with pytest.raises(Forbidden):
        auth_env.tokens.revoke(auth_env.owner, node, "revoke-1")
    # Not even a request that conflicts with the cached one reveals that the cache exists.
    with pytest.raises(Forbidden):
        _create(auth_env, auth_env.owner, "demoted.two", "create-1")
    assert len(auth_env.events()) == events and auth_env.count("idempotency_records") == cache


def test_another_actor_never_receives_a_cached_result(auth_env: AuthEnv) -> None:
    spec = auth_env.node("agent.core-engineer.1")
    node = auth_env.node("other.agent")
    verifier = hash_token(generate_token())
    _create(auth_env, auth_env.owner, "other.one", "k")
    auth_env.tokens.issue_token(auth_env.owner, node, verifier, "k")
    auth_env.tokens.revoke(auth_env.owner, node, "k")
    with pytest.raises(Forbidden):
        _create(auth_env, spec, "other.one", "k")
    with pytest.raises(Forbidden):
        auth_env.tokens.issue_token(spec, node, verifier, "k")
    with pytest.raises(Forbidden):
        auth_env.tokens.revoke(spec, node, "k")


# --- no plaintext, no verifier outside the nodes row -------------------------------------


def test_cache_and_events_hold_public_metadata_only(auth_env: AuthEnv) -> None:
    node = _create(auth_env, auth_env.owner, "public.agent", uuid4().hex)
    token = generate_token()
    verifier = hash_token(token)
    auth_env.tokens.issue_token(auth_env.owner, node.id, verifier, "issue-1")
    auth_env.tokens.issue_token(auth_env.owner, node.id, verifier, "issue-1")
    auth_env.tokens.revoke(auth_env.owner, node.id, "revoke-1")
    text = _cache_and_events(auth_env)
    assert token not in text and verifier not in text
    with auth_env.store.read() as rx:
        row = rx.fetchone(
            "SELECT result FROM idempotency_records WHERE operation = 'token.issue' AND key = 'issue-1'"
        )
    assert row is not None
    assert row["result"] == f'{{"identity":"public.agent","node_id":"{node.id}"}}'
