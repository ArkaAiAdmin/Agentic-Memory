"""Role-Based Access Control engine for agentic-memory.

Phase 1 implementation: SQLite-backed RBAC with:
  - principals (users, services, agents)
  - roles (admin, writer, reader, etc.)
  - role_bindings (principal ↔ role)
  - policies (role → resource + action → effect)
  - acl_overrides (per-principal explicit allow/deny)

All queries use parameterised SQL — no f-string interpolation.
Fail-closed on errors (deny on exception) except where noted.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from infra.db import AnyConnection

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class Principal:
    """An authenticated identity (user, service, or agent)."""
    id: str
    kind: str  # 'user', 'service', 'agent'
    tenant_id: str
    display_name: str = ""


@dataclass
class Role:
    """A named role with a set of policies."""
    id: str
    name: str
    tenant_id: str
    description: str = ""


@dataclass
class Permission:
    """A single resource+action pair with allow/deny effect."""
    resource: str
    action: str
    effect: str = "allow"  # 'allow' or 'deny'


# ---------------------------------------------------------------------------
# RBAC queries
# ---------------------------------------------------------------------------

def check_permission(
    conn: AnyConnection,
    principal_id: str,
    resource: str,
    action: str,
) -> bool:
    """Check if *principal_id* has permission for *resource*+*action*.

    Evaluation order (highest priority first):
      1. ACL overrides — explicit per-principal grant/deny (deny beats allow).
      2. Policies via role bindings — explicit deny beats allow.
      3. Default: **deny**.

    A deny in ACL overrides or role policies always wins over any allow.
    """
    # 1. ACL overrides (explicit grant/deny; deny always wins over allow)
    try:
        rows = conn.execute(
            "SELECT effect FROM acl_overrides "
            "WHERE principal_id = ? AND resource_id = ? AND action = ?",
            (principal_id, resource, action),
        ).fetchall()
        if rows:
            effects = {str(r[0]).strip().lower() for r in rows if r[0] is not None}
            if "deny" in effects:
                return False
            return "allow" in effects
    except Exception as exc:
        # acl_overrides table may not exist yet — treat as no override.
        logger.debug("acl_overrides query failed (table may not exist): %s", exc)

    # 2. Policies via role bindings (explicit deny always wins over allow)
    try:
        # Check if policies table has an 'effect' column
        has_effect = any(
            col[1] == "effect"
            for col in conn.execute("PRAGMA table_info(policies)").fetchall()
        )
        if has_effect:
            deny_row = conn.execute(
                "SELECT 1 FROM role_bindings rb "
                "JOIN policies p ON p.role_id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "  AND (p.resource = ? OR p.resource = '*' OR ? LIKE p.resource || '/%') "
                "  AND (p.action = ? OR p.action = '*') "
                "  AND LOWER(p.effect) = 'deny' "
                "LIMIT 1",
                (principal_id, resource, resource, action),
            ).fetchone()
            if deny_row is not None:
                return False
            row = conn.execute(
                "SELECT 1 FROM role_bindings rb "
                "JOIN policies p ON p.role_id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "  AND (p.resource = ? OR p.resource = '*' OR ? LIKE p.resource || '/%') "
                "  AND (p.action = ? OR p.action = '*') "
                "  AND (p.effect IS NULL OR LOWER(p.effect) = 'allow') "
                "LIMIT 1",
                (principal_id, resource, resource, action),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM role_bindings rb "
                "JOIN policies p ON p.role_id = rb.role_id "
                "WHERE rb.principal_id = ? "
                "  AND (p.resource = ? OR p.resource = '*' OR ? LIKE p.resource || '/%') "
                "  AND (p.action = ? OR p.action = '*') "
                "LIMIT 1",
                (principal_id, resource, resource, action),
            ).fetchone()
        if row is not None:
            return True
    except Exception as exc:
        logger.debug("policy query failed (tables may not exist): %s", exc)

    # 3. Default: deny
    return False


def get_principal_roles(conn: AnyConnection, principal_id: str) -> list[str]:
    """Return list of role names for *principal_id*."""
    try:
        rows = conn.execute(
            "SELECT r.name FROM role_bindings rb "
            "JOIN roles r ON r.id = rb.role_id "
            "WHERE rb.principal_id = ?",
            (principal_id,),
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as exc:
        logger.debug("get_principal_roles failed: %s", exc)
        return []


def _audit_columns(conn: AnyConnection) -> set[str]:
    """Return column names currently present on ``principal_roles_audit``."""
    try:
        return {
            str(col[1])
            for col in conn.execute("PRAGMA table_info(principal_roles_audit)").fetchall()
        }
    except Exception:
        return set()


def _insert_audit_row(
    conn: AnyConnection,
    *,
    principal_id: str,
    role_id: str,
    action: str,
    performed_by: str | None,
    tenant_id: str | None = None,
    resource_id: str | None = None,
    effect: str | None = None,
    reason: str | None = None,
) -> None:
    """Insert an audit row into ``principal_roles_audit`` across v45/v92 schemas."""
    cols = _audit_columns(conn)
    names = ["principal_id", "role_id", "action", "performed_by"]
    vals: list[object] = [principal_id, role_id, action, performed_by]
    if "reason" in cols:
        names.append("reason")
        vals.append(reason)
    if "tenant_id" in cols:
        names.append("tenant_id")
        vals.append(tenant_id)
    if "resource_id" in cols:
        names.append("resource_id")
        vals.append(resource_id)
    if "effect" in cols:
        names.append("effect")
        vals.append(effect)
    placeholders = ", ".join("?" for _ in names)
    conn.execute(
        f"INSERT INTO principal_roles_audit ({', '.join(names)}) VALUES ({placeholders})",
        tuple(vals),
    )


def grant_role(
    conn: AnyConnection,
    principal_id: str,
    role_id: str,
    granted_by: str | None = None,
    *,
    tenant_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """Grant *role_id* to *principal_id*. Returns True on success."""
    try:
        conn.execute(
            "INSERT OR IGNORE INTO role_bindings (principal_id, role_id, granted_by) "
            "VALUES (?, ?, ?)",
            (principal_id, role_id, granted_by),
        )
        _insert_audit_row(
            conn,
            principal_id=principal_id,
            role_id=role_id,
            action="grant",
            performed_by=granted_by,
            tenant_id=tenant_id,
            reason=reason,
        )
        conn.commit()
        return True
    except Exception as exc:
        logger.warning("grant_role failed: %s", exc)
        return False


def revoke_role(
    conn: AnyConnection,
    principal_id: str,
    role_id: str,
    performed_by: str | None = None,
    *,
    tenant_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """Revoke *role_id* from *principal_id*. Returns True on success."""
    try:
        conn.execute(
            "DELETE FROM role_bindings WHERE principal_id = ? AND role_id = ?",
            (principal_id, role_id),
        )
        _insert_audit_row(
            conn,
            principal_id=principal_id,
            role_id=role_id,
            action="revoke",
            performed_by=performed_by,
            tenant_id=tenant_id,
            reason=reason,
        )
        conn.commit()
        return True
    except Exception as exc:
        logger.warning("revoke_role failed: %s", exc)
        return False


_VALID_ACL_ACTIONS = frozenset({"read", "write", "delete", "admin", "export", "compliance"})
_VALID_ACL_EFFECTS = frozenset({"allow", "deny"})


def upsert_acl_override(
    conn: AnyConnection,
    principal_id: str,
    resource_id: str,
    action: str,
    effect: str,
    *,
    granted_by: str | None = None,
    tenant_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """Insert or update an ACL override without ``INSERT OR REPLACE`` and audit it."""
    norm_action = (action or "").strip().lower()
    norm_effect = (effect or "").strip().lower()
    if norm_action not in _VALID_ACL_ACTIONS:
        logger.warning("upsert_acl_override rejected invalid action: %r", action)
        return False
    if norm_effect not in _VALID_ACL_EFFECTS:
        logger.warning("upsert_acl_override rejected invalid effect: %r", effect)
        return False
    try:
        existing = conn.execute(
            "SELECT id FROM acl_overrides "
            "WHERE principal_id = ? AND resource_id = ? AND action = ?",
            (principal_id, resource_id, norm_action),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE acl_overrides SET effect = ?, granted_by = ?, granted_at = datetime('now') "
                "WHERE id = ?",
                (norm_effect, granted_by, existing[0]),
            )
        else:
            conn.execute(
                "INSERT INTO acl_overrides (principal_id, resource_id, action, effect, granted_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (principal_id, resource_id, norm_action, norm_effect, granted_by),
            )
        _insert_audit_row(
            conn,
            principal_id=principal_id,
            role_id="",
            action="acl_upsert",
            performed_by=granted_by,
            tenant_id=tenant_id,
            resource_id=resource_id,
            effect=norm_effect,
            reason=reason,
        )
        conn.commit()
        return True
    except Exception as exc:
        logger.warning("upsert_acl_override failed: %s", exc)
        return False


def delete_acl_override(
    conn: AnyConnection,
    principal_id: str,
    resource_id: str,
    action: str,
    *,
    performed_by: str | None = None,
    tenant_id: str | None = None,
    reason: str | None = None,
) -> bool:
    """Delete an ACL override and record an audit row."""
    norm_action = (action or "").strip().lower()
    try:
        cur = conn.execute(
            "DELETE FROM acl_overrides "
            "WHERE principal_id = ? AND resource_id = ? AND action = ?",
            (principal_id, resource_id, norm_action),
        )
        _insert_audit_row(
            conn,
            principal_id=principal_id,
            role_id="",
            action="acl_delete",
            performed_by=performed_by,
            tenant_id=tenant_id,
            resource_id=resource_id,
            reason=reason,
        )
        conn.commit()
        return cur.rowcount > 0
    except Exception as exc:
        logger.warning("delete_acl_override failed: %s", exc)
        return False


def list_principals(conn: sqlite3.Connection) -> list[dict]:
    """Return all principals with their roles."""
    try:
        rows = conn.execute(
            "SELECT p.id, p.kind, p.tenant_id, p.display_name "
            "FROM principals p ORDER BY p.id"
        ).fetchall()
        result = []
        for r in rows:
            roles = get_principal_roles(conn, r[0])
            result.append({
                "id": r[0],
                "kind": r[1],
                "tenant_id": r[2],
                "display_name": r[3] or "",
                "roles": roles,
            })
        return result
    except Exception as exc:
        logger.debug("list_principals failed: %s", exc)
        return []


def list_policies(conn: sqlite3.Connection, role_id: str | None = None) -> list[dict]:
    """Return policies, optionally filtered by role_id."""
    try:
        if role_id:
            rows = conn.execute(
                "SELECT id, role_id, resource, action, effect "
                "FROM policies WHERE role_id = ?",
                (role_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, role_id, resource, action, effect FROM policies"
            ).fetchall()
        return [
            {"id": r[0], "role_id": r[1], "resource": r[2], "action": r[3], "effect": r[4]}
            for r in rows
        ]
    except Exception as exc:
        logger.debug("list_policies failed: %s", exc)
        return []


def rbac_stats(conn: sqlite3.Connection) -> dict:
    """Return summary counts for the RBAC subsystem."""
    stats: dict = {}
    for table, key in [
        ("principals", "principals"),
        ("roles", "roles"),
        ("role_bindings", "role_bindings"),
        ("policies", "policies"),
        ("acl_overrides", "acl_overrides"),
    ]:
        try:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            stats[key] = row[0] if row else 0
        except Exception:
            stats[key] = 0
    return stats


# ---------------------------------------------------------------------------
# Default role seeding
# ---------------------------------------------------------------------------

_DEFAULT_ROLES: list[tuple[str, str, str]] = [
    # (name, tenant_id, description)
    ("memory:read", "default", "Read access to memories"),
    ("memory:write", "default", "Write access to memories"),
    ("memory:delete", "default", "Delete access to memories"),
    ("memory:admin", "default", "Full admin access to memories"),
    ("ops:read", "default", "Read access to operational data"),
    ("ops:admin", "default", "Full admin access to operational data"),
]

# (role_name, resource, action)
_DEFAULT_POLICIES: list[tuple[str, str, str]] = [
    ("memory:read", "memory", "read"),
    ("memory:write", "memory", "write"),
    ("memory:delete", "memory", "delete"),
    ("memory:admin", "memory", "read"),
    ("memory:admin", "memory", "write"),
    ("memory:admin", "memory", "delete"),
    ("memory:admin", "memory", "admin"),
    ("ops:read", "ops", "read"),
    ("ops:admin", "ops", "read"),
    ("ops:admin", "ops", "write"),
    ("ops:admin", "ops", "admin"),
]


def seed_default_roles(conn: sqlite3.Connection, tenant_id: str = "default") -> int:
    """Insert default roles and policies if they don't already exist.

    Idempotent: re-running is a no-op. Returns the number of new roles inserted.
    """
    inserted = 0
    try:
        for name, tid, desc in _DEFAULT_ROLES:
            role_id = f"role:{name}:{tid}"
            existing = conn.execute(
                "SELECT id FROM roles WHERE name = ? AND tenant_id = ?",
                (name, tid),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO roles (id, name, tenant_id, description) VALUES (?, ?, ?, ?)",
                    (role_id, name, tid, desc),
                )
                inserted += 1

        for role_name, resource, action in _DEFAULT_POLICIES:
            role_row = conn.execute(
                "SELECT id FROM roles WHERE name = ? AND tenant_id = ?",
                (role_name, tenant_id),
            ).fetchone()
            if role_row is None:
                continue
            role_id = role_row[0]
            existing = conn.execute(
                "SELECT id FROM policies WHERE role_id = ? AND resource = ? AND action = ?",
                (role_id, resource, action),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO policies (role_id, resource, action) VALUES (?, ?, ?)",
                    (role_id, resource, action),
                )

        conn.commit()
    except Exception as exc:
        logger.warning("seed_default_roles failed: %s", exc)
    return inserted
