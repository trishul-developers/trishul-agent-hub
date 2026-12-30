"""Tests for idle wake foundation (Requirement R2): signals, registry, and service."""

import asyncio
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trishul_agent_hub.clock import FakeClock, format_ts
from trishul_agent_hub.ids import IdFactory, parse_uuid7_ms
from trishul_agent_hub.messaging.inbox_wait import InboxSignal
from trishul_agent_hub.messaging.wake import (
    IdleWakeService,
    WakeChannel,
    WakeReason,
    WakeRegistry,
    WakeResult,
    WakeSignal,
)
from trishul_agent_hub.store.db import Store
from trishul_agent_hub.store.migrate import migrate

START = datetime(2026, 11, 7, 10, 0, 0, tzinfo=UTC)


def test_wake_signal_immutability_and_serialization() -> None:
    """WakeSignal is frozen/immutable and serializes correctly to dict."""
    signal = WakeSignal(
        signal_id="sig-001",
        recipient_node="node-alpha",
        recipient_address="project-1/worker-a",
        reason=WakeReason.NEW_DELIVERY,
        pending_count=3,
        created_at="2026-11-07T10:00:00.000Z",
        delivery_id="del-123",
        message_id="msg-456",
        metadata={"priority": "urgent", "correlation_id": "thread-9"},
    )

    assert signal.signal_id == "sig-001"
    assert signal.recipient_node == "node-alpha"
    assert signal.recipient_address == "project-1/worker-a"
    assert signal.reason == WakeReason.NEW_DELIVERY
    assert signal.pending_count == 3
    assert signal.created_at == "2026-11-07T10:00:00.000Z"
    assert signal.delivery_id == "del-123"
    assert signal.message_id == "msg-456"
    assert signal.metadata == {"priority": "urgent", "correlation_id": "thread-9"}

    # Immutability check
    with pytest.raises(FrozenInstanceError):
        setattr(signal, "pending_count", 5)  # noqa: B010

    # Serialization check
    data = signal.to_dict()
    assert data == {
        "signal_id": "sig-001",
        "recipient_node": "node-alpha",
        "recipient_address": "project-1/worker-a",
        "reason": "new_delivery",
        "pending_count": 3,
        "created_at": "2026-11-07T10:00:00.000Z",
        "delivery_id": "del-123",
        "message_id": "msg-456",
        "metadata": {"priority": "urgent", "correlation_id": "thread-9"},
    }

    # Dict copy isolation: modifying returned dict does not mutate signal
    data["metadata"]["tampered"] = True
    assert "tampered" not in signal.metadata


def test_wake_signal_uses_injected_clock_and_ids() -> None:
    """Hard Rule 8: IdleWakeService uses injected Clock and IdFactory."""
    clock = FakeClock(START, timedelta(0))
    ids = IdFactory(clock)
    inbox = InboxSignal()
    registry = WakeRegistry()
    service = IdleWakeService(clock, ids, inbox, registry)

    signal = service.evaluate_and_wake(
        recipient_node="node-beta",
        recipient_address="project-1/beta",
        pending_count=2,
        reason=WakeReason.NEW_DELIVERY,
    )

    assert signal is not None
    assert signal.created_at == format_ts(START)

    # Validate that signal_id is a valid UUIDv7 generated using the injected clock
    ms = parse_uuid7_ms(signal.signal_id)
    expected_ms = int(START.timestamp() * 1000)
    assert ms == expected_ms


def test_wake_registry_add_remove_and_node_filtering() -> None:
    """WakeRegistry routes signals by target node and supports dynamic unregistration."""
    registry = WakeRegistry()
    wildcard_received: list[WakeSignal] = []
    node1_received: list[WakeSignal] = []

    def wildcard_hook(signal: WakeSignal) -> WakeResult:
        wildcard_received.append(signal)
        return WakeResult(
            signal_id=signal.signal_id,
            channel=WakeChannel.COMMAND,
            success=True,
            at=signal.created_at,
        )

    def node1_hook(signal: WakeSignal) -> WakeResult:
        node1_received.append(signal)
        return WakeResult(
            signal_id=signal.signal_id,
            channel="codex_daemon",
            success=True,
            at=signal.created_at,
            details={"thread": "codex-th-1"},
        )

    # Register hooks
    registry.register("reg-wild", WakeChannel.COMMAND, wildcard_hook, node_id=None)
    registry.register("reg-node1", "codex_daemon", node1_hook, node_id="node-1")

    # Dispatch to node-2: only wildcard hook fires
    sig_node2 = WakeSignal(
        signal_id="sig-2",
        recipient_node="node-2",
        recipient_address="proj/node-2",
        reason=WakeReason.NEW_DELIVERY,
        pending_count=1,
        created_at="2026-11-07T10:00:00.000Z",
    )
    res2 = registry.dispatch(sig_node2)
    assert len(res2) == 1
    assert res2[0].channel == "command"
    assert len(wildcard_received) == 1
    assert len(node1_received) == 0

    # Dispatch to node-1: both wildcard and node1 hooks fire
    sig_node1 = WakeSignal(
        signal_id="sig-1",
        recipient_node="node-1",
        recipient_address="proj/node-1",
        reason=WakeReason.NEW_DELIVERY,
        pending_count=2,
        created_at="2026-11-07T10:00:00.000Z",
    )
    res1 = registry.dispatch(sig_node1)
    assert len(res1) == 2
    assert {r.channel for r in res1} == {"command", "codex_daemon"}
    assert len(wildcard_received) == 2
    assert len(node1_received) == 1

    # Unregister wildcard hook
    assert registry.unregister("reg-wild") is True
    assert registry.unregister("reg-wild") is False  # Already removed

    # Dispatch to node-1 again: only node1 hook fires
    res1_again = registry.dispatch(sig_node1)
    assert len(res1_again) == 1
    assert res1_again[0].channel == "codex_daemon"
    assert len(wildcard_received) == 2
    assert len(node1_received) == 2


def test_idle_wake_service_skips_active_waiter() -> None:
    """IdleWakeService does not wake nodes that are actively blocked in inbox_wait."""
    clock = FakeClock(START, timedelta(milliseconds=1))
    ids = IdFactory(clock)
    inbox = InboxSignal()
    registry = WakeRegistry()
    dispatches: list[WakeSignal] = []

    registry.register("spy", WakeChannel.IN_PROCESS, lambda sig: dispatches.append(sig))
    service = IdleWakeService(clock, ids, inbox, registry)

    # Case 1: Node is actively waiting in inbox_wait
    async def scenario() -> None:
        async def mock_wait() -> None:
            await inbox.wait_for_mail("active-node", lambda: 0, timeout_seconds=1.0, recheck_seconds=0.1)

        waiter_task = asyncio.create_task(mock_wait())
        await asyncio.sleep(0.05)  # Let waiter enter wait_for_mail

        assert inbox.is_waiting("active-node") is True
        result = service.evaluate_and_wake(
            recipient_node="active-node",
            recipient_address="p/active",
            pending_count=3,
        )
        assert result is None
        assert len(dispatches) == 0

        # Wake waiter up to clean up task
        inbox.notify()
        await waiter_task

    asyncio.run(scenario())

    # Case 2: Pending count is zero or negative -> no wake
    assert service.evaluate_and_wake("idle-node", "p/idle", pending_count=0) is None
    assert service.evaluate_and_wake("idle-node", "p/idle", pending_count=-1) is None
    assert len(dispatches) == 0


def test_idle_wake_service_wakes_idle_node() -> None:
    """IdleWakeService dispatches wake signal when node is not active and has pending mail."""
    clock = FakeClock(START, timedelta(milliseconds=1))
    ids = IdFactory(clock)
    inbox = InboxSignal()
    registry = WakeRegistry()
    received_signals: list[WakeSignal] = []

    def hook(signal: WakeSignal) -> WakeResult:
        received_signals.append(signal)
        return WakeResult(
            signal_id=signal.signal_id,
            channel=WakeChannel.IN_PROCESS,
            success=True,
            at=signal.created_at,
            details={"woken": True},
        )

    registry.register("hook-1", WakeChannel.IN_PROCESS, hook)
    service = IdleWakeService(clock, ids, inbox, registry)

    signal = service.evaluate_and_wake(
        recipient_node="idle-worker",
        recipient_address="project-1/worker-1",
        pending_count=4,
        reason=WakeReason.NEW_DELIVERY,
        delivery_id="del-999",
        message_id="msg-888",
        metadata={"run_kind": "interactive"},
    )

    assert signal is not None
    assert signal.recipient_node == "idle-worker"
    assert signal.recipient_address == "project-1/worker-1"
    assert signal.pending_count == 4
    assert signal.reason == WakeReason.NEW_DELIVERY
    assert signal.delivery_id == "del-999"
    assert signal.message_id == "msg-888"
    assert signal.metadata == {"run_kind": "interactive"}
    assert len(received_signals) == 1
    assert received_signals[0] == signal


def test_wake_hook_exception_isolation() -> None:
    """Exceptions thrown by a wake hook are isolated and do not prevent other hooks from running."""
    registry = WakeRegistry()
    healthy_ran = False

    def crashing_hook(signal: WakeSignal) -> WakeResult:
        raise RuntimeError("network failure during wake trigger")

    def healthy_hook(signal: WakeSignal) -> WakeResult:
        nonlocal healthy_ran
        healthy_ran = True
        return WakeResult(
            signal_id=signal.signal_id,
            channel=WakeChannel.COMMAND,
            success=True,
            at=signal.created_at,
            details={"status": "ok"},
        )

    registry.register("crash", WakeChannel.CUSTOM, crashing_hook)
    registry.register("healthy", WakeChannel.COMMAND, healthy_hook)

    sig = WakeSignal(
        signal_id="sig-err-test",
        recipient_node="node-x",
        recipient_address="p/x",
        reason=WakeReason.MANUAL_TRIGGER,
        pending_count=1,
        created_at="2026-11-07T10:00:00.000Z",
    )

    results = registry.dispatch(sig)
    assert healthy_ran is True
    assert len(results) == 2

    # Verify failure result was captured cleanly
    crash_res = next(r for r in results if r.channel == "custom")
    assert crash_res.success is False
    assert "network failure during wake trigger" in crash_res.details.get("error", "")

    # Verify healthy result succeeded
    healthy_res = next(r for r in results if r.channel == "command")
    assert healthy_res.success is True
    assert healthy_res.details == {"status": "ok"}


def test_wake_dispatch_never_holds_write_lock(tmp_path: Path) -> None:
    """Hard Rule 2: Wake hooks execute strictly outside database write transactions."""
    clock = FakeClock(START, timedelta(milliseconds=1))
    ids = IdFactory(clock)
    store = Store(tmp_path / "hub.db")
    try:
        migrate(store, ids, clock)
        inbox = InboxSignal()
        registry = WakeRegistry()
        service = IdleWakeService(clock, ids, inbox, registry)

        transaction_states: list[bool] = []

        def lock_inspecting_hook(signal: WakeSignal) -> WakeResult:
            # Check store's write transaction state during hook execution
            transaction_states.append(store.in_write_transaction)
            # Verify we can perform a normal read snapshot without deadlock
            with store.read() as rx:
                row = rx.fetchone("SELECT COUNT(*) AS c FROM nodes")
                assert row is not None
            return WakeResult(
                signal_id=signal.signal_id,
                channel=WakeChannel.IN_PROCESS,
                success=True,
                at=signal.created_at,
                details={"nodes_count": row["c"]},
            )

        registry.register("lock-checker", WakeChannel.IN_PROCESS, lock_inspecting_hook)

        # Trigger wake after a committed write transaction
        with store.write() as tx:
            tx.execute("UPDATE nodes SET role = role WHERE 0")

        # Now outside the write lock, evaluate_and_wake is called (as in post-commit listener)
        signal = service.evaluate_and_wake("node-z", "p/z", pending_count=1)
        assert signal is not None
        assert transaction_states == [False]
    finally:
        store.close()
