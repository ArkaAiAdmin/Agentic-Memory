"""Operator RBAC management CLI and programmatic helpers.

Provides audited principal and role-binding management without opening
closed-mode auth or modifying schema:

  - ``list`` / ``list-principals``: list principals, tenant, roles, granted_by
  - ``create``: create a principal (idempotent on matching kind/tenant)
  - ``grant``: grant one or more roles via ``infra.rbac.grant_role``
  - ``revoke``: revoke specified roles or ``--all`` via ``infra.rbac.revoke_role``
  - ``prune-principal``: revoke all active bindings and delete principal row
  - ``bootstrap-local``: idempotently provision a local agent principal

Invoke via ``python cli.py auth ...`` or ``python -m infra.rbac_cli ...``.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

from infra.db import open_db
from infra.rbac import grant_role, revoke_role

VALID_KINDS = ("agent", "user", "service")
BOOTSTRAP_LOCAL_ROLES = (
    "role_memory_read",
    "role_memory_write",
    "role_memory_delete",
)
BOOTSTRAP_OPS_READ_ROLE = "role_ops_read"

_PRINCIPAL_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._:@/-]{0,127}$")
_IDENTIFIER_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_ACTOR_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:@/-]{0,127}$")


class RBACCLIError(ValueError):
    """Validation or operational error raised by RBAC CLI helpers."""


def _normalize_principal_id(principal_id: str) -> str:
    pid = (principal_id or "").strip().lower()
    if not _PRINCIPAL_ID_RE.match(pid):
        raise RBACCLIError(
            "Invalid principal_id: must be 1-128 chars matching [a-z0-9][a-z0-9._:@/-]*"
        )
    return pid


def _validate_tenant_id(tenant_id: str) -> str:
    tid = (tenant_id or "").strip()
    if not _IDENTIFIER_RE.match(tid):
        raise RBACCLIError(
            "Invalid tenant_id: must be 1-128 chars matching [a-zA-Z0-9][a-zA-Z0-9._:-]*"
        )
    return tid


def _validate_role_ref(role_ref: str) -> str:
    ref = (role_ref or "").strip()
    if not _IDENTIFIER_RE.match(ref):
        raise RBACCLIError(
            "Invalid role identifier: must be 1-128 chars matching [a-zA-Z0-9][a-zA-Z0-9._:-]*"
        )
    return ref


def _validate_kind(kind: str) -> str:
    k = (kind or "").strip().lower()
    if k not in VALID_KINDS:
        raise RBACCLIError(f"Invalid kind '{kind}': expected one of {', '.join(VALID_KINDS)}")
    return k


def _validate_actor(actor: str) -> str:
    a = (actor or "").strip()
    if not _ACTOR_RE.match(a):
        raise RBACCLIError("Invalid granted_by/performed_by identifier")
    return a


def _resolve_db_path(db_arg: str | Path | None) -> Path:
    if db_arg is not None and str(db_arg).strip():
        return Path(str(db_arg)).expanduser()
    from config import get_config

    return Path(str(get_config().db_path)).expanduser()


def _require_existing_db(db_arg: str | Path | None) -> Path:
    db_path = _resolve_db_path(db_arg)
    if not db_path.exists():
        raise RBACCLIError("Database file does not exist")
    return db_path


def _table_exists(conn: Any, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _get_principal_tenant(conn: Any, principal_id: str) -> str | None:
    row = conn.execute(
        "SELECT tenant_id FROM principals WHERE id = ? LIMIT 1",
        (principal_id,),
    ).fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _resolve_role_id(conn: Any, role_ref: str, tenant_id: str = "default") -> str | None:
    ref = _validate_role_ref(role_ref)
    row = conn.execute(
        "SELECT id, tenant_id FROM roles WHERE id = ? LIMIT 1",
        (ref,),
    ).fetchone()
    if row:
        role_tenant = str(row[1])
        if role_tenant not in (tenant_id, "global", "default"):
            raise RBACCLIError(
                f"Role '{ref}' belongs to tenant '{role_tenant}' and cannot be used "
                f"for tenant '{tenant_id}'"
            )
        return str(row[0])
    row = conn.execute(
        "SELECT id FROM roles "
        "WHERE name = ? AND tenant_id IN (?, 'global', 'default') "
        "ORDER BY CASE "
        "  WHEN tenant_id = ? THEN 0 "
        "  WHEN tenant_id = 'global' THEN 1 "
        "  ELSE 2 "
        "END "
        "LIMIT 1",
        (ref, tenant_id, tenant_id),
    ).fetchone()
    return str(row[0]) if row else None


def _get_bound_role_ids(conn: Any, principal_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT role_id FROM role_bindings WHERE principal_id = ? ORDER BY role_id",
        (principal_id,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def _ensure_principal_row(
    conn: Any,
    principal_id: str,
    kind: str,
    tenant_id: str,
    display_name: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    row = conn.execute(
        "SELECT id, kind, tenant_id, display_name FROM principals WHERE id = ? LIMIT 1",
        (principal_id,),
    ).fetchone()
    if row:
        existing_kind = str(row[1])
        existing_tenant = str(row[2])
        if existing_kind != kind or existing_tenant != tenant_id:
            raise RBACCLIError(
                f"Principal '{principal_id}' already exists with kind='{existing_kind}', "
                f"tenant_id='{existing_tenant}'"
            )
        return False, {
            "principal_id": str(row[0]),
            "kind": existing_kind,
            "tenant_id": existing_tenant,
            "display_name": str(row[3] or ""),
        }
    name = (display_name or principal_id).strip()
    conn.execute(
        "INSERT INTO principals (id, kind, display_name, tenant_id, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))",
        (principal_id, kind, name, tenant_id),
    )
    conn.commit()
    return True, {
        "principal_id": principal_id,
        "kind": kind,
        "tenant_id": tenant_id,
        "display_name": name,
    }


def list_principals_detailed(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    """List all principals with their bound roles and ``granted_by`` metadata."""
    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=False) as conn:
        rows = conn.execute(
            "SELECT id, kind, tenant_id, display_name FROM principals ORDER BY id"
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            pid = str(row[0])
            binding_rows = conn.execute(
                "SELECT rb.role_id, COALESCE(r.name, rb.role_id), rb.granted_by "
                "FROM role_bindings rb "
                "LEFT JOIN roles r ON r.id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "ORDER BY rb.role_id",
                (pid,),
            ).fetchall()
            role_ids = [str(b[0]) for b in binding_rows]
            grantors = sorted({str(b[2]) for b in binding_rows if b[2]})
            granted_by = ",".join(grantors) if grantors else None
            result.append(
                {
                    "principal_id": pid,
                    "kind": str(row[1]),
                    "tenant_id": str(row[2]),
                    "display_name": str(row[3] or ""),
                    "roles": role_ids,
                    "granted_by": granted_by,
                    "role_bindings": [
                        {
                            "role_id": str(b[0]),
                            "role_name": str(b[1]),
                            "granted_by": str(b[2]) if b[2] is not None else None,
                        }
                        for b in binding_rows
                    ],
                }
            )
        return result


def create_principal(
    principal_id: str,
    *,
    kind: str = "agent",
    tenant_id: str = "default",
    display_name: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Create a principal idempotently; raise ``RBACCLIError`` on conflicting row."""
    pid = _normalize_principal_id(principal_id)
    valid_kind = _validate_kind(kind)
    valid_tenant = _validate_tenant_id(tenant_id)
    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=True) as conn:
        created, info = _ensure_principal_row(
            conn, pid, valid_kind, valid_tenant, display_name=display_name
        )
        return {
            "status": "created" if created else "exists",
            "created": created,
            **info,
        }


def grant_roles(
    principal_id: str,
    roles: Sequence[str],
    *,
    tenant_id: str | None = None,
    granted_by: str = "operator",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Grant one or more roles to an existing principal via ``infra.rbac.grant_role``."""
    pid = _normalize_principal_id(principal_id)
    requested_tenant = _validate_tenant_id(tenant_id) if tenant_id is not None else None
    actor = _validate_actor(granted_by)
    if not roles:
        raise RBACCLIError("At least one --role is required")
    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=True) as conn:
        principal_tenant = _get_principal_tenant(conn, pid)
        if principal_tenant is None:
            raise RBACCLIError(
                f"Principal '{pid}' does not exist; run 'create' or 'bootstrap-local' first"
            )
        if requested_tenant is not None and requested_tenant != principal_tenant:
            raise RBACCLIError(
                f"Principal '{pid}' belongs to tenant '{principal_tenant}', "
                f"not '{requested_tenant}'"
            )
        resolved_ids: list[str] = []
        for role_ref in roles:
            rid = _resolve_role_id(conn, role_ref, tenant_id=principal_tenant)
            if rid is None:
                raise RBACCLIError(
                    f"Unknown role '{role_ref}' for tenant '{principal_tenant}'"
                )
            if rid not in resolved_ids:
                resolved_ids.append(rid)

        bound = set(_get_bound_role_ids(conn, pid))
        granted: list[str] = []
        already_bound: list[str] = []
        for rid in resolved_ids:
            if rid in bound:
                already_bound.append(rid)
                continue
            if not grant_role(conn, pid, rid, granted_by=actor):
                raise RBACCLIError(f"Failed to grant role '{rid}' to '{pid}'")
            granted.append(rid)
            bound.add(rid)
        return {
            "status": "granted",
            "principal_id": pid,
            "tenant_id": principal_tenant,
            "granted_by": actor,
            "granted_roles": granted,
            "already_bound_roles": already_bound,
            "roles": _get_bound_role_ids(conn, pid),
        }


def revoke_roles(
    principal_id: str,
    roles: Sequence[str] = (),
    *,
    revoke_all: bool = False,
    granted_by: str = "operator",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Revoke specified roles (or all roles) via ``infra.rbac.revoke_role``."""
    pid = _normalize_principal_id(principal_id)
    actor = _validate_actor(granted_by)
    if not revoke_all and not roles:
        raise RBACCLIError("Specify at least one --role or --all")
    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=True) as conn:
        principal_tenant = _get_principal_tenant(conn, pid)
        effective_tenant = principal_tenant or "default"
        bound_list = _get_bound_role_ids(conn, pid)
        bound = set(bound_list)
        target_ids: list[str] = []
        if revoke_all:
            target_ids = list(bound_list)
        else:
            for role_ref in roles:
                ref = _validate_role_ref(role_ref)
                rid = ref if ref in bound else _resolve_role_id(conn, ref, tenant_id=effective_tenant)
                if rid is None:
                    raise RBACCLIError(
                        f"Unknown role '{role_ref}' for tenant '{effective_tenant}'"
                    )
                if rid not in target_ids:
                    target_ids.append(rid)

        revoked: list[str] = []
        not_bound: list[str] = []
        for rid in target_ids:
            if rid not in bound:
                not_bound.append(rid)
                continue
            if not revoke_role(conn, pid, rid, performed_by=actor):
                raise RBACCLIError(f"Failed to revoke role '{rid}' from '{pid}'")
            revoked.append(rid)
            bound.discard(rid)
        return {
            "status": "revoked",
            "principal_id": pid,
            "tenant_id": effective_tenant,
            "performed_by": actor,
            "revoked_roles": revoked,
            "not_bound_roles": not_bound,
            "roles": _get_bound_role_ids(conn, pid),
        }


def prune_principal(
    principal_id: str,
    *,
    force: bool = False,
    granted_by: str = "operator",
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically revoke all bindings (audited), clear overrides/identities, and delete principal."""
    pid = _normalize_principal_id(principal_id)
    actor = _validate_actor(granted_by)
    if pid == "default" and not force:
        raise RBACCLIError("Refusing to prune principal 'default' without --force")
    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=True) as conn:
        exists = conn.execute(
            "SELECT 1 FROM principals WHERE id = ? LIMIT 1", (pid,)
        ).fetchone()
        bound_roles = _get_bound_role_ids(conn, pid)
        has_acl = _table_exists(conn, "acl_overrides")
        has_ident = _table_exists(conn, "principal_identities")
        has_acl_rows = bool(
            has_acl
            and conn.execute(
                "SELECT 1 FROM acl_overrides WHERE principal_id = ? LIMIT 1", (pid,)
            ).fetchone()
        )
        has_ident_rows = bool(
            has_ident
            and conn.execute(
                "SELECT 1 FROM principal_identities WHERE principal_id = ? LIMIT 1", (pid,)
            ).fetchone()
        )
        if not exists and not bound_roles and not has_acl_rows and not has_ident_rows:
            return {
                "status": "not_found",
                "principal_id": pid,
                "deleted": False,
                "revoked_roles": [],
            }
        revoked: list[str] = []
        try:
            for rid in bound_roles:
                conn.execute(
                    "DELETE FROM role_bindings WHERE principal_id = ? AND role_id = ?",
                    (pid, rid),
                )
                conn.execute(
                    "INSERT INTO principal_roles_audit "
                    "(principal_id, role_id, action, performed_by) "
                    "VALUES (?, ?, 'revoke', ?)",
                    (pid, rid, actor),
                )
                revoked.append(rid)
            if has_acl:
                conn.execute("DELETE FROM acl_overrides WHERE principal_id = ?", (pid,))
            if has_ident:
                conn.execute("DELETE FROM principal_identities WHERE principal_id = ?", (pid,))
            cur = conn.execute("DELETE FROM principals WHERE id = ?", (pid,))
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        return {
            "status": "pruned",
            "principal_id": pid,
            "deleted": cur.rowcount is not None and cur.rowcount > 0,
            "performed_by": actor,
            "revoked_roles": revoked,
        }


def bootstrap_local_principal(
    principal_id: str,
    *,
    tenant_id: str = "default",
    ops_read: bool = False,
    display_name: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """Idempotently create an agent principal and grant local memory roles."""
    pid = _normalize_principal_id(principal_id)
    valid_tenant = _validate_tenant_id(tenant_id)
    actor = "cli:bootstrap-local"
    target_roles = list(BOOTSTRAP_LOCAL_ROLES)
    if ops_read:
        target_roles.append(BOOTSTRAP_OPS_READ_ROLE)

    resolved = _require_existing_db(db_path)
    with open_db(resolved, timeout=10.0, write=True) as conn:
        resolved_target_roles: list[str] = []
        for role_id in target_roles:
            rid = _resolve_role_id(conn, role_id, tenant_id=valid_tenant)
            if rid is None:
                raise RBACCLIError(
                    f"Required built-in role '{role_id}' is missing from roles table"
                )
            if rid not in resolved_target_roles:
                resolved_target_roles.append(rid)

        created, info = _ensure_principal_row(
            conn, pid, "agent", valid_tenant, display_name=display_name
        )
        bound = set(_get_bound_role_ids(conn, pid))
        granted: list[str] = []
        already_bound: list[str] = []
        for rid in resolved_target_roles:
            if rid in bound:
                already_bound.append(rid)
                continue
            if not grant_role(conn, pid, rid, granted_by=actor):
                raise RBACCLIError(f"Failed to grant role '{rid}' to '{pid}'")
            granted.append(rid)
            bound.add(rid)
        return {
            "status": "bootstrapped",
            "created": created,
            "granted_by": actor,
            "granted_roles": granted,
            "already_bound_roles": already_bound,
            "roles": _get_bound_role_ids(conn, pid),
            **info,
        }


def _add_common_args(parser: argparse.ArgumentParser, *, is_subparser: bool = False) -> None:
    db_default: Any = argparse.SUPPRESS if is_subparser else None
    json_default: Any = argparse.SUPPRESS if is_subparser else False
    parser.add_argument(
        "--db",
        default=db_default,
        help="Path to memory.db (defaults to configured db_path)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=json_default,
        help="Emit structured JSON output",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="auth",
        description="Manage RBAC principals and audited role bindings.",
    )
    _add_common_args(parser, is_subparser=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser(
        "list",
        aliases=["list-principals"],
        help="List principals with roles and granted_by metadata",
    )
    _add_common_args(p_list, is_subparser=True)

    p_create = sub.add_parser("create", help="Create a principal (idempotent)")
    p_create.add_argument("principal_id", help="Principal identifier (stored lowercase)")
    p_create.add_argument("--kind", choices=VALID_KINDS, default="agent")
    p_create.add_argument("--tenant", dest="tenant_id", default="default")
    p_create.add_argument("--display-name", dest="display_name", default=None)
    _add_common_args(p_create, is_subparser=True)

    p_grant = sub.add_parser("grant", help="Grant one or more roles to a principal")
    p_grant.add_argument("principal_id", help="Principal identifier")
    p_grant.add_argument("--role", dest="roles", action="append", required=True)
    p_grant.add_argument("--tenant", dest="tenant_id", default=None)
    p_grant.add_argument("--granted-by", dest="granted_by", default="operator")
    _add_common_args(p_grant, is_subparser=True)

    p_revoke = sub.add_parser("revoke", help="Revoke roles from a principal")
    p_revoke.add_argument("principal_id", help="Principal identifier")
    p_revoke.add_argument("--role", dest="roles", action="append", default=[])
    p_revoke.add_argument("--all", dest="revoke_all", action="store_true")
    p_revoke.add_argument("--granted-by", dest="granted_by", default="operator")
    _add_common_args(p_revoke, is_subparser=True)

    p_prune = sub.add_parser(
        "prune-principal",
        help="Revoke all roles (audited) and delete a principal",
    )
    p_prune.add_argument("principal_id", help="Principal identifier")
    p_prune.add_argument("--force", action="store_true", help="Allow pruning 'default'")
    p_prune.add_argument("--granted-by", dest="granted_by", default="operator")
    _add_common_args(p_prune, is_subparser=True)

    p_boot = sub.add_parser(
        "bootstrap-local",
        help="Idempotently create an agent principal with local memory roles",
    )
    p_boot.add_argument("principal_id", help="Principal identifier")
    p_boot.add_argument("--tenant", dest="tenant_id", default="default")
    p_boot.add_argument("--ops-read", dest="ops_read", action="store_true")
    p_boot.add_argument("--display-name", dest="display_name", default=None)
    _add_common_args(p_boot, is_subparser=True)

    return parser


def _print_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("No principals registered.")
        return
    headers = ("principal_id", "kind", "tenant_id", "roles", "granted_by")
    formatted = [
        (
            r["principal_id"],
            r["kind"],
            r["tenant_id"],
            ",".join(r["roles"]) if r["roles"] else "-",
            r["granted_by"] or "-",
        )
        for r in rows
    ]
    widths = [
        max(len(headers[i]), *(len(row[i]) for row in formatted))
        for i in range(len(headers))
    ]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for row in formatted:
        print(fmt.format(*row))


def auth_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for RBAC management.

    When *argv* is ``None``, reads ``sys.argv[2:]`` (matching ``cli.py auth ...``).
    """
    raw_args = sys.argv[2:] if argv is None else list(argv)
    parser = _build_parser()
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    use_json = bool(getattr(args, "json", False))
    db_arg = getattr(args, "db", None)
    cmd = args.command

    try:
        if cmd in ("list", "list-principals"):
            rows = list_principals_detailed(db_path=db_arg)
            if use_json:
                print(json.dumps({"principals": rows}, indent=2))
            else:
                _print_table(rows)
            return 0

        if cmd == "create":
            result = create_principal(
                args.principal_id,
                kind=args.kind,
                tenant_id=args.tenant_id,
                display_name=args.display_name,
                db_path=db_arg,
            )
        elif cmd == "grant":
            result = grant_roles(
                args.principal_id,
                args.roles,
                tenant_id=args.tenant_id,
                granted_by=args.granted_by,
                db_path=db_arg,
            )
        elif cmd == "revoke":
            result = revoke_roles(
                args.principal_id,
                args.roles,
                revoke_all=args.revoke_all,
                granted_by=args.granted_by,
                db_path=db_arg,
            )
        elif cmd == "prune-principal":
            result = prune_principal(
                args.principal_id,
                force=args.force,
                granted_by=args.granted_by,
                db_path=db_arg,
            )
        elif cmd == "bootstrap-local":
            result = bootstrap_local_principal(
                args.principal_id,
                tenant_id=args.tenant_id,
                ops_read=args.ops_read,
                display_name=args.display_name,
                db_path=db_arg,
            )
        else:
            raise RBACCLIError(f"Unknown subcommand: {cmd}")

        if use_json:
            print(json.dumps(result, indent=2))
        elif cmd == "create":
            print(f"{result.get('status', 'ok')}: principal={result.get('principal_id')}")
        elif cmd == "prune-principal":
            print(
                f"{result.get('status', 'ok')}: principal={result.get('principal_id')} "
                f"revoked_roles={','.join(result.get('revoked_roles', [])) or '-'}"
            )
        else:
            print(
                f"{result.get('status', 'ok')}: principal={result.get('principal_id')} "
                f"roles={','.join(result.get('roles', [])) or '-'}"
            )
        return 0
    except RBACCLIError as exc:
        if use_json:
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except sqlite3.OperationalError:
        msg = "RBAC tables unavailable or database locked"
        if use_json:
            print(json.dumps({"error": msg}))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1
    except Exception:
        msg = "Unexpected RBAC CLI failure"
        if use_json:
            print(json.dumps({"error": msg}))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(auth_main(sys.argv[1:]))
