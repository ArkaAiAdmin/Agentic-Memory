"""SSO (OIDC + SAML) MCP verbs for agentic-memory.

These are ADMIN operations exposed ONLY through the ``memory_maintenance``
router (Hard Rule 6). They are registered as ``@mcp.tool()`` functions so
they inherit the standard MCP surface plumbing, but ``memory_mcp.py``
removes them from the public tool list — they are reachable solely via
``memory_maintenance(operation="<op>")``.

Operations:
  * login_url        — build a provider authorization / SSO URL
  * callback         — exchange a provider callback for a local JWT + principal
  * whoami           — introspect a locally-issued JWT
  * rotate_key       — rotate the signing key (revoke old, mint new)
  * sso_sync_metadata— fetch + cache IdP metadata (SAML metadata / OIDC doc)
  * sso_idp_list     — list configured IdPs
  * sso_idp_add      — register a new IdP in memory.toml
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict

if TYPE_CHECKING:
    from infra.authlib_sso import SsoProviderConfig

from mcp_surface.mcp_common import with_audit
from mcp_surface.mcp_instance import mcp

_IDP_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_idp_id(idp_id: str) -> str | None:
    """Return structured JSON error if *idp_id* violates ``^[a-z0-9_-]{1,64}$``."""
    if not isinstance(idp_id, str) or not _IDP_ID_RE.fullmatch(idp_id):
        return json.dumps({
            "error": "invalid_idp_id",
            "message": "idp_id must match ^[a-z0-9_-]{1,64}$",
        })
    return None


def _validate_db_path(db_path: str) -> str | None:
    """Reject null bytes and parent-directory traversal segments in *db_path*."""
    if not db_path:
        return None
    if "\x00" in db_path:
        return _err(ErrorCode.INVALID_PARAMS, "db_path contains null byte")
    parts = Path(db_path).parts
    if ".." in parts:
        return _err(ErrorCode.INVALID_PARAMS, "db_path must not contain traversal segments")
    return None


def _toml_load(fh) -> Dict[str, Any]:
    """Load TOML from a binary file handle using stdlib tomllib (Python 3.11+)."""
    import tomllib

    return tomllib.load(fh)


def _toml_dump(data: Dict[str, Any], fh) -> None:
    """Strict TOML serializer using tomli_w/tomlkit when installed, else validated fallback."""
    for mod_name in ("tomli_w", "tomlkit"):
        try:
            mod = importlib.import_module(mod_name)
            fh.write(mod.dumps(data))
            return
        except ImportError:
            continue

    def _validate_key(key: str) -> str:
        if not isinstance(key, str) or not _TOML_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid TOML key: {key!r}")
        return key

    def _scalar(v: Any) -> str:
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return repr(v)
        if isinstance(v, str):
            return (
                '"'
                + v
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", "\\n")
                .replace("\r", "\\r")
                + '"'
            )
        if isinstance(v, list):
            if any(isinstance(item, dict) for item in v):
                raise ValueError("nested array-of-tables must be emitted with [[...]]")
            return "[" + ", ".join(_scalar(item) for item in v) + "]"
        raise ValueError(f"unsupported TOML value type: {type(v).__name__}")

    def _emit_table(
        d: Dict[str, Any],
        prefix: tuple[str, ...],
        *,
        emit_header: bool = True,
    ) -> None:
        scalars: list[tuple[str, Any]] = []
        tables: list[tuple[str, Dict[str, Any]]] = []
        arrays_of_tables: list[tuple[str, list[Dict[str, Any]]]] = []
        for raw_key, value in d.items():
            key = _validate_key(str(raw_key))
            if isinstance(value, dict) and value:
                tables.append((key, value))
            elif isinstance(value, dict):
                scalars.append((key, {}))
            elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
                arrays_of_tables.append((key, value))
            else:
                scalars.append((key, value))
        if emit_header and prefix and scalars:
            fh.write(f"[{'.'.join(prefix)}]\n")
        for key, value in scalars:
            if isinstance(value, dict):
                fh.write(f"{key} = {{}}\n")
            else:
                fh.write(f"{key} = {_scalar(value)}\n")
        for key, sub in tables:
            _emit_table(sub, prefix + (key,))
        for key, items in arrays_of_tables:
            for item in items:
                fh.write(f"[[{'.'.join(prefix + (key,))}]]\n")
                _emit_table(item, prefix + (key,), emit_header=False)

    _emit_table(data, ())


_SSO_EXPORTS = frozenset({
    "IdPMetadataCache",
    "KeyManager",
    "SsoConfigError",
    "SsoError",
    "SsoProviderConfig",
    "SsoSession",
    "resolve_or_create_principal",
    "sign_token",
    "verify_token",
})


def _load_sso() -> Any:
    """Lazily import ``infra.authlib_sso`` on first SSO operation."""
    from infra import authlib_sso

    return authlib_sso


def _sso_attr(name: str) -> Any:
    """Resolve an SSO symbol, honoring module-level patches before ``_load_sso()``."""
    if name in globals():
        return globals()[name]
    return getattr(_load_sso(), name)


def _is_sso_error(exc: BaseException) -> bool:
    """Return True if *exc* is an ``SsoError`` without triggering lazy import."""
    sso_err = globals().get("SsoError")
    if sso_err is None:
        sso_mod = sys.modules.get("infra.authlib_sso")
        sso_err = getattr(sso_mod, "SsoError", None)
    return sso_err is not None and isinstance(exc, sso_err)


def __getattr__(name: str) -> Any:
    if name in _SSO_EXPORTS:
        return getattr(_load_sso(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


from infra.audit import enqueue_audit
from infra.infrastructure import ErrorCode, _err
from infra.infrastructure import resolve_active_memory_dir
from infra._lazy_imports import open_db

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config + DB helpers
# ---------------------------------------------------------------------------

def _resolve_db_path(db_path: str = "") -> str:
    if db_path:
        return str(db_path)
    return str(resolve_active_memory_dir() / "memory.db")


def _sso_config_path() -> Path:
    override = os.environ.get("MEMORY_CONFIG_PATH")
    if override:
        p = Path(override)
        if not p.is_absolute():
            p = (Path(__file__).resolve().parent.parent / p).resolve()
        return p
    return Path(__file__).resolve().parent.parent / "memory.toml"


def _load_sso_config() -> Dict[str, Any]:
    """Return the ``[memory.auth.sso]`` config block (empty dict if absent)."""
    path = _sso_config_path()
    if not path.exists():
        return {}
    try:
        with open(path, "rb") as fh:
            data = _toml_load(fh)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to parse memory.toml: %s", exc)
        return {}
    return data.get("memory", {}).get("auth", {}).get("sso", {}) or {}


def _get_principal_id() -> str | None:
    try:
        from agent_context import get_agent

        ctx = get_agent()
        agent_id = getattr(ctx, "agent_id", None)
        if agent_id:
            return str(agent_id).lower()
    except Exception:
        pass
    return None


def _authorize_auth_verb(
    action: str,
    resource: str,
    db_path: str,
    *,
    tenant_id: str | None = None,
) -> str | None:
    """Enforce RBAC + tenant scoping via ``infra.authorizer.mcp_authorize``."""
    try:
        from infra.authorizer import log_authorization_decision, mcp_authorize

        principal_id = _get_principal_id()
        allowed = mcp_authorize(
            principal_id=principal_id,
            action=action,
            resource=resource,
            db_path=db_path or None,
            tenant_id=tenant_id,
        )
        log_authorization_decision(
            principal_id=principal_id,
            action=action,
            resource=resource,
            allowed=allowed,
            db_path=db_path or None,
            tenant_id=tenant_id,
        )
        if not allowed:
            return _err(
                ErrorCode.AUTHORIZATION_DENIED,
                f"Not authorized for '{action}' on '{resource}'.",
            )
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("mcp_auth authorization failed closed: %s", exc)
        return _err(ErrorCode.AUTHORIZATION_DENIED, "Authorization check failed")


def _build_provider_config(name: str) -> SsoProviderConfig:
    """Build a :class:`SsoProviderConfig` from memory.toml by IdP name."""
    from infra.crypto import decrypt_secret, is_encrypted_secret

    sso_cfg = _load_sso_config()
    idps = sso_cfg.get("idps", {}) or {}
    entry = idps.get(name)
    if not entry:
        raise _sso_attr("SsoConfigError")(
            f"Unknown SSO provider '{name}'. Known: {', '.join(sorted(idps)) or '<none>'}"
        )
    entry = dict(entry)
    if "client_secret" in entry and is_encrypted_secret(entry["client_secret"]):
        entry["client_secret"] = decrypt_secret(entry["client_secret"])
    kind = entry.pop("kind", "oidc")
    return _sso_attr("SsoProviderConfig")(name=name, kind=kind, **entry)


# ---------------------------------------------------------------------------
# Verbs (ADMIN — reachable only via memory_maintenance)
# ---------------------------------------------------------------------------

@mcp.tool()
@with_audit("memory_login_url")
def memory_login_url(provider: str, redirect_uri: str = "", db_path: str = "") -> str:
    """Build a provider login/authorization URL for an SSO flow.

    Args:
        provider: IdP name as configured in [memory.auth.sso.idps].
        redirect_uri: Where the IdP should redirect after auth.
        db_path: Memory DB path (defaults to the active store).
    """
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    try:
        cfg = _build_provider_config(provider)
        auth_err = _authorize_auth_verb("read", "ops", resolved_db, tenant_id=cfg.tenant_id or None)
        if auth_err:
            return auth_err
        import secrets
        import time

        eff_state = secrets.token_urlsafe(32)
        eff_redirect = redirect_uri or cfg.entity_id or ""
        session = _sso_attr("SsoSession")(cfg)
        url = session.authorization_url(eff_redirect, state=eff_state)
        if cfg.kind == "oidc":
            nonce = getattr(session, "_nonce", None) or ""
            if not nonce:
                return _err(ErrorCode.AUTHORIZATION_DENIED, "OIDC session failed to generate nonce")
            now = time.time()
            expires_at = now + 600.0
            with open_db(Path(resolved_db), write=True) as conn:
                conn.execute("DELETE FROM sso_oidc_states WHERE expires_at <= ?", (now,))
                conn.execute(
                    "INSERT INTO sso_oidc_states (state, nonce, provider, redirect_uri, expires_at, consumed_at) "
                    "VALUES (?, ?, ?, ?, ?, NULL)",
                    (eff_state, nonce, provider, eff_redirect, expires_at),
                )
        return json.dumps({"provider": provider, "login_url": url, "state": eff_state})
    except Exception as exc:  # noqa: BLE001
        if _is_sso_error(exc):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_login_url failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_callback")
def memory_callback(
    provider: str,
    code: str = "",
    id_token: str = "",
    saml_response: str = "",
    state: str = "",
    db_path: str = "",
) -> str:
    """Exchange an SSO provider callback for a local JWT + principal.

    Creates the ``principals`` row on first login (linking
    ``principal_identities``), mints a local JWT signed with the active
    ``idem_token_key``, and writes an audit row tagged with principal_id.
    """
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    try:
        cfg = _build_provider_config(provider)
        auth_err = _authorize_auth_verb("write", "ops", resolved_db, tenant_id=cfg.tenant_id or None)
        if auth_err:
            return auth_err
        session = _sso_attr("SsoSession")(cfg)
        if cfg.kind == "oidc":
            import time

            if not state:
                return _err(ErrorCode.AUTHORIZATION_DENIED, "OIDC state missing")
            now = time.time()
            with open_db(Path(resolved_db), write=True) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT nonce, redirect_uri FROM sso_oidc_states "
                        "WHERE state = ? AND provider = ? AND consumed_at IS NULL AND expires_at > ?",
                        (state, provider, now),
                    ).fetchone()
                    if not row:
                        conn.execute("ROLLBACK")
                        return _err(
                            ErrorCode.AUTHORIZATION_DENIED,
                            "OIDC state invalid, expired, or already consumed",
                        )
                    cur = conn.execute(
                        "UPDATE sso_oidc_states SET consumed_at = ? "
                        "WHERE state = ? AND provider = ? AND consumed_at IS NULL AND expires_at > ?",
                        (now, state, provider, now),
                    )
                    if cur.rowcount != 1:
                        conn.execute("ROLLBACK")
                        return _err(
                            ErrorCode.AUTHORIZATION_DENIED,
                            "OIDC state already consumed",
                        )
                    conn.execute("COMMIT")
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                nonce_val, redirect_uri_val = row
            session._expected_state = state
            session._nonce = nonce_val
            session._redirect_uri = redirect_uri_val
            session._state_consumed = False
        cert = getattr(cfg, "signing_cert_pem", None) or cfg.__dict__.get("signing_cert_pem") or None
        metadata_xml = None
        jwks = None
        if cfg.kind == "oidc" and cfg.jwks_url:
            jwks = _load_sso().fetch_jwks(cfg.jwks_url)
        if cfg.kind == "saml" and saml_response and not cert:
            idp_cache = _sso_attr("IdPMetadataCache")
            with open_db(Path(resolved_db), write=False) as _meta_conn:
                metadata_xml = idp_cache.get(_meta_conn, provider)
            if metadata_xml:
                cert = idp_cache.parse_saml_signing_cert(metadata_xml)
        identity = session.parse_callback(
            code=code or None,
            id_token=id_token or None,
            saml_response=saml_response or None,
            jwks=jwks,
            cert_pem=cert,
            metadata_xml=metadata_xml,
            state=state or None,
        )
        if cfg.kind == "saml" and saml_response:
            # Cryptographic signature verification is required and fails
            # closed when pyxmlsec is unavailable (no silent acceptance).
            _load_sso().verify_saml_signature(
                saml_response,
                cert_pem=cert,
                expected_audience=cfg.entity_id or None,
            )
        with open_db(Path(resolved_db)) as conn:
            principal_id = _sso_attr("resolve_or_create_principal")(
                conn, identity, tenant_id=cfg.tenant_id or "default"
            )
            token, kid = _sso_attr("sign_token")(
                conn,
                {
                    "sub": identity.external_sub,
                    "provider": provider,
                    "tenant_id": cfg.tenant_id or "default",
                },
            )
        enqueue_audit(
            db_path=resolved_db,
            tool="sso_callback",
            args={"provider": provider, "external_sub": identity.external_sub},
            principal_id=principal_id,
        )
        return json.dumps({
            "principal_id": principal_id,
            "external_sub": identity.external_sub,
            "provider": provider,
            "token": token,
            "kid": kid,
        })
    except Exception as exc:  # noqa: BLE001
        if _is_sso_error(exc):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_callback failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_whoami")
def memory_whoami(token: str, db_path: str = "") -> str:
    """Introspect a locally-issued SSO JWT. Returns the principal claims."""
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    auth_err = _authorize_auth_verb("read", "ops", resolved_db)
    if auth_err:
        return auth_err
    try:
        with open_db(Path(resolved_db)) as conn:
            claims = _sso_attr("verify_token")(conn, token)
        return json.dumps({"valid": True, "claims": claims})
    except Exception as exc:  # noqa: BLE001
        if _is_sso_error(exc):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_whoami failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_rotate_key")
def memory_rotate_key(db_path: str = "") -> str:
    """Rotate the SSO signing key: revoke the current active key, mint a new one."""
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    auth_err = _authorize_auth_verb("admin", "ops", resolved_db)
    if auth_err:
        return auth_err
    try:
        key_manager = _sso_attr("KeyManager")
        with open_db(Path(resolved_db)) as conn:
            old = key_manager.get_active(conn)
            old_kid = old["kid"] if old else None
            if old_kid:
                key_manager.revoke(conn, old_kid)
            new_kid = key_manager.generate(conn)
        return json.dumps({
            "previous_kid": old_kid,
            "new_kid": new_kid,
            "rotated_at": _now_iso(),
        })
    except Exception as exc:  # noqa: BLE001
        if _is_sso_error(exc):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_rotate_key failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_sso_sync_metadata")
def memory_sso_sync_metadata(
    idp_id: str,
    metadata_url: str = "",
    force: bool = False,
    db_path: str = "",
) -> str:
    """Fetch and cache IdP metadata (SAML metadata XML or OIDC discovery doc).

    Caches into ``sso_idp_cache`` and on disk under ``memory/.auth_cache/``.
    Returns the discovered SSO URL when present.
    """
    id_err = _validate_idp_id(idp_id)
    if id_err:
        return id_err
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    auth_err = _authorize_auth_verb("admin", "ops", resolved_db)
    if auth_err:
        return auth_err
    try:
        cfg = _load_sso_config().get("idps", {}).get(idp_id, {})
        url = metadata_url or cfg.get("metadata_url", "")
        if not url:
            raise _sso_attr("SsoConfigError")(f"No metadata_url for IdP '{idp_id}'")
        idp_cache = _sso_attr("IdPMetadataCache")
        with open_db(Path(resolved_db)) as conn:
            xml_text = idp_cache.fetch(
                conn, idp_id, url, force=force, timeout=10.0
            )
            try:
                sso_url = idp_cache.parse_saml_sso_url(xml_text)
            except Exception as _parse_exc:
                if not _is_sso_error(_parse_exc):
                    raise
                sso_url = ""
        cache_dir = (resolve_active_memory_dir() / ".auth_cache").resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = (cache_dir / f"{idp_id}.xml").resolve()
        if not target.is_relative_to(cache_dir):
            return json.dumps({
                "error": "invalid_idp_id",
                "message": "Resolved metadata cache path escapes cache directory",
            })
        target.write_text(xml_text, encoding="utf-8")
        return json.dumps({"idp_id": idp_id, "sso_url": sso_url, "cached": True})
    except Exception as exc:  # noqa: BLE001
        if _is_sso_error(exc):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_sso_sync_metadata failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_sso_idp_list")
def memory_sso_idp_list(db_path: str = "") -> str:
    """List configured SSO identity providers."""
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    auth_err = _authorize_auth_verb("read", "ops", resolved_db)
    if auth_err:
        return auth_err
    try:
        sso = _load_sso_config()
        idps = sso.get("idps", {}) or {}
        out = [
            {"name": name, "kind": entry.get("kind", "oidc")}
            for name, entry in idps.items()
        ]
        return json.dumps({"idps": out, "count": len(out)})
    except Exception as exc:  # noqa: BLE001
        logger.warning("memory_sso_idp_list failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


@mcp.tool()
@with_audit("memory_sso_idp_add")
def memory_sso_idp_add(
    name: str,
    kind: str = "oidc",
    client_id: str = "",
    client_secret: str = "",
    authorize_url: str = "",
    token_url: str = "",
    jwks_url: str = "",
    issuer: str = "",
    metadata_url: str = "",
    entity_id: str = "",
    tenant_id: str = "default",
    db_path: str = "",
) -> str:
    """Register a new SSO IdP in memory.toml under [memory.auth.sso.idps].

    Secrets (client_secret) are encrypted at rest and never returned.
    """
    id_err = _validate_idp_id(name)
    if id_err:
        return id_err
    db_err = _validate_db_path(db_path)
    if db_err:
        return db_err
    resolved_db = _resolve_db_path(db_path)
    auth_err = _authorize_auth_verb("admin", "ops", resolved_db, tenant_id=tenant_id or None)
    if auth_err:
        return auth_err
    try:
        _add_idp_to_toml(
            name, kind,
            client_id=client_id, client_secret=client_secret,
            authorize_url=authorize_url, token_url=token_url, jwks_url=jwks_url,
            issuer=issuer, metadata_url=metadata_url, entity_id=entity_id,
            tenant_id=tenant_id,
        )
        return json.dumps({"added": True, "name": name, "kind": kind})
    except Exception as exc:  # noqa: BLE001
        _sso_mod = sys.modules.get("infra.authlib_sso")
        _sso_err = getattr(_sso_mod, "SsoError", None)
        if _sso_err is not None and isinstance(exc, _sso_err):
            return _err(ErrorCode.AUTHORIZATION_DENIED, str(exc))
        logger.warning("memory_sso_idp_add failed: %s", exc)
        return _err(ErrorCode.INVALID_PARAMS, str(exc))


# ---------------------------------------------------------------------------
# TOML IdP registration (atomic, 0600, encrypted client_secret)
# ---------------------------------------------------------------------------

def _add_idp_to_toml(name: str, kind: str, **fields: Any) -> None:
    if not isinstance(name, str) or not _IDP_ID_RE.fullmatch(name):
        raise ValueError("invalid_idp_id")
    from infra.crypto import encrypt_secret, is_encrypted_secret

    path = _sso_config_path()
    data: Dict[str, Any] = {}
    if path.exists():
        with open(path, "rb") as fh:
            data = _toml_load(fh)
    memory = data.setdefault("memory", {})
    auth = memory.setdefault("auth", {})
    sso = auth.setdefault("sso", {})
    idps = sso.setdefault("idps", {})
    # Only persist non-empty fields; envelope-encrypt client_secret at rest.
    entry = {"kind": kind}
    for k, v in fields.items():
        if v not in ("", None):
            if k == "client_secret" and isinstance(v, str) and not is_encrypted_secret(v):
                entry[k] = encrypt_secret(v)
            else:
                entry[k] = v
    idps[name] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".memory.toml.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            _toml_dump(data, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _now_iso() -> str:
    import time

    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
