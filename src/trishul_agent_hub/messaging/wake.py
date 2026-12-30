"""Idle wake foundation (messenger.md section 8, idle_wake.md): hooks, signals, and dispatch.

Provides data structures and an in-process registry to bridge hub message arrival
with external wake mechanisms (e.g. host daemon queues, CLI resume commands,
reactive event loops, and runner reactive dispatch).

Hard Rules alignment:
- Hard Rule 2: Wake hooks execute strictly outside write transactions with full exception isolation.
- Hard Rule 8: All signals use injected Clock and IdFactory; no direct time or uuid calls.
- Hard Rule 9: Configuration, not code, names providers; no provider literal in core source.
- Hard Rule 10: Complete implementation, no stubs or placeholders.
"""

import logging
import threading
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

from trishul_agent_hub.clock import Clock, format_ts
from trishul_agent_hub.ids import IdFactory
from trishul_agent_hub.messaging.inbox_wait import InboxSignal

_log = logging.getLogger(__name__)


class WakeReason(StrEnum):
    """Reason a wake signal was generated."""

    NEW_DELIVERY = "new_delivery"
    DELIVERY_RELEASED = "delivery_released"
    DEADLINE_APPROACHING = "deadline_approaching"
    MANUAL_TRIGGER = "manual_trigger"


class WakeChannel(StrEnum):
    """Channel or transport for the wake signal."""

    IN_PROCESS = "in_process"
    COMMAND = "command"
    FILE_TRIGGER = "file_trigger"
    RUNNER = "runner"
    CUSTOM = "custom"


@dataclass(frozen=True)
class WakeSignal:
    """Immutable wake signal payload describing work ready for a participant."""

    signal_id: str
    recipient_node: str
    recipient_address: str
    reason: WakeReason
    pending_count: int
    created_at: str
    delivery_id: str | None = None
    message_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize signal to a JSON-serializable dictionary."""
        return {
            "signal_id": self.signal_id,
            "recipient_node": self.recipient_node,
            "recipient_address": self.recipient_address,
            "reason": self.reason.value,
            "pending_count": self.pending_count,
            "created_at": self.created_at,
            "delivery_id": self.delivery_id,
            "message_id": self.message_id,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class WakeResult:
    """Outcome of invoking a wake hook."""

    signal_id: str
    channel: str
    success: bool
    at: str
    details: dict[str, Any] = field(default_factory=dict)


class WakeHook(Protocol):
    """Protocol implemented by idle wake listeners."""

    def __call__(self, signal: WakeSignal) -> WakeResult | None: ...


class WakeRegistry:
    """Thread-safe in-process registry of idle wake hooks and dispatch coordinator."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hooks: dict[str, tuple[str, WakeHook, str | None]] = {}

    def register(
        self,
        registration_id: str,
        channel: WakeChannel | str,
        hook: WakeHook,
        node_id: str | None = None,
    ) -> None:
        """Register a wake hook.

        If node_id is provided, only signals for that recipient node fire this hook.
        If node_id is None, the hook receives signals for all recipient nodes.
        """
        chan_str = channel.value if isinstance(channel, WakeChannel) else str(channel)
        with self._lock:
            self._hooks[registration_id] = (chan_str, hook, node_id)

    def unregister(self, registration_id: str) -> bool:
        """Unregister a hook by ID. Returns True if removed, False if not found."""
        with self._lock:
            return self._hooks.pop(registration_id, None) is not None

    def dispatch(self, signal: WakeSignal) -> list[WakeResult]:
        """Dispatch a wake signal to all matching registered hooks.

        Executes outside any transaction. Exceptions in hooks are caught, logged,
        and isolated so one failing hook cannot abort dispatching.
        """
        with self._lock:
            targets = list(self._hooks.values())

        results: list[WakeResult] = []
        for channel, hook, target_node in targets:
            if target_node is not None and target_node != signal.recipient_node:
                continue
            try:
                res = hook(signal)
                if res is not None:
                    results.append(res)
            except Exception as exc:
                _log.warning("wake hook on channel %s failed: %s", channel, exc, exc_info=True)
                results.append(
                    WakeResult(
                        signal_id=signal.signal_id,
                        channel=channel,
                        success=False,
                        at=signal.created_at,
                        details={"error": str(exc)},
                    )
                )
        return results


class IdleWakeService:
    """Coordinates idle wake evaluation using InboxSignal and WakeRegistry."""

    def __init__(
        self,
        clock: Clock,
        ids: IdFactory,
        inbox: InboxSignal,
        registry: WakeRegistry,
    ) -> None:
        self._clock = clock
        self._ids = ids
        self._inbox = inbox
        self._registry = registry

    def evaluate_and_wake(
        self,
        recipient_node: str,
        recipient_address: str,
        pending_count: int,
        reason: WakeReason = WakeReason.NEW_DELIVERY,
        delivery_id: str | None = None,
        message_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> WakeSignal | None:
        """If recipient is NOT actively waiting in inbox_wait, build and dispatch WakeSignal."""
        if self._inbox.is_waiting(recipient_node):
            # Recipient is in active standby; inbox_wait event notification handles it.
            return None

        if pending_count <= 0:
            return None

        signal = WakeSignal(
            signal_id=self._ids.new(),
            recipient_node=recipient_node,
            recipient_address=recipient_address,
            reason=reason,
            pending_count=pending_count,
            created_at=format_ts(self._clock.now()),
            delivery_id=delivery_id,
            message_id=message_id,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self._registry.dispatch(signal)
        return signal
