#!/usr/bin/env python3
"""Adaptive Replacement Cache ghost-tracking layer for the Agentic Memory system.

ARC (Megiddo & Modha, 2003) splits the cache into two lists (T1, T2) and
two ghost lists (B1, B2). When an eviction turns out to have been a
mistake — i.e. a ghost entry is hit later — ARC adjusts the partition
between T1 and T2 to learn the workload's recency/frequency mix.

In this codebase, ``ARCCache`` only stores the *ghost* side of that
state in SQLite. Real cache evictions happen via
``tier_migration.py`` (which wires into ``ARCCache.record_eviction``
through the post-migration-hook installed on 2026-06-22, P0 fix #4);
this class is the read/write surface for the ghost list and the
eviction-pressure signal that drives the next tier migration.

Public API:
    ARCCache(db_path).record_eviction(id, tier)
    ARCCache(db_path).record_hit(id)
    ARCCache(db_path).record_recent(id)
    ARCCache(db_path).check_ghost(id) -> bool
    ARCCache(db_path).compute_eviction_pressure() -> float
    ARCCache(db_path).cleanup_old_ghosts(max_age_days=30)
    ARCCache(db_path).reset() -> dict
    ARCCache(db_path).get_stats() -> dict

Context manager:
    with ARCCache(db_path) as cache:
        ...

CLI usage:
    python arc_cache.py              # print stats + cleanup, one-shot
"""

from __future__ import annotations

import logging

import atexit
import collections
import datetime
import os
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from infra.db_write_queue import sqlite_write_queue
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

from typing import Any, Iterator

from infra.memory_common import find_project_root  # noqa: E402

logger = logging.getLogger(__name__)

_VERIFIED_ARC_DBS: set[str] = set()

# Bounded async ARC hit ring (F-010 / P-004): eliminates 80-160 sync SQLite
# write transactions per vector search by batching recent/ghost-hit updates.
_ARC_BUFFER_MAX = max(64, int(os.environ.get("MEMORY_ARC_BUFFER_MAX", "4096")))
_ARC_FLUSH_INTERVAL_SEC = max(0.5, float(os.environ.get("MEMORY_ARC_FLUSH_INTERVAL", "30.0")))
_arc_buf_lock = threading.Lock()
_arc_flush_exec_lock = threading.Lock()
_arc_hit_ring: collections.deque[tuple[str, int | None, str, float]] = collections.deque(
    maxlen=_ARC_BUFFER_MAX
)
_arc_flusher_started = False
_arc_flusher_thread: threading.Thread | None = None
_arc_flusher_stop = threading.Event()


def _resolve_arc_path_inode(db_path: Path | str) -> tuple[str, int | None]:
    try:
        resolved = str(Path(db_path).resolve())
    except OSError:
        resolved = str(db_path)
    try:
        inode: int | None = os.stat(resolved).st_ino
    except OSError:
        inode = None
    return resolved, inode


def _re_enqueue_arc_items(items: list[tuple[str, int | None, str, float]]) -> None:
    if not items:
        return
    with _arc_buf_lock:
        available = _ARC_BUFFER_MAX - len(_arc_hit_ring)
        if available <= 0:
            return
        _arc_hit_ring.extendleft(reversed(items[-available:]))


def _ensure_arc_flusher_started() -> None:
    global _arc_flusher_started, _arc_flusher_thread
    if _arc_flusher_started:
        return
    with _arc_buf_lock:
        if _arc_flusher_started:
            return
        _arc_flusher_started = True
        _arc_flusher_stop.clear()

        def _loop() -> None:
            while not _arc_flusher_stop.wait(_ARC_FLUSH_INTERVAL_SEC):
                try:
                    flush_arc_hits()
                except Exception as exc:
                    logger.debug("ARC background flush failed: %s", exc)

        _arc_flusher_thread = threading.Thread(target=_loop, name="arc-hit-flusher", daemon=True)
        _arc_flusher_thread.start()


def enqueue_arc_hits(db_path: Path | str, memory_ids: list[str]) -> None:
    """Buffer retrieved memory IDs for batched async ARC hit persistence."""
    if not db_path or not memory_ids:
        return
    raw_str = str(db_path)
    if raw_str == ":memory:":
        return
    resolved, inode = _resolve_arc_path_inode(raw_str)
    now_ts = time.time()
    _ensure_arc_flusher_started()
    with _arc_buf_lock:
        for mid in memory_ids:
            if mid:
                _arc_hit_ring.append((resolved, inode, mid, now_ts))


def flush_arc_hits(db_path: Path | str | None = None) -> int:
    """Flush buffered ARC hits in one batched transaction per ``(db_path, inode)``."""
    target_filter = str(Path(db_path).resolve()) if db_path else None
    batch: list[tuple[str, int | None, str, float]] = []
    kept: list[tuple[str, int | None, str, float]] = []
    with _arc_buf_lock:
        if not _arc_hit_ring:
            return 0
        while _arc_hit_ring:
            item = _arc_hit_ring.popleft()
            if target_filter is None:
                batch.append(item)
            elif item[0] == target_filter or item[0] == str(db_path):
                batch.append(item)
            else:
                kept.append(item)
        if kept:
            _arc_hit_ring.extendleft(reversed(kept))

    if not batch:
        return 0

    raw_by_db: dict[tuple[str, int | None], list[tuple[str, int | None, str, float]]] = {}
    for entry in batch:
        raw_by_db.setdefault((entry[0], entry[1]), []).append(entry)

    flushed = 0
    retry_items: list[tuple[str, int | None, str, float]] = []
    with _arc_flush_exec_lock:
        for (path_str, expected_inode), raw_entries in raw_by_db.items():
            if not Path(path_str).exists():
                continue
            try:
                current_inode: int | None = os.stat(path_str).st_ino
            except OSError:
                continue
            if expected_inode is not None and current_inode != expected_inode:
                logger.debug(
                    "flush_arc_hits skipped %s (inode changed %s -> %s)",
                    path_str,
                    expected_inode,
                    current_inode,
                )
                continue
            mid_map: dict[str, float] = {}
            latest_ts = 0.0
            for _, _, mid, ts in raw_entries:
                if ts >= mid_map.get(mid, 0.0):
                    mid_map[mid] = ts
                if ts >= latest_ts:
                    latest_ts = ts
            total_inc = float(len(raw_entries))
            cache = None
            try:
                cache = ARCCache(Path(path_str))
                with cache.transaction() as cur:
                    cur.execute(
                        """INSERT OR REPLACE INTO arc_stats (key, value)
                           VALUES ('last_recent_at', ?)""",
                        (latest_ts,),
                    )
                    cur.execute(
                        """UPDATE arc_stats
                              SET value = COALESCE(value, 0.0) + ?
                            WHERE key = 'recent_total'""",
                        (total_inc,),
                    )
                    if cur.rowcount == 0:
                        cur.execute(
                            """INSERT OR IGNORE INTO arc_stats (key, value)
                               VALUES ('recent_total', ?)""",
                            (total_inc,),
                        )
                    cur.executemany(
                        """INSERT OR REPLACE INTO arc_stats (key, value)
                           VALUES (?, ?)""",
                        [(f"recent:{mid}", ts) for mid, ts in mid_map.items()],
                    )
                    cur.executemany(
                        """UPDATE arc_ghosts
                              SET would_have_been_hit = 1
                            WHERE memory_id = ?""",
                        [(mid,) for mid in mid_map],
                    )
                flushed += len(raw_entries)
            except Exception as exc:
                if isinstance(exc, sqlite3.OperationalError) and (
                    "locked" in str(exc).lower() or "busy" in str(exc).lower()
                ):
                    logger.debug("flush_arc_hits busy/locked; re-enqueueing %d hits: %s", len(raw_entries), exc)
                    retry_items.extend(raw_entries)
                else:
                    logger.debug("flush_arc_hits failed for %s: %s", path_str, exc)
            finally:
                if cache is not None:
                    cache.close()
    if retry_items:
        _re_enqueue_arc_items(retry_items)
    return flushed


def _shutdown_arc_flusher() -> None:
    _arc_flusher_stop.set()
    t = _arc_flusher_thread
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(timeout=1.0)
    flush_arc_hits()


atexit.register(_shutdown_arc_flusher)


# M8 fix: ARC ghost table schema. Kept here so the module is the single
# source of truth for the on-disk shape; tier_migration.py reads the same
# columns by name.
#
# 2026-06-22 (D2 fix): the canonical schema for these tables is now in
# `migrations/014_arc_cache.sql`. The `CREATE TABLE IF NOT EXISTS`
# statements below are a SAFETY NET for callers that open `ARCCache`
# against an un-migrated DB (e.g. unit tests that create a tempfile
# DB without running `migration_runner`). The two schemas must stay
# in lockstep — see the migration runner for the canonical definition
# and the audit comment at the top of this module for the reason the
# safety net exists at all.
_ARC_SCHEMA = """
CREATE TABLE IF NOT EXISTS arc_ghosts (
    memory_id TEXT PRIMARY KEY,
    evicted_at TEXT NOT NULL,
    tier TEXT NOT NULL,
    would_have_been_hit INTEGER DEFAULT 0
)
"""

_ARC_STATS_SCHEMA = """
CREATE TABLE IF NOT EXISTS arc_stats (
    key TEXT PRIMARY KEY,
    value REAL DEFAULT 0.0
)
"""


class ARCCache:
    """SQLite-backed ghost list + eviction-pressure signal.

    The cache is opened with a 30 s busy timeout so concurrent writers
    (e.g. tier_migration rebuilding the live memory DB) don't cause
    immediate failures on a busy ghost table.

    Args:
        db_path: Filesystem path to a SQLite database file. The file is
            created if it does not exist.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db: AnyConnection = sqlite_write_queue.start_session(self.db_path)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout = 30000;")
        self._ensure_tables()

    def __enter__(self) -> "ARCCache":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Yield a cursor inside an explicit transaction.

        Commits on success, rolls back on any exception. The connection
        is left usable after a rollback.
        """
        cur = self.db.cursor()
        try:
            yield cur
            self.db.commit()
        except Exception as e:
            logger.debug("ARCCache transaction failed/skipped: %s", e)
            self.db.rollback()
            raise
        finally:
            cur.close()

    def _ensure_tables(self) -> None:
        db_key = str(self.db_path.resolve()) if self.db_path else ""
        if db_key and db_key in _VERIFIED_ARC_DBS:
            return
        with self.transaction() as cur:
            cur.execute(_ARC_SCHEMA)
            cur.execute(_ARC_STATS_SCHEMA)
        if db_key:
            _VERIFIED_ARC_DBS.add(db_key)

    def record_eviction(self, memory_id: str, tier: str) -> None:
        """Record that ``memory_id`` was evicted from ``tier``.

        Idempotent: calling twice with the same ``memory_id`` updates the
        ``evicted_at`` timestamp and tier to the latest values.

        P0 fix #4: also writes ``last_eviction_at`` and increments
        ``eviction_total`` in arc_stats so the MCP tool can report a
        real "last eviction" timestamp and lifetime count.
        """
        now_ts = datetime.datetime.now().timestamp()
        with self.transaction() as cur:
            cur.execute(
                """INSERT OR REPLACE INTO arc_ghosts
                       (memory_id, evicted_at, tier, would_have_been_hit)
                   VALUES (?, ?, ?, 0)""",
                (
                    memory_id,
                    datetime.datetime.now().isoformat(),
                    tier,
                ),
            )
            cur.execute(
                """INSERT OR REPLACE INTO arc_stats (key, value)
                   VALUES ('last_eviction_at', ?)""",
                (now_ts,),
            )
            cur.execute(
                """UPDATE arc_stats
                      SET value = COALESCE(value, 0.0) + 1
                    WHERE key = 'eviction_total'"""
            )
            if cur.rowcount == 0:
                cur.execute(
                    """INSERT OR IGNORE INTO arc_stats (key, value)
                       VALUES ('eviction_total', 1.0)"""
                )

    def record_hit(self, memory_id: str) -> None:
        """Mark a ghost entry as a would-have-been hit.

        The next call to ``compute_eviction_pressure`` will fold this
        signal into the global hit rate. If ``memory_id`` is not in the
        ghost list, this is a silent no-op (the eviction happened
        before the ghost list was created or after cleanup).
        """
        with self.transaction() as cur:
            cur.execute(
                """UPDATE arc_ghosts
                      SET would_have_been_hit = 1
                    WHERE memory_id = ?""",
                (memory_id,),
            )

    def record_recent(self, memory_id: str) -> None:
        """Mark ``memory_id`` as freshly used (cache-hit on T1/T2 side).

        P0 fix #4: called by the embedding-search hot path every time a
        memory comes back from search. Writes the timestamp to arc_stats
        so memory_arc_stats can show "last_recent_at" without recomputing,
        and bumps a per-memory counter to support future per-key stats.

        Best-effort: any DB failure is swallowed because the live search
        path must never block on telemetry.
        """
        try:
            now_ts = datetime.datetime.now().timestamp()
            with self.transaction() as cur:
                cur.execute(
                    """INSERT OR REPLACE INTO arc_stats (key, value)
                       VALUES ('last_recent_at', ?)""",
                    (now_ts,),
                )
                cur.execute(
                    """UPDATE arc_stats
                          SET value = COALESCE(value, 0.0) + 1
                        WHERE key = 'recent_total'"""
                )
                if cur.rowcount == 0:
                    cur.execute(
                        """INSERT OR IGNORE INTO arc_stats (key, value)
                           VALUES ('recent_total', 1.0)"""
                    )
                cur.execute(
                    """INSERT OR REPLACE INTO arc_stats (key, value)
                       VALUES (?, ?)""",
                    (f"recent:{memory_id}", now_ts),
                )
        except Exception as e:
            logger.debug("ARCCache.record_recent skipped for %s: %s", memory_id, e)

    def reset(self) -> dict:
        """Clear all ARC state — both the ghost list and the stats table.

        P0 fix #4: backing the new ``memory_arc_reset`` MCP tool. Returns
        a small dict with the row counts that were deleted, so the caller
        can report what was actually wiped.
        """
        with self.transaction() as cur:
            ghosts_deleted = cur.execute("DELETE FROM arc_ghosts").rowcount
            stats_deleted = cur.execute("DELETE FROM arc_stats").rowcount
        return {
            "ghosts_deleted": int(ghosts_deleted or 0),
            "stats_deleted": int(stats_deleted or 0),
        }

    def check_ghost(self, memory_id: str) -> bool:
        """Return True if ``memory_id`` is a ghost that would have been a hit.

        Ghost entries that were never hit return False. Unknown memory
        ids return False (no ghost exists).
        """
        row = self.db.execute(
            """SELECT would_have_been_hit FROM arc_ghosts
                WHERE memory_id = ?""",
            (memory_id,),
        ).fetchone()
        return row is not None and row[0] == 1

    def compute_eviction_pressure(self) -> float:
        """Compute an eviction-pressure signal in [0, 1].

        pressure = 1 - (ghost_hit_rate)
            * 1.0  -> evict aggressively (ghosts were never useful)
            * 0.0  -> stop evicting (ghosts were all would-have-been hits)

        A neutral default of 0.5 is returned when there are no ghost
        entries, so a fresh install behaves the same as a perfectly
        balanced workload.

        The computed pressure plus the underlying hit rate and ghost
        count are also written to the ``arc_stats`` table so the CLI
        and dashboards can read them without recomputing.
        """
        with self.transaction() as cur:
            total_ghosts = cur.execute("SELECT COUNT(*) FROM arc_ghosts").fetchone()[0]
            if total_ghosts == 0:
                pressure = 0.5
            else:
                hits = cur.execute(
                    """SELECT COUNT(*) FROM arc_ghosts
                        WHERE would_have_been_hit = 1"""
                ).fetchone()[0]
                hit_rate = hits / total_ghosts
                pressure = 1.0 - hit_rate
            cur.execute(
                """INSERT OR REPLACE INTO arc_stats (key, value)
                       VALUES ('eviction_pressure', ?),
                              ('ghost_hit_rate',     ?),
                              ('total_ghosts',       ?)""",
                (pressure, 1.0 - pressure, float(total_ghosts)),
            )
        return pressure

    def cleanup_old_ghosts(self, max_age_days: int = 30) -> int:
        """Delete ghost entries older than ``max_age_days``.

        Returns the number of rows deleted. Safe to call on a freshly
        initialized cache (deletes 0 rows).
        """
        cutoff = (
            datetime.datetime.now() - datetime.timedelta(days=max_age_days)
        ).isoformat()
        with self.transaction() as cur:
            cur.execute("DELETE FROM arc_ghosts WHERE evicted_at < ?", (cutoff,))
            return cur.rowcount or 0

    def cleanup_stale_recents(self, max_age_days: int = 90) -> int:
        """Delete ``recent:*`` entries older than ``max_age_days``.

        Prevents unbounded growth of the ``arc_stats`` table from stale
        recent-access timestamps for deleted or long-forgotten memories.
        Returns the number of rows deleted.
        """
        cutoff = datetime.datetime.now().timestamp() - (max_age_days * 86400)
        with self.transaction() as cur:
            cur.execute(
                "DELETE FROM arc_stats WHERE key LIKE 'recent:%' AND CAST(value AS REAL) < ?",
                (cutoff,),
            )
            return cur.rowcount or 0

    def get_stats(self) -> dict:
        """Return a dict of ARC stats: eviction_pressure, ghost_hit_rate,
        total_ghosts, ghost_count, recent_total, last_recent_at,
        last_eviction_at. Note: arc_stats aggregates global metrics across
        all tenants.
        """
        stats: dict = {}
        for row in self.db.execute("SELECT key, value FROM arc_stats").fetchall():
            stats[row[0]] = row[1]
        ghost_count_row = self.db.execute(
            "SELECT COUNT(*) FROM arc_ghosts"
        ).fetchone()
        stats["ghost_count"] = ghost_count_row[0] if ghost_count_row is not None else 0
        return stats

    def close(self) -> None:
        """Close the underlying connection. Idempotent."""
        try:
            self.db.close()
        except Exception as e:
            logger.warning("ARCCache.close failed: %s", e)


if __name__ == "__main__":
    db_env = os.environ.get("MEMORY_DB_PATH")
    if db_env:
        db_path = Path(db_env)
    else:
        root = find_project_root(Path.cwd())
        if root is None:
            print("Error: Could not find project root.")
            sys.exit(1)
        db_path = root / "memory" / "memory.db"

    with ARCCache(db_path) as cache:
        stats = cache.get_stats()
        print("ARC Cache Stats:")
        print(f"  Ghost entries:      {stats.get('ghost_count', 0)}")
        print(f"  Eviction pressure:  {stats.get('eviction_pressure', 0.5):.2f}")
        print(f"  Ghost hit rate:     {stats.get('ghost_hit_rate', 0.0):.2%}")
        if "recent_total" in stats:
            print(f"  Recent lookups:     {int(stats['recent_total'])}")
        if "eviction_total" in stats:
            print(f"  Lifetime evictions: {int(stats['eviction_total'])}")
        deleted = cache.cleanup_old_ghosts()
        if deleted:
            print(f"  Pruned {deleted} old ghost entries.")
