#!/usr/bin/env python3
from __future__ import annotations

import logging
"""File-system lifecycle management for agentic-memory."""

logger = logging.getLogger(__name__)

# P0-9 fix (2026-06-23): renamed the file-system tier categories from
# "hot/warm/cold" to "fresh/consolidated/archived" to disambiguate
# from the DB-column tier model (hot/warm/cold) in ``assign_tier``.
# The two systems operate on different artifacts (DB row vs .md file)
# with different goals (search ranking vs storage cost) and previously
# shared names that caused confusion for maintainers.
#
# File-system stages:
#   Fresh        (<7 days):    Full-content files in sessions/, indexed at full resolution.
#   Consolidated  (7-90 days): Session logs consolidated into lessons/ summaries.
#   Archived     (>90 days):   Archived to archive/ as compressed bundles, excluded from FTS5.
# Pinned files (pinned: true in frontmatter) are never migrated or archived.

import os
import sys
import json
import datetime
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path.home() / ".config" / "agentic-memory"))
from infra.memory_common import parse_frontmatter, atomic_write
from infra.memory_config import get_memory_paths


def _iter_markdown_files(memory_dir: Path) -> Iterator[Path]:
    """Yield non-symlink ``*.md`` files under ``memory_dir`` deterministically.

    Uses iterative ``os.scandir`` with ``follow_symlinks=False`` so directory
    symlinks cannot cause traversal loops and symlinked files are skipped.
    Skips ``MEMORY.md`` directly. Still descends into ``archive/`` and
    ``global/`` without opening files so callers preserve skip counters.
    """
    stack: list[Path] = [memory_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            logger.debug("tier_migration: cannot scan %s: %s", current, exc)
            continue
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    subdirs.append(Path(entry.path))
                elif (
                    entry.name.endswith(".md")
                    and entry.name != "MEMORY.md"
                    and entry.is_file(follow_symlinks=False)
                ):
                    yield Path(entry.path)
            except OSError as exc:
                logger.debug("tier_migration: cannot stat %s: %s", entry.path, exc)
        # Push in reverse sorted order so stack.pop() yields ascending order.
        if subdirs:
            stack.extend(reversed(subdirs))


def get_note_date(metadata: dict, file_path: Path) -> datetime.date:
    """Return the note's date from frontmatter 'created' field, falling back to mtime."""
    created = metadata.get("created")
    if created:
        try:
            # Handle both date-only and datetime formats
            exp_str = str(created)
            if "T" in exp_str:
                return datetime.datetime.fromisoformat(exp_str).date()
            else:
                return datetime.date.fromisoformat(exp_str)
        except (ValueError, TypeError):
            pass
    try:
        # M26 fix: use UTC consistently. The previous call used the local
        # timezone, which made this function disagree with assign_tier
        # (which uses datetime.now(timezone.utc)) on the same wall-clock
        # second for any note whose mtime straddled midnight.
        return datetime.datetime.fromtimestamp(
            file_path.stat().st_mtime, tz=datetime.timezone.utc
        ).date()
    except (OSError, ValueError, AttributeError):
        return datetime.datetime.now(tz=datetime.timezone.utc).date()


def is_pinned(metadata: dict) -> bool:
    """Check if a note is pinned and should never be migrated."""
    return bool(metadata.get("pinned", False))


def _lookup_session_db_rows(
    db_path: Path, old_source_file: str, old_note_id: str
) -> list[dict[str, Any]] | None:
    """Read-only lookup of DB rows matching a session markdown file.

    Returns ``None`` on DB errors so callers fail closed instead of
    treating an unreadable database as "untracked".
    """
    import sqlite3

    if not db_path.exists():
        return []
    ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if not cols or "id" not in cols:
            return []
        has_source = "source_file" in cols
        has_tenant = "tenant_id" in cols
        has_importance = "importance" in cols
        has_tags = "tags" in cols
        has_deleted = "deleted_at" in cols
        has_pinned = "pinned" in cols

        sel = [
            "id",
            "tenant_id" if has_tenant else "'default'",
            "importance" if has_importance else "2",
            "tags" if has_tags else "'[]'",
            "deleted_at" if has_deleted else "NULL",
            "pinned" if has_pinned else "0",
        ]
        if has_source:
            where = "source_file = ? OR id = ?"
            params: tuple[str, ...] = (old_source_file, old_note_id)
        else:
            where = "id = ?"
            params = (old_note_id,)

        rows = conn.execute(
            f"SELECT {', '.join(sel)} FROM memories WHERE {where}",
            params,
        ).fetchall()
        result: list[dict[str, Any]] = []
        for rid, tenant_id, importance, tags_raw, deleted_at, pinned in rows:
            parsed_tags: list[str] | None = None
            if isinstance(tags_raw, str):
                try:
                    loaded = json.loads(tags_raw)
                    if isinstance(loaded, list):
                        parsed_tags = [str(t) for t in loaded]
                except (json.JSONDecodeError, TypeError, ValueError):
                    parsed_tags = None
            elif isinstance(tags_raw, list):
                parsed_tags = [str(t) for t in tags_raw]
            result.append(
                {
                    "id": str(rid),
                    "tenant_id": str(tenant_id) if tenant_id else "default",
                    "importance": int(importance) if importance is not None else 2,
                    "tags": parsed_tags,
                    "deleted_at": deleted_at,
                    "pinned": bool(pinned),
                }
            )
        return result
    except Exception as e:
        logger.warning(
            "consolidate_consolidated_sessions: DB lookup failed for %s: %s",
            old_note_id,
            e,
        )
        return None
    finally:
        if conn is not None:
            conn.close()


def _lesson_id_exists_in_db(db_path: Path, lesson_id: str) -> bool | None:
    """Return True if *lesson_id* exists in DB, False if absent, None on error."""
    import sqlite3

    if not db_path.exists():
        return False
    ro_uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if not cols or "id" not in cols:
            return False
        if "source_file" in cols:
            row = conn.execute(
                "SELECT 1 FROM memories WHERE id = ? OR source_file = ? LIMIT 1",
                (lesson_id, f"{lesson_id}.md"),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM memories WHERE id = ? LIMIT 1",
                (lesson_id,),
            ).fetchone()
        return row is not None
    except Exception as e:
        logger.warning(
            "consolidate_consolidated_sessions: DB collision check failed for %s: %s",
            lesson_id,
            e,
        )
        return None
    finally:
        if conn is not None:
            conn.close()


def _resolve_lesson_slug(
    title: str,
    note_date: datetime.date,
    lessons_dir: Path,
    resolved_db: Path,
) -> str | None:
    """Pick a non-colliding lesson slug checking disk and DB, or None on DB error."""
    try:
        from infra.config import get_config

        max_slug = int(get_config().save_max_slug_len)
    except Exception:
        max_slug = 128

    alt_lessons_dir: Path | None = None
    if resolved_db.exists():
        try:
            db_parent = resolved_db.resolve().parent
            if db_parent != lessons_dir.resolve().parent:
                alt_lessons_dir = db_parent / "lessons"
        except OSError:
            alt_lessons_dir = None

    def _is_available(candidate: str) -> bool | None:
        if (lessons_dir / f"{candidate}.md").exists():
            return False
        if alt_lessons_dir is not None and (alt_lessons_dir / f"{candidate}.md").exists():
            return False
        if resolved_db.exists():
            exists_in_db = _lesson_id_exists_in_db(resolved_db, f"lessons/{candidate}")
            if exists_in_db is None:
                return None
            if exists_in_db:
                return False
        return True

    def _with_suffix(suffix: str) -> str:
        budget = max(1, max_slug - len(suffix))
        return f"{title[:budget]}{suffix}"

    date_suffix = f"-session-{note_date.strftime('%Y%m%d')}"
    for candidate in (title, _with_suffix(date_suffix)):
        avail = _is_available(candidate)
        if avail is None:
            return None
        if avail:
            return candidate

    counter = 2
    while True:
        candidate = _with_suffix(f"{date_suffix}-{counter}")
        avail = _is_available(candidate)
        if avail is None:
            return None
        if avail:
            return candidate
        counter += 1


def _sync_consolidated_session_db(
    *,
    resolved_db: Path,
    old_rows: list[dict[str, Any]],
    title: str,
    lesson_body: str,
    fallback_tags: list[Any],
) -> bool:
    """Persist consolidated lesson via saga and retire old session row(s).

    Routes writes exclusively through ``save_memory`` (Rule 1) and
    ``soft_delete_note``/``hard_delete_note`` (Rule 14/19). Never unlinks
    the source session file unless the lesson persisted and the old row is
    no longer active in SQLite.
    """
    from memory_delete import hard_delete_note, soft_delete_note
    from save.pipeline import save_memory

    primary = old_rows[0]
    row_tenant = primary["tenant_id"]
    tags = primary["tags"] if primary["tags"] is not None else fallback_tags
    importance = primary["importance"] if primary["importance"] is not None else 2

    # Note: is_global=False is safe when resolved_db.parent == memory_dir
    # because db_path pins target_base inside save_memory._resolve_save_paths.
    saved_id = save_memory(
        lesson_body,
        category="lessons",
        title_slug=title,
        tags=tags,
        pinned=False,
        is_global=False,
        safety_wiring=False,
        db_path=str(resolved_db),
        importance=importance,
        tenant_id=row_tenant,
    )
    if not isinstance(saved_id, str) or not saved_id or saved_id.startswith("Error"):
        logger.warning(
            "consolidate_consolidated_sessions: save_memory failed for lessons/%s: %s",
            title,
            saved_id,
        )
        return False

    all_retired = True
    for row in old_rows:
        old_id = row["id"]
        if old_id == saved_id:
            continue
        row_tid = row["tenant_id"]
        try:
            if row["deleted_at"] is None:
                soft_ok = soft_delete_note(
                    resolved_db,
                    old_id,
                    deleted_by="tier_migration",
                    tenant_id=row_tid,
                )
                if not soft_ok:
                    logger.warning(
                        "consolidate_consolidated_sessions: soft_delete_note returned False for %s",
                        old_id,
                    )
                    all_retired = False
                    continue
            hard_ok = hard_delete_note(
                resolved_db,
                old_id,
                tenant_id=row_tid,
            )
            if not hard_ok:
                logger.warning(
                    "consolidate_consolidated_sessions: %s soft-deleted; hard_delete_note returned False",
                    old_id,
                )
        except ValueError as ve:
            logger.warning(
                "consolidate_consolidated_sessions: invalid note_id %s for delete: %s",
                old_id,
                ve,
            )
            all_retired = False
    return all_retired


def consolidate_consolidated_sessions(
    memory_dir: Path, dry_run: bool = False, db_path: Path | None = None
):
    """Consolidate session logs (7-90 days old) into lesson summaries.

    P0-9 fix (2026-06-23): renamed from ``consolidate_warm_sessions``
    to use the new file-system stage naming ("fresh/consolidated/
    archived") instead of the DB-tier names ("hot/warm/cold").

    When ``db_path`` (or ``memory_dir / 'memory.db'``) exists and tracks
    a consolidated session, persists the lesson via ``save_memory`` (Rule 1)
    and retires the old ``sessions/`` DB row via ``soft_delete_note`` +
    ``hard_delete_note`` so SQLite and disk stay in sync with zero
    ``missing_md_file`` warnings.
    """
    today = datetime.date.today()
    sessions_dir = memory_dir / "sessions"
    lessons_dir = memory_dir / "lessons"
    resolved_db = Path(db_path) if db_path is not None else memory_dir / "memory.db"
    if not dry_run:
        lessons_dir.mkdir(parents=True, exist_ok=True)

    if not sessions_dir.exists():
        return

    consolidated_count = 0
    for session_file in sessions_dir.glob("*.md"):
        try:
            content = session_file.read_text(encoding="utf-8", errors="ignore")
        except Exception as e:
            logger.warning("consolidate_consolidated_sessions failed: %s", e)
            continue

        metadata, body = parse_frontmatter(content)
        note_date = get_note_date(metadata, session_file)
        age_days = (today - note_date).days

        if age_days < 7 or age_days > 90:
            continue

        if is_pinned(metadata):
            continue

        # Create a lesson summary from the session
        title = session_file.stem
        old_note_id = f"sessions/{title}"
        old_source_file = f"sessions/{title}.md"
        old_rows = (
            _lookup_session_db_rows(resolved_db, old_source_file, old_note_id)
            if resolved_db.exists()
            else []
        )
        if old_rows is None:
            logger.warning(
                "consolidate_consolidated_sessions: skipping %s due to DB lookup error",
                old_note_id,
            )
            continue
        if any(row["pinned"] for row in old_rows):
            continue

        if old_rows and resolved_db.exists():
            try:
                if resolved_db.resolve().parent != memory_dir.resolve():
                    logger.warning(
                        "consolidate_consolidated_sessions: resolved_db.parent (%s) != memory_dir (%s); save_memory uses db_path.parent with is_global=False",
                        resolved_db.resolve().parent,
                        memory_dir.resolve(),
                    )
            except OSError:
                pass

        lesson_slug = _resolve_lesson_slug(title, note_date, lessons_dir, resolved_db)
        if lesson_slug is None:
            logger.warning(
                "consolidate_consolidated_sessions: skipping %s due to DB collision check error",
                old_note_id,
            )
            continue

        lesson_body = (
            f"# Consolidated Session: {title}\n\n"
            f"*Consolidated on {today.isoformat()} from session dated {note_date.isoformat()}*\n\n"
            f"{body}\n"
        )
        lesson_content = f"""---
created: {datetime.datetime.now().isoformat()}
updated: {datetime.datetime.now().isoformat()}
tags: {json.dumps(metadata.get("tags", []))}
pinned: false
importance: 2
---

{lesson_body}"""
        lesson_file = lessons_dir / f"{lesson_slug}.md"
        if not dry_run:
            try:
                if old_rows:
                    retired = _sync_consolidated_session_db(
                        resolved_db=resolved_db,
                        old_rows=old_rows,
                        title=lesson_slug,
                        lesson_body=lesson_body,
                        fallback_tags=metadata.get("tags", []),
                    )
                    if not retired:
                        continue
                    if session_file.exists():
                        session_file.unlink()
                    consolidated_count += 1
                else:
                    temp_file = lesson_file.with_suffix(".md.tmp")
                    temp_file.write_text(lesson_content, encoding="utf-8")
                    os.replace(str(temp_file), str(lesson_file))
                    session_file.unlink()
                    consolidated_count += 1
            except Exception as e:
                print(f"  Warning: Failed to consolidate {session_file}: {e}")
        else:
            consolidated_count += 1

    if consolidated_count > 0:
        print(
            f"  Consolidated {consolidated_count} session logs into lessons/ (dry_run={dry_run})"
        )


_FM_READ_CHUNK = 1024
_PRUNED_TOP_DIRS = frozenset(("archive", "global"))
_ASCII_WS_BYTES = frozenset((32, 9, 10, 13, 11, 12, 28, 29, 30, 31))
_ASCII_HWS_BYTES = frozenset((32, 9, 11, 12, 28, 29, 30, 31))


def _scan_frontmatter_end_bytes(
    buf: bytes | bytearray, search_from: int = 0
) -> tuple[int | None, int]:
    """Scan ``buf`` for the closing frontmatter delimiter.

    Returns ``(result, next_search_from)`` where:
      * ``result > 0``: byte offset immediately past the closing delimiter line.
      * ``result == 0``: definitely no frontmatter (caller should stop reading).
      * ``result is None`` and ``next_search_from == -1``: ambiguous/edge case;
        caller should read remaining bytes once and fall back to full parsing.
      * ``result is None`` and ``next_search_from >= 0``: incomplete buffer;
        caller should read another chunk and resume with ``search_from=next_search_from``.
    """
    n = len(buf)
    if search_from > 0:
        cur = search_from
    else:
        start_idx = 3 if buf.startswith(b"\xef\xbb\xbf") else 0
        while start_idx < n and buf[start_idx] in _ASCII_WS_BYTES:
            start_idx += 1
        if start_idx >= n:
            return None, 0
        if buf[start_idx] >= 0x80:
            # Decode a small prefix so emoji/CJK/em-dash notes bail out in O(1)
            # instead of reading and rescanning the entire file.
            prefix = bytes(buf[start_idx : start_idx + 64]).decode(
                "utf-8", errors="ignore"
            )
            if not prefix:
                return None, (-1 if n - start_idx >= 64 else 0)
            if not prefix[0].isspace() and prefix[0] != "-":
                return 0, 0
            return None, -1
        if start_idx + 3 > n:
            return None, 0
        if buf[start_idx : start_idx + 3] != b"---":
            return 0, 0
        pos = start_idx + 3
        while pos < n and buf[pos] in _ASCII_HWS_BYTES:
            pos += 1
        if pos >= n:
            return None, 0
        if buf[pos] >= 0x80:
            return None, -1
        if buf[pos] == 13:
            pos += 1
            if pos >= n:
                return None, 0
            if buf[pos] != 10:
                return None, -1
        if buf[pos] != 10:
            return 0, 0
        pos += 1
        if pos >= n:
            return None, 0
        if buf[pos] in _ASCII_WS_BYTES or buf[pos] >= 0x80:
            return None, -1
        cur = pos

    while True:
        idx = buf.find(b"\n---", cur)
        if idx == -1:
            return None, max(cur, n - 4)
        after = idx + 4
        j = after
        while j < n and buf[j] in _ASCII_HWS_BYTES:
            j += 1
        if j >= n:
            return None, idx
        b = buf[j]
        if b >= 0x80:
            return None, -1
        if b == 10:
            return j + 1, j + 1
        if b == 13:
            if j + 1 >= n:
                return None, idx
            if buf[j + 1] == 10:
                return j + 2, j + 2
            if buf[j + 1] >= 0x80 or buf[j + 1] in _ASCII_WS_BYTES:
                return None, -1
        cur = after


def _find_frontmatter_end_bytes(
    buf: bytes | bytearray, search_from: int = 0
) -> int | None:
    """Return byte offset past the closing frontmatter delimiter, 0 if no frontmatter, or None if incomplete/fallback."""
    end, _ = _scan_frontmatter_end_bytes(buf, search_from)
    return end


def _scan_eligible_md_files(
    memory_dir: Path,
) -> tuple[list[tuple[str, str, str]], int]:
    """Walk ``memory_dir`` via ``os.scandir``, pruning top-level ``archive`` and ``global``.

    Returns ``(entries, pruned_top_dir_count)`` where each entry is
    ``(abs_path, rel_posix, top_dir)`` in deterministic sorted order.
    Symlinked directories are not followed (matching ``Path.rglob``).
    """
    root_str = os.fspath(memory_dir)
    entries: list[tuple[str, str, str]] = []
    pruned_top_dirs = 0
    stack: list[tuple[str, str, str, int]] = [(root_str, "", "", 0)]

    while stack:
        cur_dir, prefix, top_dir, depth = stack.pop()
        subdirs: list[tuple[str, str, str, int]] = []
        files: list[tuple[str, str, str]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    name = entry.name
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        if depth == 0 and name in _PRUNED_TOP_DIRS:
                            pruned_top_dirs += 1
                            continue
                        rel = f"{prefix}{name}/" if prefix else f"{name}/"
                        child_top = name if depth == 0 else top_dir
                        subdirs.append((entry.path, rel, child_top, depth + 1))
                        continue
                    if name == "MEMORY.md" or not name.endswith(".md"):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    rel_posix = f"{prefix}{name}" if prefix else name
                    files.append((entry.path, rel_posix, top_dir))
        except OSError as exc:
            logger.debug("tier_migration: cannot scan %s: %s", cur_dir, exc)
            continue
        if files:
            files.sort(key=lambda item: item[1])
            entries.extend(files)
        if subdirs:
            subdirs.sort(key=lambda item: item[1], reverse=True)
            stack.extend(subdirs)

    return entries, pruned_top_dirs


def archive_cold_files(memory_dir: Path, dry_run: bool = False):
    """Archive cold files (>90 days) to gzip bundles, replacing originals with stubs.

    Top-level ``archive/`` and ``global/`` directories are pruned during the
    scan without descending into them. Each pruned top-level directory adds
    ``+1`` to ``skipped`` and ``skip_reasons["archive_or_global"]`` even when
    empty or containing only ``.md.gz`` bundles.
    """
    import gzip

    today = datetime.date.today()
    archive_dir = memory_dir / "archive"
    stats: dict[str, Any] = {
        "archived": 0,
        "skipped": 0,
        "pinned_protected": 0,
        "skip_reasons": {
            "not_cold": 0,
            "binary": 0,
            "archive_or_global": 0,
            "already_archived": 0,
        },
        "arc_evictions_recorded": 0,
    }
    bundles: dict[str, Any] = {}

    # P0 fix #4: open the ARC cache up front so each archive can
    # record an eviction in arc_ghosts. Best-effort: a missing or
    # corrupt ARC cache must not break the tier migration. We close
    # the cache in the `finally` so a long migration still gets a
    # clean shutdown.
    arc_cache = None
    if not dry_run:
        try:
            db_path = memory_dir / "memory.db"
            if db_path.exists():
                from infra.arc_cache import ARCCache

                arc_cache = ARCCache(db_path)
        except Exception as e:
            logger.warning("archive_cold_files failed: %s", e)
            arc_cache = None
    try:
        md_entries, pruned_top_dirs = _scan_eligible_md_files(memory_dir)
        if pruned_top_dirs:
            stats["skipped"] += pruned_top_dirs
            stats["skip_reasons"]["archive_or_global"] += pruned_top_dirs

        for entry_path, rel_posix, top_dir in md_entries:
            # Single-pass open: binary null-byte check + frontmatter header read
            # in one file handle; read/decode body only when archiving (!dry_run).
            try:
                with open(entry_path, "rb") as f:
                    raw_chunk = f.read(_FM_READ_CHUNK)
                    if b"\x00" in raw_chunk[:1024]:
                        stats["skipped"] += 1
                        stats["skip_reasons"]["binary"] += 1
                        continue
                    eof = len(raw_chunk) < _FM_READ_CHUNK
                    raw = bytearray(raw_chunk)
                    header_end, resume_at = _scan_frontmatter_end_bytes(raw, 0)
                    while header_end is None and resume_at != -1 and not eof:
                        chunk = f.read(_FM_READ_CHUNK)
                        if not chunk:
                            eof = True
                            break
                        raw.extend(chunk)
                        header_end, resume_at = _scan_frontmatter_end_bytes(
                            raw, resume_at
                        )
                    if header_end == 0:
                        metadata: dict[str, Any] = {}
                        body = ""
                        need_full_parse = not dry_run
                    elif header_end is not None:
                        header_text = raw[:header_end].decode("utf-8", errors="ignore")
                        if "\r" in header_text:
                            header_text = header_text.replace("\r\n", "\n").replace("\r", "\n")
                        metadata, body = parse_frontmatter(header_text)
                        need_full_parse = not dry_run
                    else:
                        # Ambiguous opener/closer (e.g., blank line after opener,
                        # non-ASCII whitespace, \r + whitespace) or EOF without a
                        # trailing newline after closing '---': read once & full parse.
                        if not eof:
                            rest = f.read()
                            if rest:
                                raw.extend(rest)
                            eof = True
                        full_text = raw.decode("utf-8", errors="ignore")
                        if "\r" in full_text:
                            full_text = full_text.replace("\r\n", "\n").replace("\r", "\n")
                        metadata, body = parse_frontmatter(full_text)
                        need_full_parse = False

                    if is_pinned(metadata):
                        stats["pinned_protected"] += 1
                        continue
                    # Already archived?
                    if metadata.get("archived"):
                        stats["skipped"] += 1
                        stats["skip_reasons"]["already_archived"] += 1
                        continue
                    md_file: Path | None = None
                    created = metadata.get("created")
                    note_date: datetime.date | None = None
                    if created:
                        try:
                            exp_str = str(created)
                            note_date = (
                                datetime.datetime.fromisoformat(exp_str).date()
                                if "T" in exp_str
                                else datetime.date.fromisoformat(exp_str)
                            )
                        except (ValueError, TypeError):
                            note_date = None
                    if note_date is None:
                        md_file = Path(entry_path)
                        note_date = get_note_date(metadata, md_file)
                    age_days = (today - note_date).days
                    if age_days <= 90:
                        stats["skipped"] += 1
                        stats["skip_reasons"]["not_cold"] += 1
                        continue
                    if not dry_run and need_full_parse:
                        if not eof:
                            rest = f.read()
                            if rest:
                                raw.extend(rest)
                        full_text = raw.decode("utf-8", errors="ignore")
                        if "\r" in full_text:
                            full_text = full_text.replace("\r\n", "\n").replace("\r", "\n")
                        metadata, body = parse_frontmatter(full_text)
            except OSError as exc:
                logger.debug("tier_migration: cannot read %s: %s", entry_path, exc)
                stats["skipped"] += 1
                continue
            except UnicodeDecodeError:
                stats["skipped"] += 1
                continue

            # Replace original with stub and build gzip bundle entry when applying.
            if not dry_run:
                tags = metadata.get("tags", [])
                tag_str = ", ".join(tags) if isinstance(tags, list) else str(tags)
                stem = rel_posix.rsplit("/", 1)[-1][:-3]
                entry = (
                    f"# {stem}\n\n"
                    f"Tags: {tag_str}\n"
                    f"{body}\n\n"
                    f"---\n"
                    f"Source: {rel_posix}\n"
                    f"Archived: {today.isoformat()}\n"
                    f"Age: {age_days} days\n"
                )
                bundle_key = top_dir if top_dir else "misc"
                bundles.setdefault(bundle_key, []).append(entry)
                if md_file is None:
                    md_file = Path(entry_path)
                stub = (
                    f"---\n"
                    f"archived: true\n"
                    f"created: {metadata.get('created', today.isoformat())}\n"
                    f"tags: {tag_str}\n"
                    f"---\n\n"
                    f"(archived stub)\n"
                )
                md_file.write_text(stub, encoding="utf-8")
            # P0 fix #4: record this eviction in the ARC ghost list so
            # the next compute_eviction_pressure() call sees it.
            # The stem-based id mirrors the `id` column convention
            # used by other memory subsystems (category/file_stem).
            if arc_cache is not None:
                try:
                    memory_id = rel_posix[:-3]
                    # Use the bundle_key as the tier label (sessions,
                    # lessons, decisions, etc.) so the ARC stats can
                    # show which categories are getting archived.
                    arc_cache.record_eviction(memory_id, top_dir if top_dir else "misc")
                    stats["arc_evictions_recorded"] += 1
                except Exception as e:
                    # ARC recording is best-effort; never break the
                    # eviction run on a telemetry error.
                    logger.warning("archive_cold_files failed: %s", e)
            stats["archived"] += 1
        # Write gzip bundles
        if not dry_run and bundles:
            archive_dir.mkdir(parents=True, exist_ok=True)
            for bundle_key, entries in bundles.items():
                bundle_file = (
                    archive_dir / f"{bundle_key}_{today.strftime('%Y%m%d')}.md.gz"
                )
                gz_payload = gzip.compress(("\n".join(entries) + "\n").encode("utf-8"))
                atomic_write(bundle_file, gz_payload)
        # Recompute eviction pressure so the next memory_arc_stats
        # call reflects the just-recorded evictions.
        if arc_cache is not None and stats["arc_evictions_recorded"] > 0:
            try:
                arc_cache.compute_eviction_pressure()
            except Exception as e:
                logger.warning("archive_cold_files failed: %s", e)
    finally:
        if arc_cache is not None:
            try:
                arc_cache.close()
            except Exception as e:
                logger.warning("archive_cold_files failed: %s", e)
    return stats


def sync_db_tiers(
    memory_dir: Path,
    dry_run: bool = False,
    *,
    db_path: Path | None = None,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Sync ``memories.tier`` ('hot', 'warm', 'cold') in SQLite during tier migration.

    Uses ``self_directed.py`` importance scoring weights, recency decay, and
    thresholds so DB tier classification stays consistent across both modules.
    Pinned memories are never classified below ``'warm'``. Existing ``NULL``
    (or stale) ``tier`` values are reclassified when ``dry_run=False``.

    All writes route through ``save.pipeline.update_memory_columns_batch``
    (Rule 1 compliant) and never delete memories (Rule 19). Dry-run opens the
    DB read-only and performs zero writes.
    """
    import json
    import math
    import sqlite3
    import time

    resolved_db = Path(db_path) if db_path is not None else memory_dir / "memory.db"
    stats: dict[str, Any] = {
        "evaluated": 0,
        "changed": 0,
        "null_classified": 0,
        "by_tier": {"hot": 0, "warm": 0, "cold": 0},
        "dry_run": bool(dry_run),
        "db_path": str(resolved_db),
    }
    if not resolved_db.exists():
        stats["skipped_reason"] = "db_not_found"
        return stats

    safe_batch = max(1, int(batch_size))
    conn: sqlite3.Connection | None = None
    try:
        if dry_run:
            ro_uri = f"{resolved_db.resolve().as_uri()}?mode=ro"
            conn = sqlite3.connect(ro_uri, uri=True, timeout=30.0)
        else:
            conn = sqlite3.connect(str(resolved_db), timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")

        cols = {
            row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if not cols:
            stats["skipped_reason"] = "missing_memories_table"
            return stats
        if "tier" not in cols:
            stats["skipped_reason"] = "missing_tier_column"
            return stats

        from self_directed import (
            _W_ACCESS,
            _W_PINNED,
            _W_RECENCY,
            _W_SUCCESS,
            _assign_tier,
            _parse_ts_to_epoch,
        )

        sel_cols = ["id", "tier"]
        has_access = "access_count" in cols
        has_success = "success_score" in cols
        has_updated = "updated_at" in cols
        has_pinned = "pinned" in cols
        has_created = "created_at" in cols
        has_metadata = "metadata" in cols
        has_deleted = "deleted_at" in cols

        sel_cols.append("access_count" if has_access else "0")
        sel_cols.append("success_score" if has_success else "0.0")
        sel_cols.append("updated_at" if has_updated else "NULL")
        sel_cols.append("pinned" if has_pinned else "0")
        sel_cols.append("created_at" if has_created else "NULL")
        sel_cols.append("metadata" if has_metadata else "NULL")

        where_sql = " WHERE deleted_at IS NULL" if has_deleted else ""
        rows = conn.execute(
            f"SELECT {', '.join(sel_cols)} FROM memories{where_sql}"
        ).fetchall()

        now = time.time()
        updates_by_tier: dict[str, list[str]] = {"hot": [], "warm": [], "cold": []}

        for (
            memory_id,
            current_tier,
            access_count,
            success_score,
            updated_at,
            pinned,
            created_at,
            metadata_json,
        ) in rows:
            acc = access_count or 0
            succ = success_score or 0.0
            access_score = min(1.0, math.log1p(max(0, acc)) / math.log1p(10))
            success_norm = max(0.0, min(1.0, float(succ)))

            ts = updated_at or created_at
            epoch = _parse_ts_to_epoch(ts, now - 365 * 86400)
            age_days = max(0.0, (now - epoch) / 86400)

            half_life = 180.0
            if metadata_json:
                try:
                    meta = json.loads(metadata_json or "{}")
                    if isinstance(meta, dict):
                        adaptive_hl = meta.get("adaptive_halflife_days")
                        if adaptive_hl is not None:
                            parsed_hl = float(adaptive_hl)
                            if parsed_hl > 0:
                                half_life = parsed_hl
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass

            recency_score = math.exp(-0.693 * age_days / half_life)
            pinned_score = 1.0 if pinned else 0.0
            importance = max(
                0.0,
                min(
                    1.0,
                    _W_ACCESS * access_score
                    + _W_SUCCESS * success_norm
                    + _W_RECENCY * recency_score
                    + _W_PINNED * pinned_score,
                ),
            )
            new_tier = _assign_tier(importance)
            if pinned and new_tier == "cold":
                new_tier = "warm"

            stats["evaluated"] += 1
            stats["by_tier"][new_tier] += 1
            if new_tier != current_tier:
                stats["changed"] += 1
                if current_tier is None:
                    stats["null_classified"] += 1
                updates_by_tier[new_tier].append(memory_id)

        if not dry_run and stats["changed"] > 0:
            from save.pipeline import update_memory_columns_batch

            updated_total = 0
            for target_tier, ids in updates_by_tier.items():
                if not ids:
                    continue
                for start in range(0, len(ids), safe_batch):
                    chunk = ids[start : start + safe_batch]
                    updated_total += update_memory_columns_batch(
                        conn,
                        chunk,
                        {"tier": target_tier},
                        require_not_deleted=has_deleted,
                    )
            conn.commit()
            stats["updated"] = updated_total
        else:
            stats["updated"] = 0
    finally:
        if conn is not None:
            conn.close()

    return stats


def run_tier_migration(memory_dir: Path, dry_run: bool = False, db_path: Path | None = None):
    """Run full tier migration: consolidate warm, archive cold, sync DB tiers."""
    print(f"Running tier migration on {memory_dir}... (dry_run={dry_run})")

    consolidate_consolidated_sessions(memory_dir, dry_run, db_path=db_path)
    stats = archive_cold_files(memory_dir, dry_run)
    tier_stats = sync_db_tiers(memory_dir, dry_run=dry_run, db_path=db_path)

    print(f"=== Tier Migration Report {'[DRY RUN]' if dry_run else ''} ===")
    print("  Hot  (<7 days):     N/A (unchanged)")
    print("  Warm (7-90 days):   Consolidated to lessons/")
    print(
        f"  Cold (>90 days):    {stats['archived']} archived, {stats['skipped']} skipped"
    )
    print(f"  Pinned (protected): {stats['pinned_protected']}")
    print(
        f"  DB tier sync:       evaluated={tier_stats['evaluated']} "
        f"changed={tier_stats['changed']} "
        f"null_classified={tier_stats['null_classified']} "
        f"updated={tier_stats.get('updated', 0)}"
    )
    if stats.get("arc_evictions_recorded", 0) > 0:
        print(
            f"  ARC evictions:      {stats['arc_evictions_recorded']} (recorded in arc_ghosts)"
        )
    return {"cold": stats, "tier_sync": tier_stats}


def prune_superseded(
    memory_dir: Path, older_than_days: int = 30, dry_run: bool = False
):
    """Prune old superseded notes to gzip bundles, replacing with stubs."""
    import gzip

    today = datetime.date.today()
    archive_dir = memory_dir / "archive"
    if not dry_run:
        archive_dir.mkdir(parents=True, exist_ok=True)
    stats: dict[str, Any] = {
        "pruned": 0,
        "skipped": 0,
        "pinned_protected": 0,
        "skip_reasons": {"not_old_enough": 0, "not_superseded": 0, "already_pruned": 0},
    }
    bundles: dict[str, Any] = {}
    for md_file in _iter_markdown_files(memory_dir):
        try:
            rel = md_file.relative_to(memory_dir)
        except ValueError:
            stats["skipped"] += 1
            continue
        if rel.parts[0] in ("archive", "global"):
            stats["skipped"] += 1
            continue
        try:
            content = md_file.read_text(encoding="utf-8", errors="ignore")
        except (OSError, UnicodeDecodeError):
            stats["skipped"] += 1
            continue
        metadata, body = parse_frontmatter(content)
        if is_pinned(metadata):
            stats["skipped"] += 1
            stats["pinned_protected"] += 1
            stats["skip_reasons"]["not_superseded"] += 1
            continue
        # Already pruned?
        if metadata.get("pruned"):
            stats["skipped"] += 1
            stats["skip_reasons"]["already_pruned"] += 1
            continue
        # Must have valid_to and superseded_by
        valid_to_str = metadata.get("valid_to")
        superseded_by = metadata.get("superseded_by")
        if not valid_to_str or not superseded_by:
            stats["skipped"] += 1
            stats["skip_reasons"]["not_superseded"] += 1
            continue
        try:
            valid_to = datetime.date.fromisoformat(str(valid_to_str))
        except (ValueError, TypeError):
            stats["skipped"] += 1
            stats["skip_reasons"]["not_superseded"] += 1
            continue
        age_days = (today - valid_to).days
        if age_days <= older_than_days:
            stats["skipped"] += 1
            stats["skip_reasons"]["not_old_enough"] += 1
            continue
        # Prune: archive body, replace with stub
        tags = metadata.get("tags", [])
        tag_str = ", ".join(tags) if isinstance(tags, list) else str(tags)
        entry = (
            f"# {md_file.stem}\n\n"
            f"Tags: {tag_str}\n"
            f"{body}\n\n"
            f"---\n"
            f"Source: {rel}\n"
            f"Pruned: {today.isoformat()}\n"
            f"Superseded by: {superseded_by}\n"
        )
        bundle_key = f"{rel.parts[0]}_pruned" if len(rel.parts) > 1 else "misc_pruned"
        bundles.setdefault(bundle_key, []).append(entry)
        if not dry_run:
            stub = (
                f"---\n"
                f"pruned: true\n"
                f"pruned_to: archive/{bundle_key}_{today.strftime('%Y%m%d')}.md.gz\n"
                f"pruned_at: {today.isoformat()}\n"
                f"created: {metadata.get('created', today.isoformat())}\n"
                f"tags: {tag_str}\n"
                f"---\n\n"
                f"(pruned stub)\n"
            )
            md_file.write_text(stub, encoding="utf-8")
        stats["pruned"] += 1
    # Write gzip bundles
    if not dry_run:
        for bundle_key, entries in bundles.items():
            bundle_file = archive_dir / f"{bundle_key}_{today.strftime('%Y%m%d')}.md.gz"
            gz_payload = gzip.compress(("\n".join(entries) + "\n").encode("utf-8"))
            atomic_write(bundle_file, gz_payload)
    return stats


def migrate_to_cold(memory_dir: Path, dry_run: bool = False):
    """Migrate cold-tier files (>90 days) to gzip archive bundles.

    Alias for ``archive_cold_files`` to provide a verb-form name
    that pairs naturally with the lifecycle stages:
    ``consolidate_consolidated_sessions`` / ``migrate_to_cold``.
    """
    return archive_cold_files(memory_dir, dry_run=dry_run)


def assign_tier(importance: int, pinned: bool, last_accessed, created_at) -> str:
    """Assign a hot/warm/cold tier for DB-backed memories.

    M25 fix: this is the DB-column tier model (3 buckets: hot/warm/cold)
    used by the `tier` column in the memories table. It is distinct
    from the file-system tier model at the top of this module (warm = 7
    to 90 days, cold = 90+ days) which governs gzip-on-archive of
    .md files. The two systems coexist because they operate on different
    artifacts (DB row vs .md file) with different goals (search ranking
    vs storage cost).

    DB-tier rules:
      - hot:  pinned OR importance >= 4 OR accessed within 7 days
      - warm: importance >= 3 OR accessed within 30 days
      - cold: everything else
    """
    from datetime import datetime, timezone

    if pinned or importance >= 4:
        return "hot"
    now = datetime.now(timezone.utc)
    ref = last_accessed or created_at
    if ref:
        try:
            ref_ts = datetime.fromisoformat(str(ref))
            if ref_ts.tzinfo is None:
                ref_ts = ref_ts.replace(tzinfo=timezone.utc)
            age_days = (now - ref_ts).total_seconds() / 86400.0
        except (ValueError, TypeError):
            age_days = 999
    else:
        age_days = 999
    if age_days <= 7:
        return "hot"
    if age_days <= 30 or importance >= 3:
        return "warm"
    return "cold"


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Tier migration for agentic-memory")
    parser.add_argument(
        "path", nargs="?", help="Path to memory directory (default: current project)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without making changes",
    )
    args = parser.parse_args()
    if args.path:
        memory_dir = Path(args.path)
    else:
        _, memory_dir, _ = get_memory_paths()
    env_db = os.environ.get("MEMORY_DB_PATH")
    db_path = Path(env_db) if env_db else memory_dir / "memory.db"
    run_tier_migration(memory_dir, args.dry_run, db_path=db_path)


# P0-9 fix (2026-06-23): backward-compat aliases for the renamed
# functions. The old ``hot/warm/cold`` names referred to file-system
# stages; the new ``fresh/consolidated/archived`` names are the
# preferred API. These aliases keep existing callers working.
consolidate_warm_sessions = consolidate_consolidated_sessions
