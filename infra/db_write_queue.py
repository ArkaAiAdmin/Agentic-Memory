"""SQLite Single-Writer thread queue for Agentic Memory.

Channels all mutating SQL queries (INSERT, UPDATE, DELETE) and transactional
write operations to a single background worker thread to completely eliminate
lock contention and database locks in concurrent multithreaded workflows.
"""

from __future__ import annotations

import concurrent.futures
import itertools
import logging
import os
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Optional, Union, cast

logger = logging.getLogger(__name__)

_MAX_PATH_CONNS = 32
_COL_MAP_CACHE_MAX = 256
_COL_MAP_CACHE: OrderedDict[tuple[str, ...], dict[str, int]] = OrderedDict()
_COL_MAP_LOCK = threading.Lock()

_RESP_TIMEOUT_SENTINEL = object()
_resp_timeout_cache: tuple[Any, Optional[float]] = (_RESP_TIMEOUT_SENTINEL, None)

_get_include_global_fn: Optional[Callable[[], bool]] = None
_set_include_global_fn: Optional[Callable[[bool], None]] = None


def _get_include_global_helpers() -> tuple[Callable[[], bool], Callable[[bool], None]]:
    """Lazily resolve and cache ``infra.db`` include_global accessors once."""
    global _get_include_global_fn, _set_include_global_fn
    if _get_include_global_fn is None or _set_include_global_fn is None:
        from infra.db import get_include_global, set_include_global

        _get_include_global_fn = get_include_global
        _set_include_global_fn = set_include_global
    return _get_include_global_fn, _set_include_global_fn


def _get_resp_timeout(default: float = 30.0) -> float:
    """Return parsed ``MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S``, caching float conversion.

    Compares the raw environment variable string on every call so test
    ``monkeypatch.setenv`` / ``os.environ`` mutations take effect immediately
    while avoiding repeated ``float()`` parsing on the hot path.
    """
    global _resp_timeout_cache
    raw = os.environ.get("MEMORY_WRITE_QUEUE_RESP_TIMEOUT_S")
    cached_raw, parsed = _resp_timeout_cache
    if raw == cached_raw:
        return default if parsed is None else parsed
    if raw is None:
        _resp_timeout_cache = (None, None)
        return default
    parsed = float(raw)
    _resp_timeout_cache = (raw, parsed)
    return parsed


def _get_col_map(cols: tuple[str, ...]) -> dict[str, int]:
    """Return a cached lowercase column-name -> index mapping (bounded LRU)."""
    with _COL_MAP_LOCK:
        cached = _COL_MAP_CACHE.get(cols)
        if cached is not None:
            _COL_MAP_CACHE.move_to_end(cols)
            return cached
        col_map: dict[str, int] = {}
        for i, name in enumerate(cols):
            col_map.setdefault(name.lower(), i)
        if len(_COL_MAP_CACHE) >= _COL_MAP_CACHE_MAX:
            _COL_MAP_CACHE.popitem(last=False)
        _COL_MAP_CACHE[cols] = col_map
        return col_map


def _begin_immediate_with_retry(conn: sqlite3.Connection) -> None:
    """Execute ``BEGIN IMMEDIATE`` with bounded backoff on transient lock errors."""
    for _retry in range(5):
        try:
            conn.execute("BEGIN IMMEDIATE")
            return
        except sqlite3.OperationalError as _oe:
            if "locked" in str(_oe).lower() and _retry < 4:
                time.sleep(0.05 * (2 ** _retry))
            else:
                raise


def _skip_sql_ws_and_comments(sql: str, pos: int, *, skip_semicolons: bool = False) -> int:
    """Advance past SQL whitespace, ``--`` / ``/* ... */`` comments, and optionally ``;``."""
    n = len(sql)
    while pos < n:
        ch = sql[pos]
        if ch.isspace() or (skip_semicolons and ch == ";"):
            pos += 1
        elif sql.startswith("--", pos):
            nl = sql.find("\n", pos + 2)
            pos = n if nl == -1 else nl + 1
        elif sql.startswith("/*", pos):
            end = sql.find("*/", pos + 2)
            pos = n if end == -1 else end + 2
        else:
            break
    return pos


def _scan_sql_token_end(sql: str, start: int) -> int:
    """Return the exclusive end index of the SQL token starting at ``start``."""
    n = len(sql)
    end = start
    while end < n and not sql[end].isspace() and sql[end] not in ("(", ";"):
        if sql[end] == "-" and end + 1 < n and sql[end + 1] == "-":
            break
        if sql[end] == "/" and end + 1 < n and sql[end + 1] == "*":
            break
        end += 1
    return end


def _leading_sql_keyword(sql: str) -> str:
    """Return the uppercased first SQL keyword, skipping whitespace, comments, and leading ';'."""
    start = _skip_sql_ws_and_comments(sql, 0, skip_semicolons=True)
    if start >= len(sql):
        return ""
    return sql[start : _scan_sql_token_end(sql, start)].upper()


def _is_rollback_to_savepoint(sql: str) -> bool:
    """Return True for ``ROLLBACK [TRANSACTION] TO [SAVEPOINT] <name>``."""
    n = len(sql)
    pos = _skip_sql_ws_and_comments(sql, 0, skip_semicolons=True)
    tokens: list[str] = []
    while pos < n and len(tokens) < 4:
        if sql[pos] == ";":
            break
        end = _scan_sql_token_end(sql, pos)
        if end == pos:
            break
        tokens.append(sql[pos:end].upper())
        pos = _skip_sql_ws_and_comments(sql, end)
    if len(tokens) < 3 or tokens[0] != "ROLLBACK":
        return False
    if tokens[1] == "TO":
        return True
    return tokens[1] == "TRANSACTION" and len(tokens) >= 4 and tokens[2] == "TO"


_NON_TXN_START_KEYWORDS = frozenset({"PRAGMA", "COMMIT", "END", "ROLLBACK", "RELEASE"})
_TXN_END_KEYWORDS = frozenset({"COMMIT", "END", "ROLLBACK"})
_SCHEMA_DDL_KEYWORDS = frozenset(
    {"CREATE", "ALTER", "DROP", "VACUUM", "ATTACH", "DETACH", "REINDEX", "ANALYZE"}
)


class _DummyCursor:
    """Lightweight cursor shim for custom row_factory callables (avoids :memory: DB)."""

    __slots__ = ("description",)

    def __init__(self, description: Optional[tuple]) -> None:
        self.description = description


class _FastRow:
    """sqlite3.Row-compatible row wrapper avoiding :memory: SQLite DB creation (P-013)."""

    __slots__ = ("_cols", "_col_map", "_values")

    def __init__(
        self,
        cols: tuple[str, ...],
        col_map: dict[str, int],
        values: tuple[Any, ...],
    ) -> None:
        self._cols = cols
        self._col_map = col_map
        self._values = values

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str):
            idx = self._col_map.get(key.lower())
            if idx is None:
                raise IndexError(f"No item with that key: {key}")
            return self._values[idx]
        return self._values[key]

    def keys(self) -> list[str]:
        return list(self._cols)

    def __iter__(self) -> Any:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __hash__(self) -> int:
        return hash((self._cols, self._values))

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _FastRow):
            return self._cols == other._cols and self._values == other._values
        return NotImplemented

    def __repr__(self) -> str:
        return repr(dict(zip(self._cols, self._values)))


class ProxyCursor:
    description: Optional[tuple]
    _data: list
    lastrowid: Optional[int]
    rowcount: Optional[int]
    _idx: int

    def __init__(
        self,
        description: Optional[tuple],
        fetchall_data: list,
        lastrowid: Optional[int],
        rowcount: Optional[int],
    ) -> None:
        self.description = description
        self._data = fetchall_data
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self._idx = 0

    def fetchone(self) -> Optional[tuple]:
        if self._idx < len(self._data):
            r = self._data[self._idx]
            self._idx += 1
            return r  # type: ignore[no-any-return]
        return None

    def fetchall(self) -> list:
        r = self._data[self._idx :]
        self._idx = len(self._data)
        return r

    def close(self) -> None:
        pass

    def __iter__(self) -> ProxyCursor:
        return self

    def __next__(self) -> tuple:
        r = self.fetchone()
        if r is None:
            raise StopIteration
        return r


class ProxyCursorObject:
    connection: ProxyConnection
    description: Optional[tuple]
    lastrowid: Optional[int]
    rowcount: Optional[int]
    _data: list
    _idx: int

    def __init__(self, connection: ProxyConnection) -> None:
        self.connection = connection
        self.description = None
        self.lastrowid = None
        self.rowcount = -1
        self._data = []
        self._idx = 0

    def execute(self, sql: str, params: Any = ()) -> ProxyCursorObject:
        cursor = self.connection.execute(sql, params)
        self.description = cursor.description
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount
        self._data = cursor._data
        self._idx = 0
        return self

    def executemany(self, sql: str, params_seq: Any) -> ProxyCursorObject:
        cursor = self.connection.executemany(sql, params_seq)
        self.description = cursor.description
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount
        self._data = []
        self._idx = 0
        return self

    def fetchone(self) -> Optional[tuple]:
        if self._idx < len(self._data):
            r = self._data[self._idx]
            self._idx += 1
            return r  # type: ignore[no-any-return]
        return None

    def fetchall(self) -> list:
        r = self._data[self._idx :]
        self._idx = len(self._data)
        return r

    def close(self) -> None:
        pass

    def __iter__(self) -> ProxyCursorObject:
        return self

    def __next__(self) -> tuple:
        r = self.fetchone()
        if r is None:
            raise StopIteration
        return r


class ProxyConnection:
    def __init__(
        self,
        cmd_queue: queue.Queue,
        resp_queue: queue.Queue,
        session_id: Optional[int] = None,
        initial_schema_version: Optional[int] = None,
        _txn_schema_version_cell: Optional[list[Optional[int]]] = None,
    ) -> None:
        self._cmd_queue = cmd_queue
        self._resp_queue = resp_queue
        self._session_id = session_id
        self.row_factory: Optional[Any] = None
        self._closed = False
        self._in_txn = False
        self._initial_schema_version = initial_schema_version
        self._txn_schema_version_cell = _txn_schema_version_cell

    def cursor(self) -> ProxyCursorObject:
        return ProxyCursorObject(self)

    @property
    def in_transaction(self) -> bool:
        return self._in_txn

    def _check_dead(self) -> None:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed connection.")
        if self._session_id is not None and self._session_id in sqlite_write_queue._dead_sessions:
            raise sqlite3.OperationalError("write session timed out; transaction rolled back")

    @staticmethod
    def _caller_include_global() -> bool:
        get_ig, _ = _get_include_global_helpers()
        return get_ig()

    def _wrap_rows(
        self,
        description: Optional[tuple],
        fetchall_data: list,
    ) -> list:
        if self.row_factory and fetchall_data:
            if self.row_factory is sqlite3.Row and description:
                cols = tuple(d[0] for d in description)
                col_map = _get_col_map(cols)
                return [_FastRow(cols, col_map, tuple(r)) for r in fetchall_data]
            dummy = _DummyCursor(description)
            return [self.row_factory(dummy, r) for r in fetchall_data]
        return fetchall_data

    def _recv_resp(self, timeout: float) -> tuple[str, Any]:
        try:
            msg = self._resp_queue.get(timeout=timeout)
        except queue.Empty:
            raise sqlite3.OperationalError("Write queue response timeout")
        if isinstance(msg, tuple) and len(msg) == 3:
            status, res, in_txn = msg
            self._in_txn = bool(in_txn)
        else:
            status, res = msg
        return status, res

    def execute(self, sql: str, params: Any = ()) -> ProxyCursor:
        self._check_dead()
        self._initial_schema_version = None
        lead_kw = _leading_sql_keyword(sql)
        if lead_kw == "BEGIN":
            self._in_txn = True
            return ProxyCursor(None, [], None, None)
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("execute", (sql, params), self._caller_include_global(), caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res
        if lead_kw in _TXN_END_KEYWORDS and not _is_rollback_to_savepoint(sql):
            if res is None:
                self._in_txn = False
        lastrowid, rowcount, fetchall_data, description = res
        fetchall_data = self._wrap_rows(description, fetchall_data)
        return ProxyCursor(description, fetchall_data, lastrowid, rowcount)

    def execute_batch(self, statements: Any) -> list[ProxyCursor]:
        """Execute multiple statements in a single write-queue IPC round-trip.

        Each element may be a SQL string or a ``(sql, params)`` 2-tuple.
        Returns one ``ProxyCursor`` per statement with ``lastrowid``,
        ``rowcount``, ``description``, and any fetched rows.

        Transaction & error semantics:
        - If the session is not in a transaction when the batch starts and a
          statement fails mid-batch, any transaction auto-started by the batch
          is rolled back before propagating the error.
        - If the session is already inside an outer transaction or savepoint,
          the outer transaction is preserved on error so the caller can issue
          ``ROLLBACK TO SAVEPOINT`` or ``rollback()``.
        """
        self._check_dead()
        normalized: list[tuple[str, Any]] = []
        for stmt in statements:
            if isinstance(stmt, str):
                normalized.append((stmt, ()))
            else:
                sql, params = stmt
                normalized.append((sql, params))
        if not normalized:
            return []
        self._initial_schema_version = None
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("execute_batch", normalized, self._caller_include_global(), caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res
        cursors: list[ProxyCursor] = []
        for lastrowid, rowcount, fetchall_data, description in res:
            cursors.append(
                ProxyCursor(
                    description,
                    self._wrap_rows(description, fetchall_data),
                    lastrowid,
                    rowcount,
                )
            )
        return cursors

    def executemany(self, sql: str, params_seq: Any) -> ProxyCursor:
        self._check_dead()
        self._initial_schema_version = None
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("executemany", (sql, list(params_seq)), self._caller_include_global(), caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res
        lastrowid, rowcount, _, description = res
        return ProxyCursor(description, [], lastrowid, rowcount)

    def executescript(self, sql_script: str) -> ProxyConnection:
        """Execute a raw SQL script over the write queue.

        NOTE (H21): executescript() in SQLite implicitly issues COMMIT before
        executing script statements. Take care when calling on an active session.
        """
        self._check_dead()
        self._initial_schema_version = None
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("executescript", sql_script, self._caller_include_global(), caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res
        return self

    def create_function(
        self,
        name: str,
        num_params: int,
        func: Optional[Callable[..., Any]],
        *,
        deterministic: bool = False,
    ) -> None:
        self._check_dead()
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("create_function", (name, num_params, func, deterministic), False, caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res

    def commit(self) -> None:
        if self._closed:
            return
        self._check_dead()
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("commit", None, False, caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res

    def rollback(self) -> None:
        if self._closed:
            return
        self._check_dead()
        caller_tid = threading.get_ident()
        self._cmd_queue.put(("rollback", None, False, caller_tid))
        timeout = _get_resp_timeout(30.0)
        status, res = self._recv_resp(timeout)
        if status == "error":
            raise res

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._in_txn = False
        self._initial_schema_version = None
        self._cmd_queue.put(("close", None))
        timeout = _get_resp_timeout(10.0)
        try:
            self._resp_queue.get(timeout=timeout)
        except Exception:
            pass

    def __enter__(self) -> ProxyConnection:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if exc_type is not None:
            self.rollback()
        else:
            self.commit()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class SQLiteWriteQueue:
    """Thread-safe queue that processes database writes serially on a background thread.

    Supports enqueuing individual SQL statements or executing entire transactional
    callbacks inside a BEGIN IMMEDIATE transaction block.
    """

    def __init__(self) -> None:
        self._queue: queue.Queue = queue.Queue()
        self._shutdown = threading.Event()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="SQLiteWriteQueueThread",
        )
        self._thread.start()
        self._sessions: dict[int, dict] = {}
        self._dead_sessions: set[int] = set()
        self._session_counter = itertools.count(1)
        self._sessions_lock = threading.Lock()
        self._pending_futures: set[concurrent.futures.Future] = set()
        self._pending_lock = threading.Lock()
        self._path_conns: OrderedDict[Path, sqlite3.Connection] = OrderedDict()
        self._path_conn_inodes: dict[Path, int] = {}
        self._session_cmd_queues: dict[int, queue.Queue] = {}
        self._session_sv_cells: dict[int, list[Optional[int]]] = {}

    def _get_or_create_session_conn(self, session_id: int, db_path: Path) -> sqlite3.Connection:
        with self._sessions_lock:
            if session_id not in self._sessions:
                conn = sqlite3.connect(str(db_path), timeout=30.0)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("PRAGMA wal_autocheckpoint=500")
                # Run schema setup and create tenant_id function for CRDT support.
                # Retry only transient SQLite lock contention; propagate
                # non-transient migration/checksum/integrity errors.
                try:
                    for _retry in range(3):
                        try:
                            from infra.db_migrations import run_schema_setup
                            run_schema_setup(conn)
                            break
                        except sqlite3.OperationalError as _oe:
                            if "locked" in str(_oe).lower() and _retry < 2:
                                time.sleep(0.1 * (2 ** _retry))
                                continue
                            raise
                except Exception:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    raise
                t_id = os.environ.get("MEMORY_CRON_TENANT_ID") or os.environ.get("MEMORY_TENANT_ID") or "default"
                try:
                    from infra.db import _setup_tenant_view
                    _setup_tenant_view(conn, t_id)
                except Exception:
                    pass
                self._sessions[session_id] = {"conn": conn, "db_path": db_path}
            return cast(sqlite3.Connection, self._sessions[session_id]["conn"])  # type: ignore[no-any-return]

    @staticmethod
    def _canonical_path(db_path: Path) -> Path:
        try:
            return db_path.resolve()
        except OSError:
            return db_path

    def _get_reusable_conn(self, db_path: Path) -> sqlite3.Connection:
        key = self._canonical_path(db_path)
        current_inode: int | None = None
        try:
            current_inode = os.stat(key).st_ino
        except OSError:
            current_inode = None
        existing = self._path_conns.get(key)
        if existing is not None:
            cached_inode = self._path_conn_inodes.get(key)
            if current_inode is not None and cached_inode == current_inode:
                try:
                    existing.row_factory = None
                    if not existing.in_transaction:
                        self._path_conns.move_to_end(key)
                        return existing
                except sqlite3.Error:
                    pass
            self._evict_reusable_conn(key)
        while len(self._path_conns) >= _MAX_PATH_CONNS:
            oldest_key = next(iter(self._path_conns))
            self._evict_reusable_conn(oldest_key)
        conn = sqlite3.connect(str(key), timeout=30.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA wal_autocheckpoint=500")
            try:
                current_inode = os.stat(key).st_ino
            except OSError:
                current_inode = None
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            raise
        self._path_conns[key] = conn
        if current_inode is not None:
            self._path_conn_inodes[key] = current_inode
        return conn

    def _evict_reusable_conn(self, db_path: Path) -> None:
        key = self._canonical_path(db_path)
        conn = self._path_conns.pop(key, None)
        self._path_conn_inodes.pop(key, None)
        if conn is not None:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _close_all_reusable_conns(self) -> None:
        for db_path in list(self._path_conns.keys()):
            self._evict_reusable_conn(db_path)

    def _close_session(self, session_id: int, action: str = "rollback") -> None:
        with self._sessions_lock:
            self._dead_sessions.add(session_id)
            sv_cell = self._session_sv_cells.pop(session_id, None)
            if sv_cell is not None:
                sv_cell[0] = None
            session = self._sessions.pop(session_id, None)
            if session is not None:
                try:
                    conn = session["conn"]
                    try:
                        if action == "commit":
                            conn.commit()
                        else:
                            conn.rollback()
                    except Exception:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                    conn.close()
                except Exception:
                    pass

    def _ensure_running(self) -> None:
        """Ensure the background worker thread is active and accepting tasks."""
        if self._shutdown.is_set() or not self._thread.is_alive():
            self.restart()

    def start_session(
        self, db_path: Union[str, Path], timeout: Optional[float] = None
    ) -> ProxyConnection:
        """Start a write session proxy that executes transactions on the write queue thread.

        ``timeout`` bounds how long the caller waits for the session to be
        established (i.e. for the db-path flock to become available).
        ``None`` (default) keeps the historical behavior of using
        ``MEMORY_WRITE_QUEUE_SESSION_TIMEOUT`` (default 15s). Best-effort
        callers (spaced-repetition reinforcement in the read/search path)
        pass a small timeout so recall can never be stalled by a contended
        writer in another process.
        """
        self._ensure_running()
        cmd_queue: queue.Queue = queue.Queue()
        resp_queue: queue.Queue = queue.Queue()
        future: concurrent.futures.Future = concurrent.futures.Future()
        sv_cell: list[Optional[int]] = [None]
        with self._sessions_lock:
            session_id = next(self._session_counter)
            self._session_sv_cells[session_id] = sv_cell
        with self._pending_lock:
            self._pending_futures.add(future)
        caller_tid = threading.get_ident()
        self._queue.put((Path(db_path), "session", (cmd_queue, resp_queue, session_id, caller_tid), future))
        # Configurable timeout via environment variable (default 60s)
        session_timeout = (
            float(os.environ.get("MEMORY_WRITE_QUEUE_SESSION_TIMEOUT", "15.0"))
            if timeout is None
            else timeout
        )
        try:
            init_res = future.result(timeout=session_timeout)
        except Exception:
            with self._sessions_lock:
                self._session_sv_cells.pop(session_id, None)
            raise
        finally:
            with self._pending_lock:
                self._pending_futures.discard(future)
        init_schema_ver = init_res if type(init_res) is int else None
        return ProxyConnection(
            cmd_queue,
            resp_queue,
            session_id=session_id,
            initial_schema_version=init_schema_ver,
            _txn_schema_version_cell=sv_cell,
        )

    def enqueue_write(
        self,
        db_path: Union[str, Path],
        query: str,
        params: tuple = (),
    ) -> concurrent.futures.Future:
        """Enqueue a single mutating SQL statement.

        Returns:
            Future resolving to (last_rowid, rowcount) tuple.
        """
        self._ensure_running()
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._pending_lock:
            self._pending_futures.add(future)
        self._queue.put((Path(db_path), "statement", (query, params), future))
        return future

    def enqueue_transaction(
        self,
        db_path: Union[str, Path],
        callback: Callable[[sqlite3.Connection], Any],
        *,
        caller_waiting: Optional[threading.Event] = None,
    ) -> concurrent.futures.Future:
        """Enqueue an entire transactional callback to run serially on the writer thread.

        The callback function is passed a live, open connection and runs inside
        a BEGIN IMMEDIATE block. If the callback succeeds, the transaction is committed.
        If it raises an exception, it is rolled back.

        Flock delegation to the caller thread only occurs when the caller
        explicitly supplies ``caller_waiting`` and keeps that event set while
        synchronously blocked on the returned ``Future`` (clearing it in a
        ``finally`` block on return or timeout).

        Returns:
            Future resolving to the callback's return value.
        """
        self._ensure_running()
        future: concurrent.futures.Future = concurrent.futures.Future()
        with self._pending_lock:
            self._pending_futures.add(future)
        caller_tid = threading.get_ident() if caller_waiting is not None else None
        self._queue.put(
            (Path(db_path), "callback", (callback, caller_tid, caller_waiting), future)
        )
        return future

    def _run_loop(self) -> None:
        """Main serial processing loop running on the dedicated background thread."""
        try:
            self._run_loop_inner()
        finally:
            self._close_all_reusable_conns()

    def _run_loop_inner(self) -> None:
        while not self._shutdown.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                break

            db_path, task_type, payload, future = task
            try:
                from infra.db_path_flock import (
                    acquire_db_path_flock,
                    db_path_flock,
                    delegated_flock_owner,
                    release_db_path_flock,
                )

                if task_type == "session":
                    session_caller_tid: int | None = None
                    if len(payload) == 4:
                        cmd_queue, resp_queue, session_id, session_caller_tid = payload
                    elif len(payload) == 3:
                        cmd_queue, resp_queue, session_id = payload
                    else:
                        cmd_queue, resp_queue = payload
                        session_id = id(cmd_queue)
                    _sv_val: int | bool = True
                    with delegated_flock_owner(session_caller_tid):
                        with db_path_flock(db_path):
                            conn = self._get_or_create_session_conn(session_id, db_path)
                            try:
                                _sv_row = conn.execute("PRAGMA schema_version").fetchone()
                                if _sv_row is not None:
                                    _sv_val = int(_sv_row[0])
                            except Exception:
                                pass
                    self._session_cmd_queues[session_id] = cmd_queue
                    with self._sessions_lock:
                        txn_sv_cell = self._session_sv_cells.get(session_id)

                    def _refresh_txn_sv() -> None:
                        if txn_sv_cell is None:
                            return
                        if not conn.in_transaction:
                            txn_sv_cell[0] = None
                            return
                        try:
                            _row = conn.execute("PRAGMA schema_version").fetchone()
                            txn_sv_cell[0] = int(_row[0]) if _row is not None else None
                        except Exception:
                            txn_sv_cell[0] = None

                    try:
                        if not future.done():
                            future.set_result(_sv_val)
                    except Exception as e:
                        if not future.done():
                            future.set_exception(e)
                        self._close_session(session_id)
                        self._session_cmd_queues.pop(session_id, None)
                        continue

                    # Hold db_path_flock continuously from BEGIN IMMEDIATE (or
                    # transaction start) through commit/rollback/close so lock
                    # order remains file-lock-first, then DB transaction (Rule 9).
                    # Record exact token and owner tid so interleaved/delegated
                    # acquires never corrupt release ordering.
                    txn_flock_held = False
                    txn_flock_token: str | None = None
                    txn_flock_owner: int | None = None

                    def _acquire_txn_flock(owner_tid: int | None) -> None:
                        nonlocal txn_flock_held, txn_flock_token, txn_flock_owner
                        if not txn_flock_held:
                            txn_flock_token = acquire_db_path_flock(
                                db_path,
                                owner_tid=owner_tid,
                                delegate_tid=owner_tid,
                            )
                            txn_flock_owner = owner_tid
                            txn_flock_held = True

                    def _release_txn_flock() -> None:
                        nonlocal txn_flock_held, txn_flock_token, txn_flock_owner
                        if txn_flock_held:
                            tok = txn_flock_token
                            owner = txn_flock_owner
                            txn_flock_held = False
                            txn_flock_token = None
                            txn_flock_owner = None
                            release_db_path_flock(db_path, token=tok, owner_tid=owner)

                    idle_timeout_env = float(os.environ.get("MEMORY_WRITE_QUEUE_IDLE_S", "300.0"))
                    idle_deadline = time.time() + idle_timeout_env
                    try:
                        while True:
                            if self._shutdown.is_set():
                                try:
                                    if conn.in_transaction:
                                        try:
                                            conn.rollback()
                                        except Exception:
                                            pass
                                    self._close_session(session_id)
                                finally:
                                    _release_txn_flock()
                                try:
                                    resp_queue.put_nowait(("error", sqlite3.OperationalError("Write queue shutting down"), False))
                                except Exception:
                                    pass
                                break
                            remaining = idle_deadline - time.time()
                            if remaining <= 0:
                                try:
                                    if conn.in_transaction:
                                        try:
                                            conn.rollback()
                                        except Exception:
                                            pass
                                    self._close_session(session_id)
                                finally:
                                    _release_txn_flock()
                                break
                            try:
                                cmd = cmd_queue.get(timeout=min(0.5, max(remaining, 0.1)))
                            except queue.Empty:
                                continue

                            idle_deadline = time.time() + idle_timeout_env

                            if cmd is None:
                                try:
                                    try:
                                        if conn.in_transaction:
                                            conn.commit()
                                    except Exception:
                                        try:
                                            conn.rollback()
                                        except Exception:
                                            pass
                                    self._close_session(session_id)
                                finally:
                                    _release_txn_flock()
                                try:
                                    resp_queue.put(("success", None, False), timeout=1.0)
                                except Exception:
                                    pass
                                break

                            cmd_caller_tid: int | None = None
                            if len(cmd) == 4:
                                action, act_payload, req_include_global, cmd_caller_tid = cmd
                            elif len(cmd) == 3:
                                action, act_payload, req_include_global = cmd
                            else:
                                action, act_payload = cmd
                                req_include_global = False

                            try:
                                with delegated_flock_owner(cmd_caller_tid):
                                    if action in ("execute", "execute_batch", "executemany", "executescript"):
                                        get_ig, set_ig = _get_include_global_helpers()

                                        prev_include_global = get_ig()
                                        set_ig(bool(req_include_global))
                                        pending_resp: tuple[str, Any, bool] | None = None
                                        try:
                                            if action == "execute":
                                                sql, params = act_payload
                                                lead_kw = _leading_sql_keyword(sql)
                                                is_pragma = lead_kw == "PRAGMA"
                                                started_txn_here = False
                                                if is_pragma:
                                                    # Do NOT open BEGIN IMMEDIATE for PRAGMA
                                                    # statements (SQLite ignores PRAGMA
                                                    # foreign_keys = OFF inside a transaction).
                                                    if txn_flock_held:
                                                        cursor = conn.execute(sql, params)
                                                        res_rows = cursor.fetchall()
                                                    else:
                                                        with db_path_flock(db_path):
                                                            cursor = conn.execute(sql, params)
                                                            res_rows = cursor.fetchall()
                                                else:
                                                    if not conn.in_transaction and lead_kw not in _NON_TXN_START_KEYWORDS:
                                                        _acquire_txn_flock(cmd_caller_tid)
                                                        if lead_kw != "BEGIN":
                                                            _begin_immediate_with_retry(conn)
                                                        started_txn_here = True
                                                    cursor = conn.execute(sql, params)
                                                    res_rows = cursor.fetchall()
                                                if started_txn_here or lead_kw in _SCHEMA_DDL_KEYWORDS or is_pragma or _is_rollback_to_savepoint(sql):
                                                    _refresh_txn_sv()
                                                pending_resp = (
                                                    "success",
                                                    (
                                                        cursor.lastrowid,
                                                        cursor.rowcount,
                                                        res_rows,
                                                        cursor.description,
                                                    ),
                                                    bool(conn.in_transaction),
                                                )
                                            elif action == "execute_batch":
                                                started_in_txn = bool(conn.in_transaction)
                                                needs_sv_refresh = False
                                                batch_results: list[tuple[Any, Any, list, Any]] = []
                                                try:
                                                    for sql, params in act_payload:
                                                        lead_kw = _leading_sql_keyword(sql)
                                                        started_txn_here = False
                                                        if lead_kw == "PRAGMA":
                                                            if txn_flock_held:
                                                                cursor = conn.execute(sql, params)
                                                                res_rows = cursor.fetchall() if cursor.description else []
                                                            else:
                                                                with db_path_flock(db_path):
                                                                    cursor = conn.execute(sql, params)
                                                                    res_rows = cursor.fetchall() if cursor.description else []
                                                        elif lead_kw == "BEGIN":
                                                            if not conn.in_transaction:
                                                                _acquire_txn_flock(cmd_caller_tid)
                                                                for _retry in range(5):
                                                                    try:
                                                                        cursor = conn.execute(sql, params)
                                                                        started_txn_here = True
                                                                        break
                                                                    except sqlite3.OperationalError as _oe:
                                                                        if "locked" in str(_oe).lower() and _retry < 4:
                                                                            time.sleep(0.05 * (2 ** _retry))
                                                                        else:
                                                                            raise
                                                            else:
                                                                cursor = conn.execute(sql, params)
                                                            res_rows = []
                                                        else:
                                                            if not conn.in_transaction and lead_kw not in _NON_TXN_START_KEYWORDS:
                                                                _acquire_txn_flock(cmd_caller_tid)
                                                                _begin_immediate_with_retry(conn)
                                                                started_txn_here = True
                                                            cursor = conn.execute(sql, params)
                                                            res_rows = cursor.fetchall() if cursor.description else []
                                                        is_savepoint_rollback = _is_rollback_to_savepoint(sql)
                                                        if (
                                                            lead_kw in _TXN_END_KEYWORDS
                                                            and not is_savepoint_rollback
                                                            and not conn.in_transaction
                                                        ):
                                                            _release_txn_flock()
                                                            started_in_txn = False
                                                        if (
                                                            started_txn_here
                                                            or lead_kw in _SCHEMA_DDL_KEYWORDS
                                                            or lead_kw == "PRAGMA"
                                                            or is_savepoint_rollback
                                                        ):
                                                            needs_sv_refresh = True
                                                        batch_results.append(
                                                            (
                                                                cursor.lastrowid,
                                                                cursor.rowcount,
                                                                res_rows,
                                                                cursor.description,
                                                            )
                                                        )
                                                except Exception:
                                                    if not started_in_txn and conn.in_transaction:
                                                        try:
                                                            conn.rollback()
                                                        except Exception:
                                                            pass
                                                    if txn_sv_cell is not None:
                                                        txn_sv_cell[0] = None
                                                    raise
                                                if needs_sv_refresh:
                                                    _refresh_txn_sv()
                                                pending_resp = (
                                                    "success",
                                                    batch_results,
                                                    bool(conn.in_transaction),
                                                )
                                            elif action == "executemany":
                                                sql, params_seq = act_payload
                                                lead_kw = _leading_sql_keyword(sql)
                                                started_txn_here = False
                                                if not conn.in_transaction and lead_kw != "BEGIN":
                                                    _acquire_txn_flock(cmd_caller_tid)
                                                    _begin_immediate_with_retry(conn)
                                                    started_txn_here = True
                                                cursor = conn.executemany(sql, params_seq)
                                                if (
                                                    started_txn_here
                                                    or lead_kw in _SCHEMA_DDL_KEYWORDS
                                                    or lead_kw == "PRAGMA"
                                                    or _is_rollback_to_savepoint(sql)
                                                ):
                                                    _refresh_txn_sv()
                                                pending_resp = (
                                                    "success",
                                                    (
                                                        cursor.lastrowid,
                                                        cursor.rowcount,
                                                        [],
                                                        cursor.description,
                                                    ),
                                                    bool(conn.in_transaction),
                                                )
                                            else:
                                                sql_script = act_payload
                                                _acquire_txn_flock(cmd_caller_tid)
                                                if txn_sv_cell is not None:
                                                    txn_sv_cell[0] = None
                                                try:
                                                    conn.executescript(sql_script)
                                                finally:
                                                    _refresh_txn_sv()
                                                pending_resp = (
                                                    "success",
                                                    (None, None, [], None),
                                                    bool(conn.in_transaction),
                                                )
                                        finally:
                                            set_ig(prev_include_global)
                                            if not conn.in_transaction:
                                                if txn_sv_cell is not None:
                                                    txn_sv_cell[0] = None
                                                _release_txn_flock()
                                        if pending_resp is not None:
                                            resp_queue.put(pending_resp)
                                    elif action == "create_function":
                                        fn_name, num_params, fn_cb, deterministic = act_payload
                                        conn.create_function(
                                            fn_name,
                                            num_params,
                                            fn_cb,
                                            deterministic=deterministic,
                                        )
                                        resp_queue.put(("success", None, bool(conn.in_transaction)))
                                    elif action == "commit":
                                        try:
                                            if conn.in_transaction:
                                                conn.commit()
                                        finally:
                                            if not conn.in_transaction:
                                                if txn_sv_cell is not None:
                                                    txn_sv_cell[0] = None
                                                _release_txn_flock()
                                        resp_queue.put(("success", None, bool(conn.in_transaction)))
                                    elif action == "rollback":
                                        try:
                                            if conn.in_transaction:
                                                conn.rollback()
                                        finally:
                                            if not conn.in_transaction:
                                                if txn_sv_cell is not None:
                                                    txn_sv_cell[0] = None
                                                _release_txn_flock()
                                        resp_queue.put(("success", None, bool(conn.in_transaction)))
                                    elif action == "close":
                                        try:
                                            if conn.in_transaction:
                                                try:
                                                    conn.commit()
                                                except Exception:
                                                    try:
                                                        conn.rollback()
                                                    except Exception:
                                                        pass
                                            self._close_session(session_id)
                                        finally:
                                            _release_txn_flock()
                                        resp_queue.put(("success", None, False))
                                        break
                            except Exception as q_exc:
                                in_txn = False
                                try:
                                    in_txn = bool(conn.in_transaction)
                                except Exception:
                                    in_txn = False
                                if not in_txn:
                                    if txn_sv_cell is not None:
                                        txn_sv_cell[0] = None
                                    _release_txn_flock()
                                resp_queue.put(("error", q_exc, in_txn))
                    finally:
                        self._session_cmd_queues.pop(session_id, None)
                        _release_txn_flock()
                        if session_id in self._sessions:
                            self._close_session(session_id)

                else:
                    if future.cancelled() or future.done():
                        continue
                    cb_caller_tid: int | None = None
                    cb_waiting: threading.Event | None = None
                    if task_type == "callback":
                        if callable(payload):
                            cb_fn = payload
                        elif len(payload) == 3:
                            cb_fn, cb_caller_tid, cb_waiting = payload
                        else:
                            cb_fn, cb_caller_tid = payload
                    effective_owner_tid = (
                        cb_caller_tid
                        if (cb_caller_tid is not None and cb_waiting is not None and cb_waiting.is_set())
                        else None
                    )
                    with delegated_flock_owner(effective_owner_tid):
                        if future.cancelled() or future.done():
                            continue
                        lock_ctx = db_path_flock(db_path)
                        with lock_ctx:
                            if future.cancelled() or future.done():
                                continue
                            conn = None
                            try:
                                conn = self._get_reusable_conn(db_path)

                                if task_type == "statement":
                                    query, params = payload
                                    conn.execute("BEGIN IMMEDIATE")
                                    cursor = conn.execute(query, params)
                                    last_rowid = cursor.lastrowid
                                    rowcount = cursor.rowcount
                                    conn.commit()
                                    if not future.done():
                                        future.set_result((last_rowid, rowcount))

                                elif task_type == "callback":
                                    conn.execute("BEGIN IMMEDIATE")
                                    try:
                                        result = cb_fn(conn)
                                        if conn.in_transaction:
                                            conn.commit()
                                        if not future.done():
                                            future.set_result(result)
                                    except Exception as cb_exc:
                                        try:
                                            if conn.in_transaction:
                                                conn.rollback()
                                        except Exception:
                                            pass
                                        raise cb_exc
                                try:
                                    conn.row_factory = None
                                    if conn.in_transaction:
                                        self._evict_reusable_conn(db_path)
                                except Exception:
                                    self._evict_reusable_conn(db_path)
                            except Exception as e:
                                logger.debug("SQLiteWriteQueue error in task: %s", e)
                                if conn is not None:
                                    evict = isinstance(
                                        e, (sqlite3.ProgrammingError, sqlite3.DatabaseError)
                                    ) and not isinstance(e, sqlite3.IntegrityError)
                                    try:
                                        if conn.in_transaction:
                                            conn.rollback()
                                        if conn.in_transaction:
                                            evict = True
                                    except Exception:
                                        evict = True
                                    if evict:
                                        self._evict_reusable_conn(db_path)
                                if not future.done():
                                    future.set_exception(e)

            except TimeoutError as e:
                # Flock timeout — another process holds the lock (e.g.
                # journal reconciler).  Retry once after a brief pause
                # instead of crashing the write queue thread.
                logger.warning("SQLiteWriteQueue flock timeout (retrying): %s", e)
                time.sleep(1.0)
                try:
                    from infra.db_path_flock import db_path_flock as _retry_flock
                    with _retry_flock(db_path):
                        pass  # just verify we can acquire
                except Exception:
                    logger.error("SQLiteWriteQueue flock retry also failed: %s", e)
                    if not future.done():
                        future.set_exception(e)
            except Exception as e:
                if not Path(db_path).exists() and not Path(db_path).parent.exists():
                    logger.debug("SQLiteWriteQueue discarded write for deleted DB %s: %s", db_path, e)
                else:
                    logger.error("Fatal error in SQLiteWriteQueue run loop: %s", e)
                if not future.done():
                    future.set_exception(e)
            finally:
                with self._pending_lock:
                    self._pending_futures.discard(future)
                try:
                    self._queue.task_done()
                except ValueError:
                    pass

    def restart(self, timeout: float = 5.0) -> None:
        """Stop the current worker thread and start a fresh one in-place.

        Preserves the same object identity so any existing references to
        this queue (e.g. from other modules that imported the singleton)
        remain valid and use the new worker thread immediately.
        """
        self.stop(timeout=timeout)
        self._shutdown.clear()
        self._queue = queue.Queue()
        self._sessions.clear()
        self._dead_sessions.clear()
        self._pending_futures.clear()
        self._path_conns.clear()
        self._path_conn_inodes.clear()
        self._session_cmd_queues.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name="SQLiteWriteQueueThread",
        )
        self._thread.start()

    def stop(self, timeout: float = 30.0) -> None:
        """Gracefully stop the background worker thread.

        Sets a shutdown flag so the main loop can break out after the
        current task.  Cancels all pending futures, drains remaining tasks,
        then joins with a generous timeout for the in-flight task to
        complete and release its flock/connection.
        """
        self._shutdown.set()
        # Cancel all pending futures so callers don't hang indefinitely
        with self._pending_lock:
            pending = list(self._pending_futures)
        for f in pending:
            if not f.done():
                f.set_exception(RuntimeError("Write queue shutting down"))
        drained = 0
        while True:
            try:
                self._queue.get_nowait()
                try:
                    self._queue.task_done()
                except ValueError:
                    pass
                drained += 1
            except queue.Empty:
                break
        try:
            self._queue.put(None)
        except Exception:
            pass
        # Forcefully interrupt any active sessions blocked on cmd_queue.get()
        with self._sessions_lock:
            for cmd_queue in list(self._session_cmd_queues.values()):
                try:
                    cmd_queue.put_nowait(None)
                except Exception:
                    pass
        self._thread.join(timeout=timeout)


# Global Singleton write queue
sqlite_write_queue = SQLiteWriteQueue()
