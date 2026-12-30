"""
OKF v0.2 export/import MCP tools — memory_okf_export, memory_okf_import.

Exports memories to or imports from an Open Knowledge Format directory
of markdown files with full YAML frontmatter, compatible with Obsidian,
Foam, and other frontmatter-aware tools.
"""

from pathlib import Path


import json
from mcp_surface.mcp_common import _err, ErrorCode, logger, with_audit
from mcp_surface.mcp_instance import mcp


def _is_cross_domain_path(raw: str) -> bool:
    """Return True if *raw* looks like a Windows drive or UNC path on POSIX."""
    if "\\" in raw or raw.startswith("//"):
        return True
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":":
        return True
    return False


def _enforce_okf_dir_containment(raw_dir: str, label: str) -> Path:
    """Ensure an OKF export/import path stays strictly inside the memory root.

    Rejects non-strings, NUL bytes, cross-domain paths, traversal, symlinks
    (including intermediate segments inside root), and sibling-prefix escapes.
    """
    from infra.infrastructure import resolve_active_memory_dir

    if isinstance(raw_dir, bool) or not isinstance(raw_dir, str):
        raise ValueError(f"OKF {label} path must be a string")
    if not raw_dir.strip() or "\x00" in raw_dir or _is_cross_domain_path(raw_dir):
        raise ValueError(f"OKF {label} path is invalid: {raw_dir!r}")

    root = resolve_active_memory_dir().resolve()
    raw_path = Path(raw_dir)
    if ".." in raw_path.parts:
        raise ValueError(f"OKF {label} path traversal refused: {raw_dir!r}")
    candidate = raw_path if raw_path.is_absolute() else (root / raw_path)

    # Reject symlink segments anywhere under root (and if candidate itself is symlink).
    if candidate.is_symlink():
        raise ValueError(f"OKF {label} symlink refused: {raw_dir!r}")
    try:
        rel = candidate.relative_to(root)
    except ValueError:
        try:
            rel = candidate.resolve(strict=False).relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"OKF {label} path containment: {raw_dir} resolves outside the memory root {root}"
            ) from exc
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"OKF {label} symlink refused at {cur}")

    target = candidate.resolve(strict=False)
    if target != root and not target.is_relative_to(root):
        raise ValueError(
            f"OKF {label} path containment: {raw_dir} resolves to {target} "
            f"which is outside the memory root {root}"
        )
    return target


def _enforce_okf_export_containment(output_dir: str) -> Path:
    """S5 — ensure the OKF export target stays within the memory root."""
    return _enforce_okf_dir_containment(output_dir, "export")


def _authorize_okf(
    action: str,
    resource: str,
    db_path: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Fail-closed RBAC check deriving principal & tenant from auth context.

    Returns ``(principal_id, tenant_id, error_json)``.
    """
    try:
        from infra.authorizer import log_authorization_decision, mcp_authorize
        from mcp_surface.mcp_memory import _resolve_principal_for_rbac

        principal_id, tenant_id = _resolve_principal_for_rbac()
        if not tenant_id or not str(tenant_id).strip():
            return None, None, _err(
                ErrorCode.AUTHORIZATION_DENIED,
                "Unable to resolve authenticated tenant_id",
            )
        eff_tenant = str(tenant_id).strip()
        allowed = mcp_authorize(
            principal_id,
            action,
            resource,
            db_path,
            tenant_id=eff_tenant,
        )
        log_authorization_decision(
            principal_id=principal_id,
            action=action,
            resource=resource,
            allowed=bool(allowed),
            db_path=db_path,
            tenant_id=eff_tenant,
        )
        if not allowed:
            return None, None, _err(
                ErrorCode.AUTHORIZATION_DENIED,
                f"Not authorized for {action}:{resource}",
            )
        return principal_id, eff_tenant, None
    except Exception as exc:
        logger.warning("OKF authorization failed (fail-closed): %s", exc)
        return None, None, _err(
            ErrorCode.AUTHORIZATION_DENIED,
            "Authorization check failed",
        )


@mcp.tool()
@with_audit("memory_okf_export")
def memory_okf_export(
    output_dir: str,
    include_deleted: bool = False,
    overwrite: bool = False,
    confirm: bool = False,
    data_subject_sub: str | None = None,
) -> str:
    """Export memories to an OKF v0.2 (Open Knowledge Format) directory.

    Scoped to the authenticated caller's tenant (and optional
    ``data_subject_sub``). Requires ``compliance:gdpr-erase`` authorization
    and literal ``confirm=True`` when ``overwrite=True``.
    """
    import okf_export as oe

    if overwrite and confirm is not True:
        return _err(
            ErrorCode.INVALID_PARAMS,
            "OKF export with overwrite=True requires confirm=True.",
        )

    norm_subject: str | None = None
    if data_subject_sub is not None:
        from infra.gdpr import validate_data_subject_sub

        try:
            norm_subject = validate_data_subject_sub(data_subject_sub)
        except ValueError as exc:
            return _err(ErrorCode.INVALID_PARAMS, str(exc))

    try:
        target = _enforce_okf_export_containment(output_dir)
    except ValueError as ve:
        return _err(ErrorCode.INVALID_PARAMS, str(ve))

    from infra.infrastructure import resolve_active_memory_dir

    db_path = resolve_active_memory_dir() / "memory.db"
    _, tenant_id, auth_err = _authorize_okf(
        "compliance",
        "gdpr-erase",
        str(db_path) if db_path.exists() else None,
    )
    if auth_err or tenant_id is None:
        return auth_err or _err(ErrorCode.AUTHORIZATION_DENIED, "Not authorized")

    if not db_path.exists():
        return _err(ErrorCode.DB_ERROR, f"Memory DB not found at {db_path}")

    try:
        result = oe.okf_export(
            db_path,
            target,
            include_deleted=include_deleted,
            overwrite=overwrite,
            tenant_id=tenant_id,
            data_subject_sub=norm_subject,
        )
        return json.dumps(result, indent=2)
    except Exception:
        logger.exception("OKF export failed")
        return _err(ErrorCode.EXPORT_ERROR, "OKF export failed")


@mcp.tool()
@with_audit("memory_okf_import")
def memory_okf_import(
    input_dir: str,
    is_global: bool = False,
    dry_run: bool = False,
    overwrite: bool = False,
    confirm: bool = False,
) -> str:
    """Import memories from an OKF v0.2 (Open Knowledge Format) directory.

    Enforces single-domain path containment on ``input_dir``, requires
    ``write:memory`` authorization, derives ``tenant_id`` from auth context,
    and requires literal ``confirm=True`` when ``overwrite=True``.
    """
    # S6: overwrite is a destructive merge; require literal confirm is True.
    if overwrite and confirm is not True:
        return _err(
            ErrorCode.INVALID_PARAMS,
            "OKF import with overwrite=True requires confirm=True.",
        )

    try:
        source = _enforce_okf_dir_containment(input_dir, "import")
    except ValueError as ve:
        return _err(ErrorCode.INVALID_PARAMS, str(ve))

    from infra.infrastructure import resolve_active_memory_dir

    db_path = resolve_active_memory_dir() / "memory.db"
    _, tenant_id, auth_err = _authorize_okf(
        "write",
        "memory",
        str(db_path) if db_path.exists() else None,
    )
    if auth_err or tenant_id is None:
        return auth_err or _err(ErrorCode.AUTHORIZATION_DENIED, "Not authorized")

    if not source.is_dir():
        return _err(ErrorCode.INVALID_PARAMS, f"Directory not found: {input_dir}")

    import okf_import as oi

    try:
        result = oi.okf_import(
            source,
            is_global=is_global,
            dry_run=dry_run,
            overwrite=overwrite,
            tenant_id=tenant_id,
        )
        return json.dumps(result, indent=2)
    except Exception:
        logger.exception("OKF import failed")
        return _err(ErrorCode.IMPORT_ERROR, "OKF import failed")
