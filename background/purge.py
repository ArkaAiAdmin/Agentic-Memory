#!/usr/bin/env python3
"""Purge auto-save entries.

Extracted from auto_save.py in Phase 3.
"""
from __future__ import annotations

import datetime
import hashlib
import inspect
import logging
import shutil
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)


def _validate_tenant_id(tenant_id: str) -> str:
    from infra.gdpr import validate_tenant_id

    return validate_tenant_id(tenant_id)


def _table_exists(db: sqlite3.Connection, table_name: str) -> bool:
    try:
        return (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


def _active_legal_hold_hashes(db: sqlite3.Connection, tenant_id: str) -> set[str]:
    if not _table_exists(db, "gdpr_legal_holds"):
        return set()
    try:
        rows = db.execute(
            "SELECT data_subject_hash FROM gdpr_legal_holds "
            "WHERE tenant_id = ? AND status = 'active' "
            "AND (expires_at IS NULL OR datetime(expires_at) IS NULL OR datetime(expires_at) > datetime('now'))",
            (tenant_id,),
        ).fetchall()
        return {str(r[0]) for r in rows if r and r[0]}
    except sqlite3.Error as exc:
        logger.warning("purge_auto_saves: legal hold lookup failed: %s", exc)
        raise


def _subject_matches_hold(
    db: sqlite3.Connection,
    db_path: Path,
    tenant_id: str,
    subject_sub: object,
    active_hashes: set[str],
) -> bool:
    if not active_hashes or not isinstance(subject_sub, str):
        return False
    cleaned = subject_sub.strip()
    if not cleaned:
        return False
    raw_h = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    salted_h = hashlib.sha256(f"{tenant_id}:{cleaned}".encode("utf-8")).hexdigest()
    if raw_h in active_hashes or salted_h in active_hashes:
        return True
    try:
        from infra.gdpr import subject_hash_if_key_exists

        hmac_h = subject_hash_if_key_exists(cleaned, tenant_id, conn=db, db_path=db_path)
        if hmac_h and hmac_h in active_hashes:
            return True
    except Exception:
        pass
    return False


def _is_safe_category_name(cat: object) -> bool:
    if not isinstance(cat, str):
        return False
    if not cat or "\x00" in cat or "/" in cat or "\\" in cat or cat in (".", ".."):
        return False
    return True


def _resolve_safe_move_source(source_rel: str, root_dir: Path) -> Path | None:
    from infra.gdpr import resolve_safe_source_path

    candidate = resolve_safe_source_path(source_rel, root_dir)
    if candidate is None or candidate.is_symlink():
        return None
    return candidate


def _resolve_safe_move_target(archive_dir: Path, filename: str, root_dir: Path) -> Path | None:
    from infra.gdpr import resolve_safe_source_path

    if not filename or "\x00" in filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        return None
    try:
        resolved_root = root_dir.resolve()
        resolved_archive = archive_dir.resolve()
        resolved_archive.relative_to(resolved_root)
    except (OSError, ValueError):
        return None
    rel_target = str((resolved_archive / filename).relative_to(resolved_root))
    target = resolve_safe_source_path(rel_target, resolved_root)
    if target is None or target.is_symlink():
        return None
    return target


def _audit_purge(
    db_path: Path,
    tenant_id: str,
    *,
    dry_run: bool,
    deleted: int,
    files_moved: int = 0,
    skipped_legal_hold: int = 0,
    error: str | None = None,
) -> None:
    try:
        from infra.audit import enqueue_audit

        args = {
            "tenant_id": tenant_id,
            "dry_run": bool(dry_run),
            "deleted": int(deleted),
            "files_moved": int(files_moved),
            "skipped_legal_hold": int(skipped_legal_hold),
        }
        kwargs: dict = {
            "results_count": int(deleted),
            "error": error,
            "principal_id": "system:purge",
        }
        if "tenant_id" in inspect.signature(enqueue_audit).parameters:
            kwargs["tenant_id"] = tenant_id
        enqueue_audit(str(db_path), "purge_auto_saves", args, **kwargs)
    except Exception as exc:
        logger.warning("purge_auto_saves: audit enqueue failed: %s", exc)


def _has_column(db: sqlite3.Connection, col_name: str) -> bool:
    try:
        cols = {row[1] for row in db.execute("PRAGMA table_info(memories)").fetchall()}
        return col_name in cols
    except sqlite3.Error:
        return False


def _has_tenant_column(db: sqlite3.Connection) -> bool:
    return _has_column(db, "tenant_id")


def purge_auto_saves(dry_run: bool = False, *, tenant_id: str = "default") -> dict:
    """Delete auto-saved tool-log entries scoped strictly to *tenant_id*.

    Previously only handled ``sessions/auto-%`` (kernel hook). Now also covers
    ``auto_save`` category (IDE executor: 3382/5211 active = 65% bloat, 2504 <300 chars).
    Queries for ``(id LIKE 'sessions/auto-%' OR category='auto_save')`` filtered by
    ``tenant_id`` (when the column exists), skips subjects under active
    ``gdpr_legal_holds``, and soft-deletes eligible rows while safely moving
    contained markdown files to ``archive/purged-{date}/`` dirs.

    Returns a dict with counts of deleted DB rows and moved files.
    """
    scoped_tenant = _validate_tenant_id(tenant_id)
    from background.auto_save import get_db_path, _get_sessions_dir, _get_memory_dir, _now_iso  # noqa: E402
    from infra._lazy_imports import connection_pool

    db_path = get_db_path()
    if not db_path.exists():
        return {"error": "no database found", "deleted": 0, "tenant_id": scoped_tenant}

    db = connection_pool.get(str(db_path), timeout=30.0)
    db.row_factory = sqlite3.Row
    try:
        has_tenant = _has_tenant_column(db)
        has_subject = _has_column(db, "data_subject_sub")
        sel_cols = "id, source_file, category, data_subject_sub" if has_subject else "id, source_file, category"
        if has_tenant:
            rows = db.execute(
                f"SELECT {sel_cols} FROM memories "
                "WHERE (id LIKE 'sessions/auto-%' OR category='auto_save') "
                "AND deleted_at IS NULL AND tenant_id = ?",
                (scoped_tenant,),
            ).fetchall()
            other_tenant_exists = db.execute(
                "SELECT 1 FROM memories WHERE tenant_id IS NOT NULL AND tenant_id != ? LIMIT 1",
                (scoped_tenant,),
            ).fetchone() is not None
        else:
            if scoped_tenant != "default":
                return {
                    "error": "tenant_id column missing; refusing cross-tenant purge",
                    "deleted": 0,
                    "tenant_id": scoped_tenant,
                }
            rows = db.execute(
                f"SELECT {sel_cols} FROM memories "
                "WHERE (id LIKE 'sessions/auto-%' OR category='auto_save') AND deleted_at IS NULL"
            ).fetchall()
            other_tenant_exists = False

        active_hold_hashes = _active_legal_hold_hashes(db, scoped_tenant)
        eligible_rows = []
        skipped_legal_hold = 0
        for r in rows:
            sub_val = r["data_subject_sub"] if has_subject else None
            if _subject_matches_hold(db, db_path, scoped_tenant, sub_val, active_hold_hashes):
                skipped_legal_hold += 1
                continue
            eligible_rows.append(r)

        note_ids = [r["id"] for r in eligible_rows]
        # Keep category for file path resolution
        row_infos = [(r["id"], r["source_file"], r["category"]) for r in eligible_rows]

        # Dry-run: report would-delete plus orphan estimate
        if dry_run:
            sessions_cnt = sum(1 for _, _, c in row_infos if c == "sessions")
            autosave_cnt = sum(1 for _, _, c in row_infos if c == "auto_save")
            orphan_estimate = 0
            if not other_tenant_exists and scoped_tenant == "default" and not active_hold_hashes:
                try:
                    from pathlib import Path as _P

                    _mem_dir = _get_memory_dir()
                    _as_dir = _mem_dir / "auto_save"
                    if _as_dir.exists():
                        _db_fnames = set()
                        for _nid, _sf, _ in row_infos:
                            _b = _P(_sf).name if _sf else _P(_nid.split("/", 1)[-1]).name
                            if not _b.endswith(".md"):
                                _b += ".md"
                            _db_fnames.add(_b)
                        orphan_estimate = sum(
                            1 for _f in _as_dir.glob("*.md") if _f.name not in _db_fnames and not _f.is_symlink()
                        )
                except Exception:
                    pass
            _audit_purge(
                db_path,
                scoped_tenant,
                dry_run=True,
                deleted=len(note_ids),
                skipped_legal_hold=skipped_legal_hold,
            )
            return {
                "dry_run": True,
                "tenant_id": scoped_tenant,
                "would_delete": len(note_ids),
                "would_delete_sessions": sessions_cnt,
                "would_delete_auto_save": autosave_cnt,
                "skipped_legal_hold": skipped_legal_hold,
                "orphan_files": orphan_estimate,
                "sample_ids": note_ids[:5],
            }

        allow_orphan_sweep = (
            (not other_tenant_exists)
            and (scoped_tenant == "default")
            and (not active_hold_hashes)
        )
        if not note_ids:
            if not allow_orphan_sweep:
                _audit_purge(
                    db_path,
                    scoped_tenant,
                    dry_run=False,
                    deleted=0,
                    skipped_legal_hold=skipped_legal_hold,
                )
                return {
                    "deleted": 0,
                    "tenant_id": scoped_tenant,
                    "skipped_legal_hold": skipped_legal_hold,
                    "message": "no auto-save entries found",
                }
            # No DB rows but still sweep orphan files on disk for single-tenant default
            try:
                _mem_dir2 = _get_memory_dir()
                _as_dir2 = _mem_dir2 / "auto_save"
                if _as_dir2.exists() and any(_as_dir2.glob("*.md")):
                    pass  # fall through to orphan sweep below
                else:
                    _audit_purge(
                        db_path,
                        scoped_tenant,
                        dry_run=False,
                        deleted=0,
                        skipped_legal_hold=skipped_legal_hold,
                    )
                    return {
                        "deleted": 0,
                        "tenant_id": scoped_tenant,
                        "skipped_legal_hold": skipped_legal_hold,
                        "message": "no auto-save entries found",
                    }
            except Exception:
                _audit_purge(
                    db_path,
                    scoped_tenant,
                    dry_run=False,
                    deleted=0,
                    skipped_legal_hold=skipped_legal_hold,
                )
                return {
                    "deleted": 0,
                    "tenant_id": scoped_tenant,
                    "skipped_legal_hold": skipped_legal_hold,
                    "message": "no auto-save entries found",
                }

        from save.pipeline import update_memory_columns_batch
        now_ts = _now_iso()
        deleted_count = 0
        if note_ids:
            deleted_count = update_memory_columns_batch(
                db,
                list(note_ids),
                {"deleted_at": now_ts},
                tenant_id=scoped_tenant if has_tenant else None,
                require_not_deleted=True,
            )
            db.commit()

        sessions_dir = _get_sessions_dir()
        memory_dir = _get_memory_dir()
        archive_name = f"purged-{datetime.date.today().isoformat()}"

        moved = 0
        # Move DB-referenced files first (strictly contained within roots), then sweep orphans.
        for nid, sf, cat in row_infos:
            try:
                if cat == "sessions":
                    archive_dir = sessions_dir / "archive" / archive_name
                    fname = Path(sf).name if sf else Path(nid).name + ".md"
                    if not fname.endswith(".md"):
                        fname += ".md"
                    src = _resolve_safe_move_source(fname, sessions_dir)
                    if src is None or not src.exists():
                        continue
                    dst = _resolve_safe_move_target(archive_dir, src.name, sessions_dir)
                    if dst is None:
                        logger.warning("purge move rejected escaping target for %s", nid)
                        continue
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    moved += 1
                elif cat == "auto_save":
                    auto_save_dir = memory_dir / "auto_save"
                    archive_dir = auto_save_dir / "archive" / archive_name
                    fname = Path(sf).name if sf else Path(nid.split("/", 1)[-1]).name
                    if not fname.endswith(".md"):
                        fname += ".md"
                    src = _resolve_safe_move_source(fname, auto_save_dir)
                    # Fallback: try contained memory_dir / source_file if not in auto_save subdir
                    if (src is None or not src.exists()) and sf:
                        alt = _resolve_safe_move_source(str(sf), memory_dir)
                        if alt is not None and alt.exists():
                            src = alt
                    if src is None or not src.exists():
                        continue
                    dst = _resolve_safe_move_target(archive_dir, src.name, memory_dir)
                    if dst is None:
                        logger.warning("purge move rejected escaping target for %s", nid)
                        continue
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    moved += 1
                else:
                    if not _is_safe_category_name(cat):
                        logger.warning("purge move rejected unsafe category %r for %s", cat, nid)
                        continue
                    cat_dir = memory_dir / cat
                    archive_dir = cat_dir / "archive" / archive_name
                    fname = Path(sf).name if sf else Path(nid.split("/", 1)[-1]).name
                    src = _resolve_safe_move_source(f"{cat}/{fname}", memory_dir)
                    if src is None or not src.exists():
                        continue
                    dst = _resolve_safe_move_target(archive_dir, src.name, memory_dir)
                    if dst is None:
                        logger.warning("purge move rejected escaping target for %s", nid)
                        continue
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(src), str(dst))
                    moved += 1
            except Exception as e:
                logger.warning("purge move failed for %s: %s", nid, e)

        # Sweep orphan auto_save files only in single-tenant default mode to avoid
        # deleting another tenant's markdown files.
        if allow_orphan_sweep:
            try:
                auto_save_dir = memory_dir / "auto_save"
                if auto_save_dir.exists() and not auto_save_dir.is_symlink():
                    db_fnames = set()
                    for nid, sf, _ in row_infos:
                        base = Path(sf).name if sf else Path(nid.split("/", 1)[-1]).name
                        if not base.endswith(".md"):
                            base += ".md"
                        db_fnames.add(base)
                    for f in auto_save_dir.glob("*.md"):
                        if f.name not in db_fnames and f.is_file() and not f.is_symlink():
                            archive_dir = auto_save_dir / "archive" / archive_name
                            dst = _resolve_safe_move_target(archive_dir, f.name, memory_dir)
                            if dst is None:
                                continue
                            archive_dir.mkdir(parents=True, exist_ok=True)
                            try:
                                shutil.move(str(f), str(dst))
                                moved += 1
                            except Exception as e:
                                logger.warning("orphan purge failed for %s: %s", f, e)
            except Exception as e:
                logger.warning("orphan sweep failed: %s", e)

        _audit_purge(
            db_path,
            scoped_tenant,
            dry_run=False,
            deleted=deleted_count,
            files_moved=moved,
            skipped_legal_hold=skipped_legal_hold,
        )
        return {
            "deleted": deleted_count,
            "tenant_id": scoped_tenant,
            "skipped_legal_hold": skipped_legal_hold,
            "files_moved": moved,
            "archive_dir": str(sessions_dir / "archive" / archive_name),
            "auto_save_archive_dir": str((memory_dir / "auto_save" / "archive" / archive_name)),
        }
    finally:
        try:
            connection_pool.put(db)
        except Exception:
            pass
