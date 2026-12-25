"""Shared utilities for CRDT field and note-level merge."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)


def resolve_safe_source_path(
    memory_root: str | Path,
    source_file: str,
    *,
    ensure_md: bool = False,
) -> Path:
    """Resolve *source_file* strictly beneath *memory_root*.

    Rejects empty strings, NUL bytes, backslashes, absolute paths, Windows
    drive prefixes, ``..`` segments, and symlinks (live or dangling) that
    resolve outside *memory_root* or to *memory_root* itself.
    """
    if not isinstance(source_file, str):
        raise ValueError("source_file must be a string")
    raw = source_file.strip()
    if not raw or "\x00" in raw or "\\" in raw:
        raise ValueError("Invalid source_file path")
    if raw.startswith("/") or Path(raw).is_absolute():
        raise ValueError("Absolute source_file path is forbidden")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raise ValueError("Drive-qualified source_file path is forbidden")

    rel_candidate = f"{raw}.md" if ensure_md and not raw.endswith(".md") else raw
    rel_path = Path(rel_candidate)
    if rel_path.is_absolute() or ".." in rel_path.parts or rel_path.parts in ((), (".",)):
        raise ValueError("Traversal source_file path is forbidden")

    root_resolved = Path(memory_root).resolve()
    resolved = (root_resolved / rel_path).resolve()
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError("source_file escapes memory root")
    return resolved


def _write_note_markdown_file(
    db_path: str | Path | None,
    note_id: str,
    content: str,
    conn: AnyConnection,
    *,
    expected_existing: str | None = None,
) -> None:
    """Write merged CRDT content to the note's markdown file.

    This is the shared .md write path used by both field-level CRDT
    (``crdt_field._finalize_crdt_save``) and note-level CRDT
    (``crdt_merge._write_merged_markdown``).

    Enforces memory-root containment (SEC-003) and passes
    ``expected_existing`` to ``safe_atomic_write`` so concurrent edits
    are preserved in ``.conflict-*`` files (Rule 10).

    Best-effort: if the write fails (e.g. disk full, permission error),
    we log and return — the DB write is the source of truth and the .md
    can be regenerated later via ``recover_orphan_files`` or the next save.
    """
    if db_path is None:
        logger.debug(
            "crdt: no db_path provided; skipping .md write for %s",
            note_id,
        )
        return
    try:
        row = conn.execute(
            "SELECT source_file FROM tenant_memories WHERE id=?",
            (note_id,),
        ).fetchone()
        if not row or not row[0]:
            logger.debug(
                "crdt: note %s has no source_file; skipping .md write",
                note_id,
            )
            return
        memory_root = Path(db_path).parent
        try:
            md_path = resolve_safe_source_path(
                memory_root, str(row[0]), ensure_md=True
            )
        except ValueError as path_exc:
            logger.warning(
                "crdt: rejected unsafe source_file for %s: %s",
                note_id,
                path_exc,
            )
            return

        effective_expected = expected_existing
        if effective_expected is None:
            logger.warning(
                "crdt: _write_note_markdown_file called for %s without pre-merge expected_existing snapshot; "
                "falling back to immediate read (narrower conflict window)",
                note_id,
            )
            if md_path.exists():
                try:
                    effective_expected = md_path.read_text(encoding="utf-8")
                except Exception as read_exc:
                    logger.warning(
                        "crdt: failed to snapshot existing .md %s for conflict check: %s",
                        md_path,
                        read_exc,
                    )
            else:
                effective_expected = ""

        body: str = content
        try:
            from save_pipeline import _build_memory_file

            category_str = note_id.split("/", 1)[0] if "/" in note_id else "imported"
            slug = note_id.split("/", 1)[-1]
            markdown, _fm, _now, _md = _build_memory_file(
                content,
                category_str,
                slug,
                tags_list=[],
                pinned=False,
            )
            body = markdown
        except Exception as build_exc:
            logger.debug(
                "crdt: _build_memory_file failed (%s); falling back to raw content",
                build_exc,
            )
            body = content
        from infra.memory_common import safe_atomic_write

        try:
            _ok, conflict_path = safe_atomic_write(
                md_path,
                body,
                encoding="utf-8",
                expected_existing=effective_expected,
            )
            if conflict_path is not None:
                logger.warning(
                    "crdt: concurrent .md edit preserved at %s", conflict_path
                )
            logger.info("crdt: wrote merged content to %s", md_path)
        except Exception as write_exc:
            logger.warning(
                "crdt: failed to write merged .md %s: %s. "
                "Run --recover-orphan-files to regenerate.",
                md_path,
                write_exc,
            )
    except Exception as outer_exc:
        logger.warning(
            "crdt: _write_note_markdown_file failed for %s: %s",
            note_id,
            outer_exc,
        )
