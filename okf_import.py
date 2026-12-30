"""
OKF Import — ingest an Open Knowledge Format v0.2 directory into the memory database.

Reads an OKF directory produced by ``okf_export.py`` (or any frontmatter-aware
tool) and saves each ``.md`` file through ``save_memory``, preserving type,
resource, description, generated, verified, status, stale_after, sources,
tags, pinned status, related, valid_from, valid_to, superseded_by, category,
title_slug, and all other frontmatter fields.

Round-trips cleanly through okf_export.py.

Usage:
    python okf_import.py <okf_dir> [--dry-run]
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from pathlib import Path

from infra.frontmatter import parse_frontmatter
from save_pipeline import save_memory_auto

logger = logging.getLogger(__name__)

# OKF v0.2 standard frontmatter keys that the spec mentions or that save_memory
# also writes into its own generated frontmatter block.
OKF_STANDARD_KEYS = {
    "type",
    "title",
    "description",
    "resource",
    "tags",
    "pinned",
    "generated",
    "verified",
    "status",
    "stale_after",
    "sources",
    "related",
    "valid_from",
    "valid_to",
    "superseded_by",
    "runtime",
    "parameters",
    "computation",
    "executor",
    "attester",
    "created",
    "updated",
    "observed_at",
    "category",
    "title_slug",
    "tenant_id",
    "data_subject_sub",
}

# Keys that are internal to this memory system and should not be surfaced
# as top-level OKF frontmatter in the re-emitted body.
INTERNAL_KEYS = {
    "category",
    "title_slug",
    "tenant_id",
    "data_subject_sub",
    "tags",
    "pinned",
    "created",
    "updated",
    "observed_at",
    "valid_from",
    "valid_to",
    "superseded_by",
    "related",
    "metadata",
}


def _coerce_tag(val) -> str:
    return str(val).strip().strip("'").strip('"')


def _collect_metadata(fm: dict) -> dict:
    """Return a metadata dict from non-standard frontmatter keys.

    The spec-compliant keys stay as top-level OKF frontmatter. Everything
    else is treated as producer-defined metadata and MUST round-trip.
    """
    out: dict = {}
    for k, v in fm.items():
        if k in OKF_STANDARD_KEYS or k in ("okf_version",):
            continue
        out[k] = v
    return out


def _reconstruct_body_with_metadata(original_body: str, metadata: dict) -> str:
    """Re-emit the body with a compact metadata frontmatter block so
    save_memory's _build_memory_file can capture it in the DB metadata
    column without losing prose that followed the original frontmatter."""
    if not metadata:
        return original_body
    lines = ["---", f"metadata: {json.dumps(metadata, ensure_ascii=False)}", "---", ""]
    return "\n".join(lines) + ("\n" + original_body if original_body else "")


def _is_contained_non_symlink(root: Path, candidate: Path) -> bool:
    """Return True if *candidate* stays inside *root* with no symlink escapes."""
    root_resolved = root.resolve()
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        try:
            rel = candidate.relative_to(root_resolved)
        except ValueError:
            return False
    cur = root_resolved if candidate.is_relative_to(root_resolved) else root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return False
    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        return False
    return resolved != root_resolved and resolved.is_relative_to(root_resolved)


def _note_exists(db_path: Path | None, note_id: str, tenant_id: str | None) -> bool:
    """Return True if a live note with *note_id* already exists in *db_path*."""
    if db_path is None or not db_path.exists():
        return False
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        if not cols:
            return False
        sql = "SELECT 1 FROM memories WHERE id = ?"
        params: list[object] = [note_id]
        if "deleted_at" in cols:
            sql += " AND deleted_at IS NULL"
        if tenant_id and "tenant_id" in cols:
            sql += " AND tenant_id = ?"
            params.append(tenant_id)
        return conn.execute(sql, params).fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def okf_import(
    source_dir: str | Path,
    *,
    is_global: bool = False,
    dry_run: bool = False,
    overwrite: bool = False,
    db_path: str | Path | None = None,
    tenant_id: str | None = None,
) -> dict:
    """Import all ``.md`` files from *source_dir* (except index.md) as memories.

    Enforces single-domain containment on *source_dir* (rejects symlinks and
    traversal), honors ``overwrite=False``, and preserves ``tenant_id`` and
    ``data_subject_sub``.

    Returns a dict with keys: ``imported``, ``skipped``, ``errors``, ``dry_run``.
    """
    source_dir = Path(source_dir)
    if source_dir.is_symlink():
        return {
            "imported": 0,
            "skipped": 0,
            "errors": 1,
            "error": "OKF import source_dir must not be a symlink",
        }
    if not source_dir.is_dir():
        return {
            "imported": 0,
            "skipped": 0,
            "errors": 1,
            "error": f"Directory not found: {source_dir}",
        }
    source_root = source_dir.resolve()

    imported = 0
    skipped = 0
    errors = 0
    error_details: list[str] = []

    # Collect all contained non-symlink .md files, excluding index.md
    md_files: list[Path] = []
    for entry in sorted(source_root.rglob("*.md")):
        if not _is_contained_non_symlink(source_root, entry):
            errors += 1
            error_details.append(f"{entry.name}: rejected symlink or out-of-root path")
            continue
        rel = entry.relative_to(source_root)
        if rel == Path("index.md"):
            continue
        if entry.is_file():
            md_files.append(entry)

    if not md_files:
        return {
            "imported": 0,
            "skipped": 0,
            "errors": errors,
            "error": f"No .md files found in {source_dir}",
        }

    # Resolve target DB
    target_db = Path(db_path) if db_path else None

    # Pre-check: if not dry_run, verify the target DB is accessible.
    if not dry_run and target_db is None:
        try:
            from save_pipeline import _ensure_db_exists
            from infra.infrastructure import _resolve_active_db_path

            target_db = Path(_resolve_active_db_path())
            if not _ensure_db_exists(target_db):
                return {
                    "imported": 0,
                    "skipped": 0,
                    "errors": len(md_files),
                    "dry_run": dry_run,
                    "error": f"Target database not accessible: {target_db}",
                }
        except Exception as e:
            logger.warning("okf_import pre-check failed: %s", e)

    for file_path in md_files:
        rel = file_path.relative_to(source_root)
        try:
            content = file_path.read_text(encoding="utf-8")
        except Exception as e:
            logger.error("Cannot read %s: %s", rel, e)
            errors += 1
            error_details.append(f"{rel}: read error: {e}")
            continue

        fm, body = parse_frontmatter(content)
        if not body:
            body = content

        # Determine category from directory structure (reject unsafe segments)
        raw_cat = fm.get("category") or (
            rel.parent.name if rel.parent.name != "." else "imported"
        )
        category = str(raw_cat).strip()
        if (
            not category
            or "\x00" in category
            or "/" in category
            or "\\" in category
            or ".." in category
            or category.startswith(".")
        ):
            errors += 1
            error_details.append(f"{rel}: unsafe category {raw_cat!r}")
            continue

        # Determine title_slug from filename
        stem = fm.get("title_slug") or rel.stem
        title_slug = str(stem).strip().replace(" ", "-").replace("_", "-").lower()
        if (
            not title_slug
            or "\x00" in title_slug
            or "/" in title_slug
            or "\\" in title_slug
            or ".." in title_slug
        ):
            errors += 1
            error_details.append(f"{rel}: unsafe title_slug {stem!r}")
            continue

        eff_tenant: str | None = (
            str(tenant_id).strip()
            if tenant_id is not None and str(tenant_id).strip()
            else (str(fm.get("tenant_id")).strip() if fm.get("tenant_id") else None)
        )
        raw_sub = fm.get("data_subject_sub")
        eff_subject: str | None = (
            str(raw_sub).strip()
            if isinstance(raw_sub, str) and raw_sub.strip() and "\x00" not in raw_sub
            else None
        )

        # Tags
        tags_raw = fm.get("tags", [])
        if isinstance(tags_raw, str):
            try:
                tags_list = (
                    json.loads(tags_raw)
                    if tags_raw.startswith("[")
                    else [
                        t.strip() for t in tags_raw.strip("[]").split(",") if t.strip()
                    ]
                )
            except (json.JSONDecodeError, TypeError):
                tags_list = [tags_raw]
        elif isinstance(tags_raw, list):
            tags_list = [_coerce_tag(t) for t in tags_raw if t]
        else:
            tags_list = []

        # Pinned
        pinned_raw = fm.get("pinned", False)
        pinned = (
            bool(pinned_raw)
            if not isinstance(pinned_raw, str)
            else pinned_raw.lower() in ("true", "1", "yes")
        )

        # Standard OKF / memory fields that we re-emit into the body so
        # save_memory preserves them in the DB.
        keep_keys = {k: fm[k] for k in (
            "type",
            "title",
            "description",
            "resource",
            "related",
            "valid_from",
            "valid_to",
            "superseded_by",
            "generated",
            "verified",
            "status",
            "stale_after",
            "sources",
            "runtime",
            "parameters",
            "computation",
            "executor",
            "attester",
        ) if k in fm and fm[k] not in (None, "", [])}
        extra_metadata = _collect_metadata(fm)
        merged_metadata = {**extra_metadata, **keep_keys}
        clean_body = _reconstruct_body_with_metadata(body, merged_metadata)

        if dry_run:
            logger.info(
                "[DRY RUN] Would save %s/%s (type=%s, resource=%s, tags=%s, pinned=%s, metadata_keys=%s)",
                category,
                title_slug,
                fm.get("type", "note"),
                fm.get("resource"),
                tags_list,
                pinned,
                sorted(merged_metadata.keys()),
            )
            imported += 1
            continue

        if not overwrite and _note_exists(target_db, f"{category}/{title_slug}", eff_tenant):
            logger.info("Skipping existing note %s/%s (overwrite=False)", category, title_slug)
            skipped += 1
            continue

        try:
            from save_pipeline import SaveValidationError
            try:
                save_result = save_memory_auto(
                    content=clean_body,
                    category=category,
                    title_slug=title_slug,
                    tags=tags_list,
                    pinned=pinned,
                    is_global=is_global,
                    tenant_id=eff_tenant,
                    data_subject_sub=eff_subject,
                    safety_wiring=False,
                    db_path=str(target_db) if target_db else os.environ.get("MEMORY_DB_PATH"),
                )
            except SaveValidationError as e:
                save_result = str(e)
            if isinstance(save_result, str) and save_result.startswith("Error "):
                logger.error(
                    "save_memory failed for %s/%s: %s",
                    category,
                    title_slug,
                    save_result,
                )
                errors += 1
                error_details.append(f"{rel}: save error: {save_result}")
            else:
                imported += 1
        except Exception as e:
            logger.error("Exception importing %s: %s", rel, e)
            errors += 1
            error_details.append(f"{rel}: exception: {e}")

    result: dict[str, object] = {
        "imported": imported,
        "skipped": skipped,
        "errors": errors,
        "dry_run": dry_run,
    }
    if error_details:
        result["error_details"] = error_details[:20]
        result["error"] = f"{errors} memories failed to import"
    return result


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}

    source = args[0] if args else None
    if not source:
        print("Usage: python okf_import.py <okf_dir> [--dry-run]")
        sys.exit(1)

    result = okf_import(source, dry_run="--dry-run" in flags)
    print(json.dumps(result, indent=2))
    if result.get("error") and result.get("errors", 0) > 0:
        sys.exit(1)
