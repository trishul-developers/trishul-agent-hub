"""Deliveries (H2.06): claim, acknowledge, extend, with a lazily evaluated visibility timeout.

``receive`` is one write transaction, so two receivers for the same recipient identity are
serialised by the store's single writer and can never claim the same delivery. There is no
background thread: expiry of a claim is evaluated when the recipient next receives.
"""

import hashlib
import hmac
import json
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from hmac import compare_digest
from typing import Any

from trishul_agent_hub.auth.permissions import Context, Operation, authorize, load_actor, run_id_of
from trishul_agent_hub.clock import Clock, format_ts, parse_ts
from trishul_agent_hub.domain import events as ev
from trishul_agent_hub.domain.idempotency import run_idempotent
from trishul_agent_hub.errors import DomainValidationError, Forbidden, NotFound, StaleClaim, VersionConflict
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.addresses import SOFTWARE_KINDS, address_of
from trishul_agent_hub.messaging.escalations import create_escalation
from trishul_agent_hub.messaging.messages import decode_body
from trishul_agent_hub.messaging.records import Writer, dump_json, event_ref, node_by_id, require_text
from trishul_agent_hub.store.db import Rx, Store, Tx

DELIVERY_FAILED = "delivery_failed"
MAX_RECEIVE = 1000
MAX_VISIBILITY_SECONDS = 3600
MAX_CLAIM_SECONDS = 3600


@dataclass(frozen=True)
class Received:
    """A claimed delivery with its message."""

    delivery_id: str
    claim_token: str
    attempts: int
    visible_after: str
    message: dict[str, Any]
    version: int

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form."""
        return {
            "delivery_id": self.delivery_id,
            "claim_token": self.claim_token,
            "attempts": self.attempts,
            "visible_after": self.visible_after,
            "message": self.message,
            "version": self.version,
        }


@dataclass(frozen=True)
class AckResult:
    """The state of a delivery after ``ack``."""

    delivery_id: str
    state: str
    acked_at: str | None
    version: int

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form."""
        return {
            "delivery_id": self.delivery_id,
            "state": self.state,
            "acked_at": self.acked_at,
            "version": self.version,
        }


@dataclass(frozen=True)
class ExtendResult:
    """The new visibility deadline after ``extend``."""

    delivery_id: str
    visible_after: str
    version: int

    def to_dict(self) -> dict[str, Any]:
        """JSON-compatible form."""
        return {"delivery_id": self.delivery_id, "visible_after": self.visible_after, "version": self.version}


def _token(seed: str, actor: str, key: str, delivery_id: str, version: int) -> str:
    message = json.dumps(
        ["agent-hub.delivery.claim.v1", actor, key, delivery_id, version], separators=(",", ":")
    )
    return hmac.new(bytes.fromhex(seed), message.encode(), hashlib.sha256).hexdigest()


def _token_v2(
    key: bytes, actor: str, run_id: str | None, idempotency_key: str, delivery_id: str, version: int
) -> str:
    """Hub-derived claim token (PLAN_V2 section 5.2): the agent supplies no entropy."""
    message = json.dumps(
        ["agent-hub.delivery.claim.v2", actor, run_id or "", idempotency_key, delivery_id, version],
        separators=(",", ":"),
    )
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def _token_hash(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode()).hexdigest()


def _message_view(tx: Tx, message_id: str) -> dict[str, Any]:
    row = tx.fetchone(
        "SELECT m.*, n.identity AS sender_identity FROM messages m JOIN nodes n ON n.id = m.sender_node "
        "WHERE m.id = ?",
        (message_id,),
    )
    assert row is not None
    return {
        "id": row["id"],
        "type": row["type"],
        "task_id": row["task_id"],
        "correlation_id": row["correlation_id"],
        "revision": row["revision"],
        "sender_node": row["sender_node"],
        "sender_identity": row["sender_identity"],
        "expected_response": row["expected_response"],
        "respond_by": row["respond_by"],
        "body": decode_body(row["body"]),
        "converted_from": row["converted_from"],
        "created_at": row["created_at"],
    }


class DeliveryService:
    """Claim and acknowledge deliveries for the acting node."""

    def __init__(
        self,
        store: Store,
        clock: Clock,
        ids: IdFactory,
        max_delivery_attempts: int = 5,
        claim_key: bytes | None = None,
    ) -> None:
        if max_delivery_attempts < 1:
            raise ValueError("max_delivery_attempts must be >= 1")
        if claim_key is not None and len(claim_key) != 32:
            raise ValueError("claim_key must be 32 bytes")
        self._claim_key = claim_key
        self._store = store
        self._clock = clock
        self._writer = Writer(clock, ids)
        self._max_attempts = max_delivery_attempts

    def receive(
        self,
        actor: str,
        max: int = 10,
        visibility_seconds: int = 300,
        *,
        idempotency_key: str,
        claim_seed: str | None = None,
    ) -> list[Received]:
        """Claim up to ``max`` visible deliveries of ``actor`` (``inbox.receive``).

        A delivery that has now been claimed more than ``max_delivery_attempts`` times without an
        acknowledgement becomes ``DEAD_LETTER`` instead, with an open controller escalation.

        Without ``claim_seed`` the hub derives each claim token from its own claim key (v2); with a
        seed the original v1 derivation is used unchanged.
        """
        if not 1 <= max <= MAX_RECEIVE:
            raise DomainValidationError(f"max must be between 1 and {MAX_RECEIVE}")
        if not 1 <= visibility_seconds <= MAX_VISIBILITY_SECONDS:
            raise DomainValidationError(f"visibility_seconds must be between 1 and {MAX_VISIBILITY_SECONDS}")
        require_text(idempotency_key, "idempotency_key")
        fingerprint: dict[str, Any] = {"max": max, "visibility_seconds": visibility_seconds}
        if claim_seed is None:
            if self._claim_key is None:
                raise DomainValidationError("claim_seed is required when no claim key is configured")
            fingerprint["derivation"] = "hub"
            fingerprint["run_id"] = run_id_of(actor) or ""
        else:
            try:
                seed_bytes = bytes.fromhex(claim_seed)
            except ValueError as exc:
                raise DomainValidationError("claim_seed must be 32 bytes encoded as hexadecimal") from exc
            if len(seed_bytes) != 32 or len(claim_seed) != 64:
                raise DomainValidationError("claim_seed must be 32 bytes encoded as hexadecimal")
            fingerprint["seed_hash"] = hashlib.sha256(seed_bytes).hexdigest()
        with self._store.write() as tx:
            acting = load_actor(tx, actor)
            authorize(acting, Operation.INBOX_RECEIVE, Context(recipient_node=acting.node_id))
            result = run_idempotent(
                tx,
                self._clock,
                actor,
                "inbox.receive",
                idempotency_key,
                fingerprint,
                lambda tx: self._receive_once(
                    tx, actor, acting, max, visibility_seconds, idempotency_key, claim_seed
                ),
            )
            received = []
            for snapshot in result["deliveries"]:
                message_task = snapshot["message"]["task_id"]
                if message_task is not None:  # a task-free message is readable by its recipient
                    task = tx.fetchone("SELECT * FROM tasks WHERE id = ?", (message_task,))
                    authorize(
                        acting,
                        Operation.TASK_READ,
                        Context.for_task(task) if task else Context(has_task=True),
                    )
                received.append(
                    Received(
                        claim_token=self._derive_token(
                            claim_seed, actor, idempotency_key, snapshot["delivery_id"], snapshot["version"]
                        ),
                        **snapshot,
                    )
                )
            return received

    def _derive_token(
        self, claim_seed: str | None, actor: str, idempotency_key: str, delivery_id: str, version: int
    ) -> str:
        if claim_seed is not None:
            return _token(claim_seed, actor, idempotency_key, delivery_id, version)
        assert self._claim_key is not None
        return _token_v2(self._claim_key, actor, run_id_of(actor), idempotency_key, delivery_id, version)

    def _receive_once(
        self,
        tx: Tx,
        actor: str,
        acting: Any,
        max: int,
        visibility_seconds: int,
        idempotency_key: str,
        claim_seed: str | None,
    ) -> dict[str, Any]:
        claimed: list[dict[str, Any]] = []
        now_dt = self._clock.now()
        now = format_ts(now_dt)
        visible_after = format_ts(now_dt + timedelta(seconds=visibility_seconds))
        rows = tx.fetchall(
            "SELECT d.id, d.message_id, d.attempts, d.version, m.task_id FROM deliveries d "
            "JOIN messages m ON m.id = d.message_id "
            "WHERE d.recipient_node = ? AND d.state IN ('PENDING', 'CLAIMED') AND d.visible_after <= ? "
            "ORDER BY m.created_at, d.id",
            (actor, now),
        )
        eligible = 0
        run_id = run_id_of(actor)
        for row in rows:
            if row["task_id"] is not None:
                task = tx.fetchone("SELECT * FROM tasks WHERE id = ?", (row["task_id"],))
                if task is None:
                    continue
                try:
                    authorize(acting, Operation.TASK_READ, Context.for_task(task))
                except Forbidden:
                    continue
            if eligible >= max:
                break
            eligible += 1
            attempts = row["attempts"] + 1
            if attempts > self._max_attempts:
                self._dead_letter(tx, now, actor, row, attempts)
                continue
            version = row["version"] + 1
            token = self._derive_token(claim_seed, actor, idempotency_key, row["id"], version)
            self._guarded_update(
                tx,
                row,
                "state = 'CLAIMED', claim_token = ?, visible_after = ?, attempts = ?, claimed_by_run = ?",
                (_token_hash(token), visible_after, attempts, run_id),
            )
            entity, entity_id = event_ref(row["task_id"], row["message_id"])
            self._writer.events.emit(
                tx,
                entity,
                entity_id,
                ev.DELIVERY_CLAIMED,
                actor,
                {
                    "delivery_id": row["id"],
                    "message_id": row["message_id"],
                    "attempts": attempts,
                    "visible_after": visible_after,
                },
            )
            claimed.append(
                {
                    "delivery_id": row["id"],
                    "attempts": attempts,
                    "visible_after": visible_after,
                    "message": _message_view(tx, row["message_id"]),
                    "version": version,
                }
            )
        return {"deliveries": claimed}

    def _guarded_update(self, tx: Tx, row: sqlite3.Row, assignments: str, params: tuple[Any, ...]) -> None:
        updated = tx.execute(
            f"UPDATE deliveries SET {assignments}, version = version + 1 WHERE id = ? AND version = ?",
            (*params, row["id"], row["version"]),
        )
        if updated != 1:
            raise VersionConflict("delivery", row["id"], row["version"], -1)

    def _dead_letter(self, tx: Tx, now: str, actor: str, row: sqlite3.Row, attempts: int) -> None:
        """Dead-letter a delivery: its event, a failure notice to the sender, and (task-bound) an escalation.

        Nothing here needs a controller: without one, a task-bound dead letter only has the notice.
        """
        self._guarded_update(tx, row, "state = 'DEAD_LETTER', claim_token = NULL, attempts = ?", (attempts,))
        entity, entity_id = event_ref(row["task_id"], row["message_id"])
        self._writer.events.emit(
            tx,
            entity,
            entity_id,
            ev.DELIVERY_DEAD_LETTERED,
            actor,
            {"delivery_id": row["id"], "message_id": row["message_id"], "attempts": attempts},
        )
        self._notify_sender(tx, now, actor, row, attempts)
        has_controller = tx.fetchone("SELECT 1 FROM nodes WHERE kind = 'controller' LIMIT 1") is not None
        if row["task_id"] is not None and has_controller:
            create_escalation(
                tx,
                self._writer,
                now=now,
                actor=actor,
                task_id=row["task_id"],
                raised_by=actor,
                audience="controller",
                cause="dead_letter",
                question=(
                    f"Delivery {row['id']} of message {row['message_id']} was claimed "
                    f"{self._max_attempts} times without acknowledgement and is dead-lettered."
                ),
                options=[],
                recommendation=None,
                source_message_id=row["message_id"],
                notify=True,
            )

    def _notify_sender(self, tx: Tx, now: str, recipient_id: str, row: sqlite3.Row, attempts: int) -> None:
        """Send the original sender a ``delivery_failed`` message from ``policy`` (messenger.md section 7.4).

        None goes to the owner or a software node, and none for a notice itself, so a failure never chains.
        """
        message = tx.fetchone("SELECT * FROM messages WHERE id = ?", (row["message_id"],))
        policy = tx.fetchone("SELECT * FROM nodes WHERE identity = 'policy'")
        assert message is not None and policy is not None
        sender = node_by_id(tx, message["sender_node"])
        if (
            message["type"] == DELIVERY_FAILED
            or sender["kind"] == "owner"
            or sender["kind"] in SOFTWARE_KINDS
        ):
            return
        recipient = node_by_id(tx, recipient_id)
        self._writer.post_message(
            tx,
            now=now,
            actor=policy["id"],
            sender=policy["id"],
            recipient=sender,
            type=DELIVERY_FAILED,
            task_id=None,
            correlation_id=message["correlation_id"],
            revision=None,
            expected_response="none",
            respond_by=None,
            body_json=dump_json(
                {
                    "message_id": row["message_id"],
                    "recipient": address_of(tx, recipient),
                    "attempts": attempts,
                },
                "body",
            ),
            reply_to=row["message_id"],
        )

    @staticmethod
    def _load_for_recipient(tx: Rx | Tx, actor_id: str, delivery_id: str) -> tuple[sqlite3.Row, str | None]:
        row = tx.fetchone(
            "SELECT d.*, m.task_id FROM deliveries d JOIN messages m ON m.id = d.message_id WHERE d.id = ?",
            (delivery_id,),
        )
        if row is None:
            raise NotFound("delivery", delivery_id)
        acting = load_actor(tx, actor_id)
        authorize(acting, Operation.DELIVERY_ACK, Context(recipient_node=row["recipient_node"]))
        return row, row["task_id"]

    @staticmethod
    def _holds_claim(row: sqlite3.Row, claim_token: str) -> bool:
        stored = row["claim_token"]
        return stored is not None and compare_digest(stored.encode(), _token_hash(claim_token).encode())

    def ack(
        self, actor: str, delivery_id: str, claim_token: str, expected_version: int, idempotency_key: str
    ) -> AckResult:
        """Acknowledge a claimed delivery; the claim token is the concurrency check.

        A token that is not the delivery's current claim (a stale token after a re-claim, or a
        dead letter) is ``StaleClaim``. Acknowledging an acknowledged delivery with the same
        token succeeds and changes nothing.
        """
        require_text(idempotency_key, "idempotency_key")
        with self._store.write() as tx:
            row, task_id = self._load_for_recipient(tx, actor, delivery_id)
            result = run_idempotent(
                tx,
                self._clock,
                actor,
                "delivery.ack",
                idempotency_key,
                {
                    "delivery_id": delivery_id,
                    "token_hash": _token_hash(claim_token),
                    "expected_version": expected_version,
                },
                lambda tx: self._ack_once(tx, actor, row, task_id, expected_version, claim_token).to_dict(),
            )
            return AckResult(**result)

    def _ack_once(
        self,
        tx: Tx,
        actor: str,
        row: sqlite3.Row,
        task_id: str | None,
        expected_version: int,
        claim_token: str,
    ) -> AckResult:
        delivery_id = row["id"]
        if not self._holds_claim(row, claim_token) or row["state"] not in ("CLAIMED", "ACKNOWLEDGED"):
            raise StaleClaim(delivery_id)
        if row["version"] != expected_version:
            raise VersionConflict("delivery", delivery_id, expected_version, row["version"])
        if row["state"] == "ACKNOWLEDGED":
            return AckResult(delivery_id, "ACKNOWLEDGED", row["acked_at"], row["version"])
        now = format_ts(self._clock.now())
        self._guarded_update(tx, row, "state = 'ACKNOWLEDGED', acked_at = ?", (now,))
        entity, entity_id = event_ref(task_id, row["message_id"])
        self._writer.events.emit(
            tx,
            entity,
            entity_id,
            ev.DELIVERY_ACKNOWLEDGED,
            actor,
            {"delivery_id": delivery_id, "message_id": row["message_id"], "attempts": row["attempts"]},
        )
        return AckResult(delivery_id, "ACKNOWLEDGED", now, row["version"] + 1)

    def extend(
        self,
        actor: str,
        delivery_id: str,
        claim_token: str,
        seconds: int,
        expected_version: int,
        idempotency_key: str,
    ) -> ExtendResult:
        """Push the visibility deadline of a held claim by ``seconds``.

        The deadline may not pass 3600 s after the claim was made (the time of the delivery's
        latest ``delivery.claimed`` event).
        """
        if seconds < 1:
            raise DomainValidationError("seconds must be >= 1")
        require_text(idempotency_key, "idempotency_key")
        with self._store.write() as tx:
            row, task_id = self._load_for_recipient(tx, actor, delivery_id)
            result = run_idempotent(
                tx,
                self._clock,
                actor,
                "delivery.extend",
                idempotency_key,
                {
                    "delivery_id": delivery_id,
                    "token_hash": _token_hash(claim_token),
                    "seconds": seconds,
                    "expected_version": expected_version,
                },
                lambda tx: self._extend_once(
                    tx, actor, row, task_id, seconds, expected_version, claim_token
                ).to_dict(),
            )
            return ExtendResult(**result)

    def _extend_once(
        self,
        tx: Tx,
        actor: str,
        row: sqlite3.Row,
        task_id: str | None,
        seconds: int,
        expected_version: int,
        claim_token: str,
    ) -> ExtendResult:
        delivery_id = row["id"]
        if not self._holds_claim(row, claim_token) or row["state"] != "CLAIMED":
            raise StaleClaim(delivery_id)
        if row["version"] != expected_version:
            raise VersionConflict("delivery", delivery_id, expected_version, row["version"])
        now_dt = self._clock.now()
        base = max(parse_ts(row["visible_after"]), now_dt)
        target = base + timedelta(seconds=seconds)
        entity, entity_id = event_ref(task_id, row["message_id"])
        claimed = tx.fetchone(
            "SELECT at FROM events WHERE entity = ? AND entity_id = ? AND type = ? "
            "AND json_extract(details, '$.delivery_id') = ? ORDER BY seq DESC LIMIT 1",
            (entity, entity_id, ev.DELIVERY_CLAIMED, delivery_id),
        )
        assert claimed is not None
        limit = parse_ts(claimed["at"]) + timedelta(seconds=MAX_CLAIM_SECONDS)
        if target > limit:
            raise DomainValidationError(
                f"a claim may be held at most {MAX_CLAIM_SECONDS} seconds in total; "
                f"the deadline would pass {format_ts(limit)}"
            )
        visible_after = format_ts(target)
        self._guarded_update(tx, row, "visible_after = ?", (visible_after,))
        self._writer.events.emit(
            tx,
            entity,
            entity_id,
            ev.DELIVERY_EXTENDED,
            actor,
            {"delivery_id": delivery_id, "visible_after": visible_after, "seconds": seconds},
        )
        return ExtendResult(delivery_id, visible_after, row["version"] + 1)

    def status(self) -> dict[tuple[str, str], int]:
        """Delivery counts per (recipient identity, state), for ``thub deliveries status``."""
        with self._store.read() as rx:
            rows = rx.fetchall(
                "SELECT n.identity AS identity, d.state AS state, COUNT(*) AS c FROM deliveries d "
                "JOIN nodes n ON n.id = d.recipient_node GROUP BY n.identity, d.state "
                "ORDER BY n.identity, d.state"
            )
        return {(r["identity"], r["state"]): r["c"] for r in rows}

    def claim_status(self, actor: str, delivery_id: str, claim_token: str) -> dict[str, Any]:
        """Read the version and state of a held claim without changing it."""
        with self._store.read() as rx:
            row, _ = self._load_for_recipient(rx, actor, delivery_id)
            if not self._holds_claim(row, claim_token):
                raise StaleClaim(delivery_id)
            return {"version": row["version"], "state": row["state"], "visible_after": row["visible_after"]}

    def reconcile_claim_tokens(self) -> None:
        """Convert legacy claim tokens transactionally at hub startup."""
        with self._store.write() as tx:
            policy = tx.fetchone("SELECT id FROM nodes WHERE identity = 'policy'")
            assert policy is not None
            rows = tx.fetchall(
                "SELECT d.*, m.task_id FROM deliveries d JOIN messages m ON m.id = d.message_id "
                "WHERE d.claim_token IS NOT NULL AND d.claim_token NOT LIKE 'sha256:%'"
            )
            for row in rows:
                self._guarded_update(tx, row, "claim_token = ?", (_token_hash(row["claim_token"]),))
                entity, entity_id = event_ref(row["task_id"], row["message_id"])
                self._writer.events.emit(
                    tx,
                    entity,
                    entity_id,
                    "delivery.claim_token_reconciled",
                    policy["id"],
                    {"delivery_id": row["id"]},
                )
