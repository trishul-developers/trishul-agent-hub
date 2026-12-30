"""Tests for the store connection and write discipline (H1.01)."""

import logging
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import trishul_agent_hub.store.db as db_module
from trishul_agent_hub.errors import NestedTransactionError, StoreClosedError
from trishul_agent_hub.store.db import Rx, Store, Tx

SCHEMA = "CREATE TABLE t (id INTEGER PRIMARY KEY, v INTEGER NOT NULL)"


@pytest.fixture
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "hub.db")
    with s.write() as tx:
        tx.execute(SCHEMA)
        tx.execute("INSERT INTO t (id, v) VALUES (1, 0)")
    return s


def _value(store: Store) -> int:
    with store.read() as rx:
        row = rx.fetchone("SELECT v FROM t WHERE id = 1")
    assert row is not None
    return int(row["v"])


def test_pragmas_write_connection(tmp_path: Path) -> None:
    with Store(tmp_path / "hub.db") as s, s.write() as tx:
        assert tx.fetchone("PRAGMA journal_mode")[0] == "wal"
        assert tx.fetchone("PRAGMA foreign_keys")[0] == 1
        assert tx.fetchone("PRAGMA busy_timeout")[0] == 5000
        assert tx.fetchone("PRAGMA synchronous")[0] == 1


def test_pragmas_read_connection(store: Store) -> None:
    with store.read() as rx:
        assert rx.fetchone("PRAGMA query_only")[0] == 1
        assert rx.fetchone("PRAGMA foreign_keys")[0] == 1
        assert rx.fetchone("PRAGMA busy_timeout")[0] == 5000


def test_write_commits(tmp_path: Path) -> None:
    path = tmp_path / "hub.db"
    s = Store(path)
    with s.write() as tx:
        tx.execute(SCHEMA)
        tx.executemany("INSERT INTO t (id, v) VALUES (?, ?)", [(1, 10), (2, 20)])
    with s.read() as rx:
        rows = rx.fetchall("SELECT id, v FROM t ORDER BY id")
    assert isinstance(rows[0], sqlite3.Row)
    assert [(r["id"], r["v"]) for r in rows] == [(1, 10), (2, 20)]
    with s.write() as tx:
        assert tx.execute("INSERT INTO t (id, v) VALUES (3, 30)") == 1
        assert tx.executemany("INSERT INTO t (id, v) VALUES (?, ?)", [(4, 1), (5, 1)]) == 2
        assert tx.execute("UPDATE t SET v = v + 1 WHERE id >= 3") == 3
        tx.execute("DELETE FROM t WHERE id >= 3")
    s.close()
    with Store(path) as again, again.read() as rx:
        assert rx.fetchone("SELECT COUNT(*) FROM t")[0] == 2


def test_write_rolls_back_on_exception(store: Store) -> None:
    boom = RuntimeError("boom")
    with pytest.raises(RuntimeError) as info, store.write() as tx:
        tx.execute("UPDATE t SET v = 99 WHERE id = 1")
        raise boom
    assert info.value is boom
    assert _value(store) == 0
    with store.write() as tx:
        tx.execute("UPDATE t SET v = 5 WHERE id = 1")
    assert _value(store) == 5


def test_write_rolls_back_on_base_exception(store: Store) -> None:
    with pytest.raises(KeyboardInterrupt), store.write() as tx:
        tx.execute("UPDATE t SET v = 99 WHERE id = 1")
        raise KeyboardInterrupt
    assert _value(store) == 0
    assert not store.in_write_transaction
    with store.write() as tx:
        tx.execute("UPDATE t SET v = 7 WHERE id = 1")
    assert _value(store) == 7


def test_nested_write_same_thread_raises(store: Store) -> None:
    outcome: list[str] = []

    def run() -> None:
        with store.write() as tx:
            tx.execute("UPDATE t SET v = 1 WHERE id = 1")
            try:
                with store.write():
                    outcome.append("entered")
            except NestedTransactionError:
                outcome.append("nested")
        outcome.append("done")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "nested write() deadlocked"
    assert outcome == ["nested", "done"]
    assert _value(store) == 1


def test_write_serialises_threads(store: Store) -> None:
    threads_n, per_thread = 4, 25
    holders = 0
    max_holders = 0
    guard = threading.Lock()
    errors: list[BaseException] = []

    def worker() -> None:
        nonlocal holders, max_holders
        try:
            for _ in range(per_thread):
                with store.write() as tx:
                    with guard:
                        holders += 1
                        max_holders = max(max_holders, holders)
                        assert store.in_write_transaction
                    row = tx.fetchone("SELECT v FROM t WHERE id = 1")
                    tx.execute("UPDATE t SET v = ? WHERE id = 1", (row["v"] + 1,))
                    with guard:
                        holders -= 1
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(threads_n)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + 5
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
        assert not t.is_alive(), "writer thread hung within 5s: lock not released?"
    assert not errors
    assert max_holders == 1
    assert _value(store) == threads_n * per_thread


def test_second_writer_waits_for_first(store: Store) -> None:
    entered = threading.Event()
    release = threading.Event()
    second_in = threading.Event()

    def first() -> None:
        with store.write():
            entered.set()
            release.wait(timeout=5)

    def second() -> None:
        with store.write():
            second_in.set()

    t1 = threading.Thread(target=first, daemon=True)
    t1.start()
    assert entered.wait(timeout=5)
    t2 = threading.Thread(target=second, daemon=True)
    t2.start()
    assert not second_in.wait(timeout=0.3)
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive(), "first writer hung"
    assert not t2.is_alive(), "second writer hung: lock not released?"
    assert second_in.is_set()


def test_read_is_snapshot(store: Store) -> None:
    with store.read() as rx:
        assert rx.fetchone("SELECT v FROM t WHERE id = 1")["v"] == 0

        def change() -> None:
            with store.write() as tx:
                tx.execute("UPDATE t SET v = 42 WHERE id = 1")

        t = threading.Thread(target=change)
        t.start()
        t.join(timeout=5)
        assert not t.is_alive()
        assert rx.fetchone("SELECT v FROM t WHERE id = 1")["v"] == 0
    assert _value(store) == 42


def test_read_connection_rejects_writes(store: Store) -> None:
    with store.read() as rx, pytest.raises(sqlite3.OperationalError):
        rx.execute("INSERT INTO t (id, v) VALUES (9, 9)")


def _public(cls: type) -> set[str]:
    return {n for n in dir(cls) if not n.startswith("_")}


def test_tx_rx_api_surface(store: Store) -> None:
    assert _public(Tx) == {"execute", "executemany", "fetchone", "fetchall"}
    assert _public(Rx) == {"execute", "fetchone", "fetchall"}
    assert not issubclass(Tx, Rx)
    assert not issubclass(Rx, Tx)
    with store.write() as tx, store.read() as rx:
        for handle in (tx, rx):
            for name in ("commit", "rollback", "cursor", "connection", "conn"):
                assert not hasattr(handle, name)
            public_values = [getattr(handle, n) for n in dir(handle) if not n.startswith("_")]
            assert not any(isinstance(v, sqlite3.Connection) for v in public_values)
        assert not isinstance(tx.execute("SELECT 1"), sqlite3.Cursor)
        assert not isinstance(rx.execute("SELECT 1"), sqlite3.Cursor)


def test_tx_unusable_after_block(store: Store) -> None:
    with store.write() as tx:
        pass
    with store.read() as rx:
        pass
    with pytest.raises(StoreClosedError):
        tx.execute("SELECT 1")
    with pytest.raises(StoreClosedError):
        tx.executemany("INSERT INTO t (id, v) VALUES (?, ?)", [(5, 5)])
    with pytest.raises(StoreClosedError):
        tx.fetchone("SELECT 1")
    with pytest.raises(StoreClosedError):
        tx.fetchall("SELECT 1")
    with pytest.raises(StoreClosedError):
        rx.execute("SELECT 1")
    with pytest.raises(StoreClosedError):
        rx.fetchone("SELECT 1")
    with pytest.raises(StoreClosedError):
        rx.fetchall("SELECT 1")


def test_foreign_keys_enforced(tmp_path: Path) -> None:
    with Store(tmp_path / "hub.db") as s:
        with s.write() as tx:
            tx.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
            tx.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES p(id))")
        with pytest.raises(sqlite3.IntegrityError), s.write() as tx:
            tx.execute("INSERT INTO c (id, p_id) VALUES (1, 404)")


def test_in_write_transaction_property(store: Store) -> None:
    assert store.in_write_transaction is False
    seen: list[bool] = []
    with store.write():
        assert store.in_write_transaction is True
        t = threading.Thread(target=lambda: seen.append(store.in_write_transaction))
        t.start()
        t.join(timeout=5)
    assert seen == [True]
    assert store.in_write_transaction is False
    with pytest.raises(ValueError), store.write():
        raise ValueError
    assert store.in_write_transaction is False


def test_slow_write_logs_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    now = [100.0]
    s = Store(tmp_path / "hub.db", monotonic=lambda: now[0])
    with caplog.at_level(logging.WARNING, logger="trishul_agent_hub.store"):
        with s.write() as tx:
            tx.execute(SCHEMA)
            now[0] += 0.5
        assert caplog.records == []
        with s.write() as tx:  # call site of the slow write
            tx.execute("INSERT INTO t (id, v) VALUES (1, 1)")
            now[0] += 2.5
    records = [r for r in caplog.records if r.name == "trishul_agent_hub.store"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "test_db.py:" in message
    assert "2.5" in message
    line = int(message.split("test_db.py:")[1].split()[0].rstrip(":,;)"))
    source = Path(__file__).read_text().splitlines()[line - 1]
    assert "call site of the slow write" in source
    with s.read() as rx:
        assert rx.fetchone("SELECT v FROM t WHERE id = 1")["v"] == 1


def test_write_holds_write_lock_immediately(store: Store, tmp_path: Path) -> None:
    other = sqlite3.connect(tmp_path / "hub.db", timeout=0, isolation_level=None)
    try:
        with store.write(), pytest.raises(sqlite3.OperationalError):
            other.execute("BEGIN IMMEDIATE")
    finally:
        other.close()


def test_slow_write_boundary(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    now = [0.0]
    s = Store(tmp_path / "hub.db", monotonic=lambda: now[0], slow_write_seconds=2.0)
    with caplog.at_level(logging.WARNING, logger="trishul_agent_hub.store"):
        with s.write():
            now[0] += 2.0
        assert caplog.records == []
        with s.write():
            now[0] += 2.001
    assert len(caplog.records) == 1


def test_close_inside_own_write_raises(store: Store) -> None:
    outcome: list[str] = []

    def run() -> None:
        with store.write() as tx:
            tx.execute("UPDATE t SET v = 3 WHERE id = 1")
            try:
                store.close()
            except NestedTransactionError:
                outcome.append("raised")
        outcome.append("done")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), "close() inside write() deadlocked"
    assert outcome == ["raised", "done"]
    assert _value(store) == 3


def test_close_from_other_thread_waits_for_write(store: Store) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    def writer() -> None:
        with store.write():
            entered.set()
            release.wait(timeout=5)

    def closer() -> None:
        store.close()
        closed.set()

    t1 = threading.Thread(target=writer, daemon=True)
    t1.start()
    assert entered.wait(timeout=5)
    t2 = threading.Thread(target=closer, daemon=True)
    t2.start()
    assert not closed.wait(timeout=0.3)
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive(), "writer hung"
    assert not t2.is_alive(), "close() hung: lock not released?"
    assert closed.is_set()


def _assert_store_usable(s: Store) -> None:
    """After a clock failure: flag clear, lock free from main and another thread."""
    assert s.in_write_transaction is False
    with s.write() as tx:
        tx.execute("INSERT INTO t (id, v) VALUES (100, 1)")
    done = threading.Event()

    def again() -> None:
        with s.write() as tx:
            tx.execute("INSERT INTO t (id, v) VALUES (101, 1)")
        done.set()

    t = threading.Thread(target=again, daemon=True)
    t.start()
    t.join(timeout=5)
    assert done.is_set(), "lock stranded after clock failure"
    with s.read() as rx:
        assert rx.fetchone("SELECT COUNT(*) FROM t WHERE id >= 100")[0] == 2


# call 1 = enter of write A, 2 = exit of A, 3 = enter of write B, 4 = exit of B
@pytest.mark.parametrize("failing_call", [1, 2, 3, 4])
def test_failing_clock_does_not_strand_lock(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, failing_call: int
) -> None:
    calls = [0]

    def monotonic() -> float:
        calls[0] += 1
        if calls[0] == failing_call:
            raise RuntimeError("clock broke")
        return float(calls[0])

    s = Store(tmp_path / "hub.db", monotonic=monotonic)
    with caplog.at_level(logging.WARNING, logger="trishul_agent_hub.store"):
        with s.write() as tx:
            tx.execute(SCHEMA)
        with s.write() as tx:
            tx.execute("INSERT INTO t (id, v) VALUES (1, 1)")
    assert any("clock failed" in r.getMessage() for r in caplog.records)
    with s.read() as rx:
        assert rx.fetchone("SELECT v FROM t WHERE id = 1")["v"] == 1
    _assert_store_usable(s)


@pytest.mark.parametrize("failing_call", [1, 2])
def test_keyboard_interrupt_from_clock_propagates_and_cleans_up(tmp_path: Path, failing_call: int) -> None:
    calls = [0]

    def monotonic() -> float:
        calls[0] += 1
        if calls[0] == failing_call:
            raise KeyboardInterrupt
        return float(calls[0])

    s = Store(tmp_path / "hub.db", monotonic=monotonic)
    # call 1: enter (transaction rolled back); call 2: exit (already committed)
    with pytest.raises(KeyboardInterrupt), s.write() as tx:
        tx.execute(SCHEMA)
    assert s.in_write_transaction is False
    with s.write() as tx:
        tx.execute(SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
    _assert_store_usable(s)


def test_failed_commit_rolls_back_and_releases(tmp_path: Path) -> None:
    with Store(tmp_path / "hub.db") as s:
        with s.write() as tx:
            tx.execute("CREATE TABLE p (id INTEGER PRIMARY KEY)")
            tx.execute("CREATE TABLE c (id INTEGER PRIMARY KEY, p_id INTEGER REFERENCES p(id))")
        with pytest.raises(sqlite3.IntegrityError), s.write() as tx:
            tx.execute("PRAGMA defer_foreign_keys=ON")
            tx.execute("INSERT INTO c (id, p_id) VALUES (1, 404)")
        assert s.in_write_transaction is False
        with s.write() as tx:
            tx.execute("INSERT INTO p (id) VALUES (1)")
        with s.read() as rx:
            assert rx.fetchone("SELECT COUNT(*) FROM c")[0] == 0
            assert rx.fetchone("SELECT COUNT(*) FROM p")[0] == 1


class _FailingBeginOnce:
    """Wraps the write connection; fails the first BEGIN IMMEDIATE."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn
        self.failed = False

    def execute(self, sql: str, *args: Any) -> Any:
        if sql == "BEGIN IMMEDIATE" and not self.failed:
            self.failed = True
            raise sqlite3.OperationalError("database is locked")
        return self._conn.execute(sql, *args)

    def close(self) -> None:
        self._conn.close()


def test_begin_immediate_failure_releases_lock(store: Store) -> None:
    wrapper = _FailingBeginOnce(store._write_conn)
    store._write_conn = wrapper  # type: ignore[assignment]
    with pytest.raises(sqlite3.OperationalError), store.write():
        pytest.fail("block must not run")
    assert store.in_write_transaction is False
    done = threading.Event()

    def again() -> None:
        with store.write() as tx:
            tx.execute("UPDATE t SET v = 8 WHERE id = 1")
        done.set()

    t = threading.Thread(target=again, daemon=True)
    t.start()
    t.join(timeout=5)
    assert done.is_set(), "lock stranded after failed BEGIN IMMEDIATE"
    assert _value(store) == 8


def test_read_after_close_raises(tmp_path: Path) -> None:
    s = Store(tmp_path / "hub.db")
    s.close()
    with pytest.raises(StoreClosedError), s.read():
        pass


def test_close_idempotent(tmp_path: Path) -> None:
    s = Store(tmp_path / "hub.db")
    s.close()
    s.close()
    with pytest.raises(StoreClosedError), s.write():
        pass


def test_windows_truncate_recovery_reopens_connection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    failed = MagicMock(spec=sqlite3.Connection)
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR_TRUNCATE  # type: ignore[attr-defined]
    failed.execute.side_effect = error
    real_open = db_module._open
    calls = 0

    def open_after_failure(path: Path) -> Any:
        nonlocal calls
        calls += 1
        return failed if calls == 1 else real_open(path)

    monkeypatch.setattr(db_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(db_module, "_open", open_after_failure)
    with Store(tmp_path / "recovery.db"):
        assert calls == 2
    failed.close.assert_called_once()


def test_windows_other_io_error_is_not_retried(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    failed = MagicMock(spec=sqlite3.Connection)
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR  # type: ignore[attr-defined]
    failed.execute.side_effect = error
    monkeypatch.setattr(db_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(db_module, "_open", lambda path: failed)
    with pytest.raises(sqlite3.OperationalError) as caught:
        Store(tmp_path / "recovery.db")
    assert caught.value is error
    failed.close.assert_called_once()


def test_windows_truncate_recovery_has_deadline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    failed = MagicMock(spec=sqlite3.Connection)
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR_TRUNCATE  # type: ignore[attr-defined]
    failed.execute.side_effect = error
    times = iter([0.0, 3.0])
    monkeypatch.setattr(db_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(
        db_module, "time", SimpleNamespace(monotonic=lambda: next(times), sleep=lambda _: None)
    )
    monkeypatch.setattr(db_module, "_open", lambda path: failed)
    with pytest.raises(sqlite3.OperationalError) as caught:
        Store(tmp_path / "recovery.db")
    assert caught.value is error
    failed.close.assert_called_once()
