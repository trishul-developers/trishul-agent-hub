"""App credentials (messenger.md section 6.1): one bearer credential per connected app.

``thub connect <app>`` issues a credential for an app such as "my-app". The credential
authenticates only; it carries no participant identity. Each credential is attached to a gateway
node ``app.<app>`` that acts for the app until a chat joins a role (``session_join``). The client
generates the token and sends its SHA-256 verifier; the hub stores the verifier and never the
token, exactly like node tokens (``auth/tokens.py``).

Issuing a credential for an app rotates the previous one: it is revoked and the chats that were
bound under it end with it. Revoking ends them too.
"""

import re
from typing import Any

from trishul_agent_hub.auth.nodes import insert_node
from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.bindings import end_bindings_of_credential
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import DomainValidationError, GuardFailed
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Store, Tx

APP_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
GATEWAY_PREFIX = "app."
ENTITY_APP_CREDENTIAL = "app_credential"
_OP_ISSUE = "app_credential.issue"
_OP_REVOKE = "app_credential.revoke"
_VERIFIER_RE = re.compile(r"[0-9a-f]{64}")


def gateway_identity(app: str) -> str:
    """The identity of the gateway node that acts for an app until a chat joins."""
    return f"{GATEWAY_PREFIX}{app}"


def check_app_name(app: str) -> str:
    """Return ``app`` when it is a valid app name, else raise a validation error."""
    if not isinstance(app, str) or not APP_NAME_RE.fullmatch(app):
        raise DomainValidationError(f"app name must match {APP_NAME_RE.pattern}")
    return app


class AppCredentialService:
    """Issue, rotate and revoke app credentials (owner only)."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory) -> None:
        self._store = store
        self._clock = clock
        self._ids = ids
        self._events = EventLog(clock, ids)

    def issue(
        self, actor: str, app: str, provider: str | None, verifier: str, *, idempotency_key: str
    ) -> dict[str, Any]:
        """Issue the credential of ``app`` from its verifier, rotating any previous one."""
        require_text(idempotency_key, "idempotency_key")
        check_app_name(app)
        if not _VERIFIER_RE.fullmatch(verifier):
            raise DomainValidationError("verifier must be a lowercase SHA-256 digest")
        if provider is not None:
            require_text(provider, "provider")
        request = {"app": app, "provider": provider, "verifier": verifier}

        def fn(tx: Tx) -> dict[str, Any]:
            if tx.fetchone("SELECT 1 FROM app_credentials WHERE token_sha256 = ?", (verifier,)) is not None:
                raise GuardFailed("verifier_in_use", "that credential verifier is already in use")
            now = format_ts(self._clock.now())
            gateway = tx.fetchone("SELECT id, kind FROM nodes WHERE identity = ?", (gateway_identity(app),))
            if gateway is None:
                insert_node(
                    tx,
                    self._events,
                    self._clock,
                    self._ids,
                    actor,
                    gateway_identity(app),
                    "gateway",
                    None,
                    None,
                )
            elif gateway["kind"] != "gateway":
                raise GuardFailed("identity_exists", f"{gateway_identity(app)!r} is not a gateway node")
            for previous in tx.fetchall(
                "SELECT id FROM app_credentials WHERE app = ? AND revoked_at IS NULL ORDER BY id", (app,)
            ):
                self._revoke_credential(tx, actor, previous["id"], app, "rotated", now)
            credential_id = self._ids.new()
            tx.execute(
                "INSERT INTO app_credentials (id, app, provider, token_sha256, issued_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (credential_id, app, provider, verifier, now),
            )
            self._events.emit(
                tx,
                ENTITY_APP_CREDENTIAL,
                credential_id,
                ev.APP_CREDENTIAL_ISSUED,
                actor,
                {"app": app, "provider": provider},
            )
            return {"id": credential_id, "app": app, "provider": provider, "issued_at": now}

        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.APP_CREDENTIAL_ISSUE, Context())
            return run_idempotent(tx, self._clock, actor, _OP_ISSUE, idempotency_key, request, fn)

    def revoke(self, actor: str, app: str, *, idempotency_key: str) -> dict[str, Any]:
        """Revoke the active credential of ``app`` and end the chats bound under it (owner only)."""
        require_text(idempotency_key, "idempotency_key")
        check_app_name(app)

        def fn(tx: Tx) -> dict[str, Any]:
            rows = tx.fetchall(
                "SELECT id FROM app_credentials WHERE app = ? AND revoked_at IS NULL ORDER BY id", (app,)
            )
            if not rows:
                raise GuardFailed("no_active_credential", f"app {app!r} has no active credential")
            now = format_ts(self._clock.now())
            for row in rows:
                self._revoke_credential(tx, actor, row["id"], app, "revoked", now)
            return {"app": app, "revoked": len(rows)}

        with self._store.write() as tx:
            authorize(load_actor(tx, actor), Operation.APP_CREDENTIAL_REVOKE, Context())
            return run_idempotent(tx, self._clock, actor, _OP_REVOKE, idempotency_key, {"app": app}, fn)

    def _revoke_credential(
        self, tx: Tx, actor: str, credential_id: str, app: str, reason: str, now: str
    ) -> None:
        """Stamp one credential as revoked, end its bindings and emit the events for both."""
        tx.execute(
            "UPDATE app_credentials SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, credential_id),
        )
        ended = end_bindings_of_credential(
            tx,
            self._events,
            actor,
            credential_id,
            reason=f"credential_{reason}",
            event_type=ev.SESSION_LEFT,
            now=now,
        )
        self._events.emit(
            tx,
            ENTITY_APP_CREDENTIAL,
            credential_id,
            ev.APP_CREDENTIAL_REVOKED,
            actor,
            {"app": app, "reason": reason, "bindings_ended": ended},
        )
