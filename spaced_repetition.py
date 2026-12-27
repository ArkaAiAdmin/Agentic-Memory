#!/usr/bin/env python3
from __future__ import annotations

import datetime
import os
import threading
from collections.abc import Sequence
from pathlib import Path

_BATCH_CHUNK_SIZE = 500
_ENSURED_TABLES_MAX = 256
_ENSURED_TABLES_LOCK = threading.Lock()
_ENSURED_TABLES_GEN = 0
_ENSURED_TABLES: set[tuple[str, int, int]] = set()


def clear_review_schedule_cache() -> None:
    """Clear the per-DB initialized guard cache for ``review_schedule``."""
    global _ENSURED_TABLES_GEN
    with _ENSURED_TABLES_LOCK:
        _ENSURED_TABLES_GEN += 1
        _ENSURED_TABLES.clear()


def _resolve_db_key(db_path: str | Path | None) -> tuple[str, int, int] | None:
    """Return ``(resolved_path, st_dev, st_ino)`` for file-backed DBs, else ``None``."""
    if not db_path:
        return None
    target = str(db_path)
    if not target or target == ":memory:":
        return None
    try:
        resolved = os.path.realpath(target)
        st = os.stat(resolved)
    except OSError:
        return None
    return (resolved, int(st.st_dev), int(st.st_ino))


def _resolve_db_key_from_conn(conn: object) -> tuple[str, int, int] | None:
    """Fallback resolver using ``PRAGMA database_list`` when no path was stored."""
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()  # type: ignore[attr-defined]
    except Exception:
        return None
    db_file = ""
    for row in rows:
        if len(row) >= 3 and row[1] == "main":
            db_file = str(row[2] or "")
            break
    if not db_file and rows and len(rows[0]) >= 3:
        db_file = str(rows[0][2] or "")
    return _resolve_db_key(db_file)


def _compute_sm2_success(
    state: tuple[int, float, float] | None,
) -> tuple[int, float, float]:
    """Compute next ``(retrieval_count, interval_days, ease_factor)`` for SM-2 success."""
    if state is not None:
        rc, interval, ef = state
        # SM-2: interval *= ease_factor
        new_interval = min(interval * ef, 180)  # Cap at 180 days
        new_ef = min(ef + 0.1, 3.0)  # Increase ease, cap at 3.0
        new_rc = rc + 1
    else:
        new_interval = 1.0
        new_ef = 2.5
        new_rc = 1
    return (new_rc, new_interval, new_ef)






class SpacedRepetition:
    def __init__(self, db_path: str | Path, session_timeout: float | None = None):
        # P1-14 fix: route through the connection pool instead of
        # opening a raw sqlite3.connect(). The previous bare
        # ``sqlite3.connect(str(db_path))`` + bare ``conn.close()`` did
        # not participate in the per-path connection pool, leading to
        # connection leaks under load. ``self.db`` is now a pooled
        # connection; ``close()`` returns it to the pool rather than
        # closing it. Callers that depend on ``self.db`` being a
        # ``sqlite3.Connection`` (it still is) are unaffected.
        # ``session_timeout`` bounds the write-session establishment wait;
        # best-effort callers (recall/search reinforcement) pass a small
        # value so a contended writer in another process cannot stall the
        # read path for the full default 15s.
        from infra.db_write_queue import sqlite_write_queue

        self.db = sqlite_write_queue.start_session(db_path, timeout=session_timeout)
        try:
            self._db_key: tuple[str, int, int] | None = _resolve_db_key(db_path)
            self._ensure_table()
        except BaseException:
            try:
                self.db.rollback()
            except Exception:
                pass
            try:
                self.db.close()
            except Exception:
                pass
            raise

    def _ensure_table(self) -> None:
        key = self._db_key
        if key is None:
            key = _resolve_db_key_from_conn(self.db)
            self._db_key = key

        gen: int | None = None
        if key is not None:
            with _ENSURED_TABLES_LOCK:
                if key in _ENSURED_TABLES:
                    return
                gen = _ENSURED_TABLES_GEN

        self.db.execute("""
            CREATE TABLE IF NOT EXISTS review_schedule (
                memory_id TEXT PRIMARY KEY,
                retrieval_count INTEGER DEFAULT 0,
                interval_days REAL DEFAULT 1.0,
                next_review TEXT NOT NULL,
                last_reviewed TEXT,
                ease_factor REAL DEFAULT 2.5
            )
        """)
        self.db.commit()

        if key is not None and not bool(getattr(self.db, "in_transaction", False)):
            with _ENSURED_TABLES_LOCK:
                if _ENSURED_TABLES_GEN == gen:
                    if len(_ENSURED_TABLES) >= _ENSURED_TABLES_MAX:
                        _ENSURED_TABLES.clear()
                    _ENSURED_TABLES.add(key)

    def record_success(self, memory_id: str) -> None:
        """Record successful retrieval. Increase interval exponentially."""
        try:
            row = self.db.execute(
                "SELECT retrieval_count, interval_days, ease_factor FROM review_schedule WHERE memory_id = ?",
                (memory_id,),
            ).fetchone()

            state = (row[0], row[1], row[2]) if row else None
            new_rc, new_interval, new_ef = _compute_sm2_success(state)

            today = datetime.date.today()
            next_review = (
                today + datetime.timedelta(days=int(new_interval))
            ).isoformat()
            self.db.execute(
                """
                INSERT OR REPLACE INTO review_schedule
                (memory_id, retrieval_count, interval_days, next_review, last_reviewed, ease_factor)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                (
                    memory_id,
                    new_rc,
                    new_interval,
                    next_review,
                    today.isoformat(),
                    new_ef,
                ),
            )
            self.db.commit()
        except BaseException:
            try:
                self.db.rollback()
            except Exception:
                pass
            raise

    def record_success_batch(self, memory_ids: Sequence[str]) -> None:
        """Record multiple successful retrievals using chunked SELECT + single upsert + single COMMIT.

        Preserves exact SM-2 formula parity with sequential ``record_success()``
        calls, including duplicate IDs within ``memory_ids``. Empty input is a
        no-op with zero DB reads or writes. Bare ``str`` / ``bytes`` inputs are
        rejected with ``TypeError`` so they cannot be split into single-char IDs.
        """
        if isinstance(memory_ids, (str, bytes)):
            raise TypeError(
                "memory_ids must be a sequence of memory ID strings, not a bare str or bytes"
            )
        ids = [str(mid) for mid in memory_ids if mid is not None and str(mid)]
        if not ids:
            return

        unique_ids = list(dict.fromkeys(ids))
        states: dict[str, tuple[int, float, float]] = {}
        try:
            for i in range(0, len(unique_ids), _BATCH_CHUNK_SIZE):
                chunk = unique_ids[i : i + _BATCH_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = self.db.execute(
                    "SELECT memory_id, retrieval_count, interval_days, ease_factor "
                    f"FROM review_schedule WHERE memory_id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    states[str(r[0])] = (r[1], r[2], r[3])

            for mid in ids:
                states[mid] = _compute_sm2_success(states.get(mid))

            today = datetime.date.today()
            today_iso = today.isoformat()
            upsert_rows = [
                (
                    mid,
                    new_rc,
                    new_interval,
                    (today + datetime.timedelta(days=int(new_interval))).isoformat(),
                    today_iso,
                    new_ef,
                )
                for mid in unique_ids
                for new_rc, new_interval, new_ef in (states[mid],)
            ]
            self.db.executemany(
                """
                INSERT OR REPLACE INTO review_schedule
                (memory_id, retrieval_count, interval_days, next_review, last_reviewed, ease_factor)
                VALUES (?, ?, ?, ?, ?, ?)
            """,
                upsert_rows,
            )
            self.db.commit()
        except BaseException:
            try:
                self.db.rollback()
            except Exception:
                pass
            raise

    def record_failure(self, memory_id: str) -> None:
        """Record failed retrieval. Reset interval, decrease ease factor."""
        # Read current EF to apply SM-2 decrease
        row = self.db.execute(
            "SELECT ease_factor FROM review_schedule WHERE memory_id = ?", (memory_id,)
        ).fetchone()
        current_ef = row[0] if row else 2.5
        # SM-2: decrease EF by 0.2, minimum 1.3
        new_ef = max(current_ef - 0.2, 1.3)
        self.db.execute(
            """
            INSERT OR REPLACE INTO review_schedule
            (memory_id, retrieval_count, interval_days, next_review, last_reviewed, ease_factor)
            VALUES (?, 0, 1.0, ?, ?, ?)
        """,
            (
                memory_id,
                (datetime.date.today() + datetime.timedelta(days=1)).isoformat(),
                datetime.date.today().isoformat(),
                new_ef,
            ),
        )
        self.db.commit()

    def get_due_reviews(self, limit: int = 10) -> list[tuple[str, str, float, float]]:
        """Get memories that are due for review."""
        today = datetime.date.today().isoformat()
        return self.db.execute(
            """
            SELECT memory_id, next_review, interval_days, ease_factor
            FROM review_schedule
            WHERE next_review <= ?
            ORDER BY next_review
            LIMIT ?
        """,
            (today, limit),
        ).fetchall()

    def get_stats(self) -> dict[str, float | int]:
        """Get review statistics."""
        total_row = self.db.execute(
            "SELECT COUNT(*) FROM review_schedule"
        ).fetchone()
        due_row = self.db.execute(
            "SELECT COUNT(*) FROM review_schedule WHERE next_review <= ?",
            (datetime.date.today().isoformat(),),
        ).fetchone()
        avg_row = self.db.execute(
            "SELECT AVG(ease_factor) FROM review_schedule"
        ).fetchone()
        total = total_row[0] if total_row else 0
        due = due_row[0] if due_row else 0
        avg_ef = avg_row[0] if avg_row else None
        return {
            "total_scheduled": total,
            "due_for_review": due,
            "avg_ease_factor": round(avg_ef, 2) if avg_ef else 2.5,
        }

    def close(self) -> None:
        self.db.close()


if __name__ == "__main__":
    db_env = os.environ.get("MEMORY_DB_PATH")
    if db_env:
        db_path = Path(db_env)
    else:
        from infra.memory_config import get_memory_paths

        _, local_mem, _ = get_memory_paths()
        db_path = local_mem / "memory.db"

    sr = SpacedRepetition(db_path)
    stats = sr.get_stats()
    print("Spaced Repetition Stats:")
    print(f"  Total scheduled: {stats['total_scheduled']}")
    print(f"  Due for review: {stats['due_for_review']}")
    print(f"  Avg ease factor: {stats['avg_ease_factor']}")

    due = sr.get_due_reviews()
    if due:
        print("\nDue Reviews:")
        for memory_id, next_review, interval, ef in due:
            preview = memory_id[:50]
            print(
                f"  {memory_id}: next={next_review}, interval={interval:.1f}d, ef={ef:.1f}"
            )

    sr.close()
