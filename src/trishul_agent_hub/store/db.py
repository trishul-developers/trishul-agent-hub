"""Connection handling and write discipline for the SQLite store (H1.01).

One write connection (guarded by a lock, ``BEGIN IMMEDIATE`` per transaction) and a
fresh read-only connection per ``read()`` call. Callers only ever see ``Tx`` / ``Rx``
handles, which expose a narrow query API and stop working when their block ends.
"""

import contextlib
import logging
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from trishul_agent_hub.errors import NestedTransactionError, StoreClosedError

_log = logging.getLogger("trishul_agent_hub.store")

_Params = Sequence[Any] | dict[str, Any]


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _common_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")


class Rx:
    """Read handle: valid only inside its ``Store.read()`` block."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn: sqlite3.Connection | None = conn

    def _live(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreClosedError("read handle used after its block ended")
        return self._conn

    def _close(self) -> None:
        self._conn = None

    def execute(self, sql: str, params: _Params = ()) -> int:
        """Execute one statement; return the affected row count.

        Statement text that controls transactions or ``query_only`` is outside the
        contract and unsupported.
        """
        return self._live().execute(sql, params).rowcount

    def fetchone(self, sql: str, params: _Params = ()) -> sqlite3.Row | None:
        """Return the first row of a query, or None."""
        row: sqlite3.Row | None = self._live().execute(sql, params).fetchone()
        return row

    def fetchall(self, sql: str, params: _Params = ()) -> list[sqlite3.Row]:
        """Return all rows of a query."""
        rows: list[sqlite3.Row] = self._live().execute(sql, params).fetchall()
        return rows


class Tx:
    """Write handle: valid only inside its ``Store.write()`` block."""

    __slots__ = ("_conn",)

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn: sqlite3.Connection | None = conn

    def _live(self) -> sqlite3.Connection:
        if self._conn is None:
            raise StoreClosedError("write handle used after its block ended")
        return self._conn

    def _close(self) -> None:
        self._conn = None

    def execute(self, sql: str, params: _Params = ()) -> int:
        """Execute one statement; return the affected row count.

        Statement text that controls transactions or ``query_only`` is outside the
        contract and unsupported.
        """
        return self._live().execute(sql, params).rowcount

    def executemany(self, sql: str, seq: Iterable[_Params]) -> int:
        """Execute one statement for each parameter set; return the affected row count.

        Statement text that controls transactions or ``query_only`` is outside the
        contract and unsupported.
        """
        return self._live().executemany(sql, seq).rowcount

    def fetchone(self, sql: str, params: _Params = ()) -> sqlite3.Row | None:
        """Return the first row of a query, or None."""
        row: sqlite3.Row | None = self._live().execute(sql, params).fetchone()
        return row

    def fetchall(self, sql: str, params: _Params = ()) -> list[sqlite3.Row]:
        """Return all rows of a query."""
        rows: list[sqlite3.Row] = self._live().execute(sql, params).fetchall()
        return rows


class _WriteContext:
    def __init__(self, store: Store, call_site: str) -> None:
        self._store = store
        self._call_site = call_site
        self._tx: Tx | None = None
        self._started: float | None = None

    def __enter__(self) -> Tx:
        store = self._store
        conn = store._write_conn
        if conn is None:
            raise StoreClosedError("store is closed")
        if store._owner == threading.get_ident():
            raise NestedTransactionError("write() called inside a write transaction")
        store._lock.acquire()
        # Nothing that can raise may run between acquire() and the try below, and
        # nothing after it may raise before the state is published.
        began = False
        try:
            if store._write_conn is None:
                raise StoreClosedError("store is closed")
            conn.execute("BEGIN IMMEDIATE")
            began = True
            self._started = self._now()
        except BaseException:
            if began:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            store._lock.release()
            raise
        store._owner = threading.get_ident()
        store._in_tx = True
        self._tx = Tx(conn)
        return self._tx

    def _now(self) -> float | None:
        # Failing-clock policy (both call sites): the slow-write guard is advisory, so an
        # Exception from the injected clock is logged and swallowed, the write proceeds
        # untimed, and the lock/flag state is never affected. BaseException propagates.
        try:
            return self._store._monotonic()
        except Exception:
            _log.warning("slow-write guard skipped: clock failed at %s", self._call_site)
            return None

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        store = self._store
        tx = self._tx
        assert tx is not None
        conn = tx._live()
        committed = False
        try:
            try:
                conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
                committed = exc_type is None
            except BaseException:
                if exc_type is None:
                    conn.execute("ROLLBACK")
                raise
        finally:
            tx._close()
            store._in_tx = False
            store._owner = None
            store._lock.release()
            self._log_if_slow()
            if committed:
                store._notify_commit()

    def _log_if_slow(self) -> None:
        # Runs after the lock is released so a failing injected clock cannot strand it.
        store = self._store
        ended = self._now()
        if ended is None or self._started is None:
            return
        duration = ended - self._started
        if duration > store._slow_write_seconds:
            _log.warning(
                "slow write transaction: %.3fs (limit %.3fs) opened at %s",
                duration,
                store._slow_write_seconds,
                self._call_site,
            )


class _ReadContext:
    def __init__(self, store: Store) -> None:
        self._store = store
        self._conn: sqlite3.Connection | None = None
        self._rx: Rx | None = None

    def __enter__(self) -> Rx:
        if self._store._write_conn is None:
            raise StoreClosedError("store is closed")
        conn = _open(self._store._path)
        try:
            _common_pragmas(conn)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._rx = Rx(conn)
        return self._rx

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._conn is not None
        assert self._rx is not None
        self._rx._close()
        try:
            self._conn.execute("ROLLBACK")
        finally:
            self._conn.close()


class Store:
    """SQLite store with one serialised write connection and per-call read connections."""

    @property
    def path(self) -> Path:
        """The database file."""
        return self._path

    def __init__(
        self,
        path: Path,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        slow_write_seconds: float = 2.0,
    ) -> None:
        self._path = path
        self._monotonic = monotonic
        self._slow_write_seconds = slow_write_seconds
        self._lock = threading.Lock()
        self._owner: int | None = None
        self._in_tx = False
        # Windows recovery can report a transient truncate I/O error immediately
        # after a writer exits; reopening later can succeed without modifying files.
        # Retry only that specific error, with a fresh connection and a deadline.
        deadline = time.monotonic() + 2.0
        while True:
            conn = _open(path)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                _common_pragmas(conn)
            except BaseException as exc:
                conn.close()
                if (
                    sys.platform != "win32"
                    or not isinstance(exc, sqlite3.OperationalError)
                    or getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_IOERR_TRUNCATE
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.05)
            else:
                break
        self._write_conn: sqlite3.Connection | None = conn
        self._commit_listeners: list[Callable[[], None]] = []

    def add_commit_listener(self, listener: Callable[[], None]) -> None:
        """Call ``listener`` after every committed write transaction, outside the write lock.

        A listener must be quick and must not raise (an exception is logged and swallowed); it is
        how an in-process waiter learns that something may have changed (messenger.md section 8).
        """
        self._commit_listeners.append(listener)

    def _notify_commit(self) -> None:
        for listener in tuple(self._commit_listeners):
            try:
                listener()
            except Exception:
                _log.warning("commit listener failed", exc_info=True)

    @property
    def in_write_transaction(self) -> bool:
        """True from ``BEGIN IMMEDIATE`` until after ``COMMIT``/``ROLLBACK`` (any thread)."""
        return self._in_tx

    def write(self) -> _WriteContext:
        """Open the single write transaction; use as ``with store.write() as tx``."""
        frame = sys._getframe(1)
        return _WriteContext(self, f"{frame.f_code.co_filename}:{frame.f_lineno}")

    def read(self) -> _ReadContext:
        """Open a read-only snapshot; use as ``with store.read() as rx``."""
        return _ReadContext(self)

    def close(self) -> None:
        """Close the write connection; safe to call more than once.

        Raises NestedTransactionError when called inside this thread's write block.
        """
        if self._owner == threading.get_ident():
            raise NestedTransactionError("close() called inside a write transaction")
        with self._lock:
            conn, self._write_conn = self._write_conn, None
        if conn is not None:
            conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()
