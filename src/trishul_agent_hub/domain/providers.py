"""Provider status (PLAN_V2 sections 5.1 and 5.3): is a provider usable right now.

``provider_status`` rows are written by the owner and the controller (through ``provider_set``) and
by the hub itself when a run reports a usage limit. A provider with no row is ``available``. A
``paused`` or ``exhausted`` row blocks new runs and routing until its ``until`` time passes; an
empty ``until`` blocks until someone sets it ``available`` again.
"""

import sqlite3
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor
from trishul_agent_hub.clock import Clock, format_ts, parse_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.catalog import CatalogProvider
from trishul_agent_hub.domain.events import EventLog
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import DomainValidationError, NotFound, VersionConflict
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.records import require_text
from trishul_agent_hub.store.db import Rx, Store, Tx

ENTITY_PROVIDER = "provider"
STATES = ("available", "paused", "exhausted", "unknown")
_BLOCKING = ("paused", "exhausted")
_OP_SET = "provider.set"
_MAX_REASON = 500


def read_status(db: Tx | Rx, provider: str) -> sqlite3.Row | None:
    """The stored status row of ``provider``, or None (available)."""
    return db.fetchone("SELECT * FROM provider_status WHERE provider = ?", (provider,))


def is_blocked(row: sqlite3.Row | None, now: str) -> bool:
    """True when ``row`` pauses or exhausts the provider at ``now`` (a stored timestamp)."""
    if row is None or row["state"] not in _BLOCKING:
        return False
    return row["until"] is None or str(row["until"]) > now


def status_view(row: sqlite3.Row, now: str) -> dict[str, Any]:
    """The public form of a status row."""
    return {
        "provider": row["provider"],
        "state": row["state"],
        "until": row["until"],
        "reason": row["reason"],
        "source": row["source"],
        "version": row["version"],
        "updated_at": row["updated_at"],
        "blocked": is_blocked(row, now),
    }


def write_status(
    tx: Tx,
    events: EventLog,
    now: str,
    actor: str,
    provider: str,
    state: str,
    until: str | None,
    reason: str,
    source: str,
    expected_version: int | None = None,
) -> sqlite3.Row:
    """Insert or update the status row and emit ``provider.set``, inside the caller's transaction.

    ``expected_version`` is 0 for a provider without a row. None skips the check (the hub's own
    writes, which hold the single writer and read the row in the same transaction).
    """
    row = read_status(tx, provider)
    current = 0 if row is None else int(row["version"])
    if expected_version is not None and expected_version != current:
        raise VersionConflict("provider", provider, expected_version, current)
    if row is None:
        tx.execute(
            "INSERT INTO provider_status (provider, state, until, reason, source, version, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?)",
            (provider, state, until, reason, source, now),
        )
    else:
        updated = tx.execute(
            "UPDATE provider_status SET state = ?, until = ?, reason = ?, source = ?, "
            "version = version + 1, updated_at = ? WHERE provider = ? AND version = ?",
            (state, until, reason, source, now, provider, current),
        )
        if updated != 1:
            raise VersionConflict("provider", provider, current, -1)
    events.emit(
        tx,
        ENTITY_PROVIDER,
        provider,
        ev.PROVIDER_SET,
        actor,
        {
            "provider": provider,
            "state": state,
            "until": until,
            "reason": reason,
            "source": source,
            "previous_state": None if row is None else row["state"],
        },
    )
    fresh = read_status(tx, provider)
    assert fresh is not None
    return fresh


def status_list(db: Tx | Rx, names: list[str], now: str) -> list[dict[str, Any]]:
    """The status of each named provider; a provider with no row is ``available``."""
    result: list[dict[str, Any]] = []
    for name in names:
        row = read_status(db, name)
        if row is None:
            result.append(
                {
                    "provider": name,
                    "state": "available",
                    "until": None,
                    "reason": "",
                    "source": None,
                    "version": 0,
                    "updated_at": None,
                    "blocked": False,
                }
            )
        else:
            result.append(status_view(row, now))
    return result


class ProviderService:
    """Read and set provider status."""

    def __init__(self, store: Store, clock: Clock, ids: IdFactory, catalog: CatalogProvider) -> None:
        self._store = store
        self._clock = clock
        self._catalog = catalog
        self._events = EventLog(clock, ids)

    def status(self, actor: str) -> list[dict[str, Any]]:
        """``provider_status``: every catalog provider with its status (``available`` when unset)."""
        names = sorted(self._catalog.current().config.providers.providers)
        now = format_ts(self._clock.now())
        with self._store.read() as rx:
            authorize(load_actor(rx, actor), Operation.PROVIDER_READ, Context())
            return status_list(rx, names, now)

    def set(
        self,
        actor: str,
        provider: str,
        state: str,
        until: str | None,
        reason: str,
        expected_version: int,
        *,
        idempotency_key: str,
    ) -> dict[str, Any]:
        """``provider_set``: the owner sets any state; the controller only ``paused`` and ``available``."""
        require_text(idempotency_key, "idempotency_key")
        if state not in STATES:
            raise DomainValidationError(f"state must be one of {', '.join(STATES)}")
        if until is not None:
            try:
                parse_ts(until)
            except ValueError as exc:
                raise DomainValidationError(f"until: {exc}") from exc
        if not isinstance(reason, str) or len(reason) > _MAX_REASON:
            raise DomainValidationError(f"reason must be text of at most {_MAX_REASON} characters")
        if state == "available":
            until = None
        request = {
            "provider": provider,
            "state": state,
            "until": until,
            "reason": reason,
            "expected_version": expected_version,
        }

        def fn(tx: Tx) -> dict[str, Any]:
            if provider not in self._catalog.current().config.providers.providers:
                raise NotFound("provider", provider)
            now = format_ts(self._clock.now())
            source = "owner" if acting.kind == "owner" else "controller"
            row = write_status(
                tx, self._events, now, actor, provider, state, until, reason, source, expected_version
            )
            return status_view(row, now)

        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            authorize(acting, Operation.PROVIDER_SET, Context(requested_state=state))
            return run_idempotent(tx, self._clock, actor, _OP_SET, idempotency_key, request, fn)
