"""DP-3 Envelope encryption (AES-256-GCM) and Ed25519 keypair helpers.

Secrets wrapped with :func:`encrypt_secret` use the versioned wire format::

    enc:v1:<standard-base64(12-byte-nonce || ciphertext || 16-byte-GCM-tag)>

The 256-bit Key Encryption Key (KEK) is loaded from ``MEMORY_MASTER_KEY``
(hex or base64 encoding of exactly 32 bytes), or from a ``0600`` key file
(``<memory_dir>/.master_key``) created atomically with ``O_CREAT|O_EXCL``.

Fail-closed contract:
  - :func:`decrypt_secret` rejects unencrypted values, malformed envelopes,
    missing KEKs, wrong KEK lengths, and tampered ciphertexts.
  - No plaintext secret or key material is ever logged or included in errors.
"""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENCRYPTED_PREFIX = "enc:v1:"
_KEY_BYTES = 32
_NONCE_BYTES = 12


class CryptoError(RuntimeError):
    """Raised when KEK loading, encryption, or decryption fails closed."""


def _parse_key_material(raw: str, *, source: str) -> bytes:
    """Decode a 256-bit key from 64-char hex or base64 (standard/urlsafe)."""
    text = raw.strip()
    if not text:
        raise CryptoError(f"Master key from {source} is empty")
    if len(text) == _KEY_BYTES * 2:
        try:
            key = bytes.fromhex(text)
            if len(key) == _KEY_BYTES:
                return key
        except ValueError:
            pass
    padded = text + ("=" * (-len(text) % 4))
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            key = decoder(padded.encode("ascii"))
            if len(key) == _KEY_BYTES:
                return key
        except (ValueError, binascii.Error, UnicodeEncodeError):
            continue
    raise CryptoError(f"Master key from {source} must decode to exactly {_KEY_BYTES} bytes")


def _default_master_key_path() -> Path:
    from infra.infrastructure import resolve_active_memory_dir

    return resolve_active_memory_dir() / ".master_key"


def load_master_key(
    *,
    key_path: Path | str | None = None,
    create: bool = True,
) -> bytes:
    """Load the 256-bit KEK from ``MEMORY_MASTER_KEY`` or ``.master_key``.

    When ``MEMORY_MASTER_KEY`` is set (non-blank), it always takes precedence
    and invalid values fail closed. Otherwise the key file at ``key_path``
    (default: ``<active_memory_dir>/.master_key``) is read, or atomically
    created with mode ``0600`` via ``O_CREAT|O_EXCL`` if ``create=True``.
    """
    env_raw = os.environ.get("MEMORY_MASTER_KEY")
    if env_raw is not None and env_raw.strip():
        return _parse_key_material(env_raw, source="MEMORY_MASTER_KEY")

    path = Path(key_path) if key_path is not None else _default_master_key_path()
    if path.exists():
        import stat
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            try:
                os.chmod(path, 0o600)
                mode = stat.S_IMODE(path.stat().st_mode)
            except OSError as exc:
                raise CryptoError(
                    f"Master key at {path} has insecure permissions {oct(mode)} and chmod 0600 failed: {exc}"
                ) from exc
            if mode & 0o077:
                raise CryptoError(f"Master key at {path} must have 0600 permissions, got {oct(mode)}")
        return _parse_key_material(path.read_text(encoding="utf-8"), source=str(path))

    if not create:
        raise CryptoError("Master key not configured and key file does not exist")

    path.parent.mkdir(parents=True, exist_ok=True)
    new_key = os.urandom(_KEY_BYTES)
    encoded = base64.urlsafe_b64encode(new_key).decode("ascii")
    try:
        fd = os.open(
            str(path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        try:
            os.write(fd, encoded.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return new_key
    except FileExistsError:
        return _parse_key_material(path.read_text(encoding="utf-8"), source=str(path))
    except OSError as exc:
        raise CryptoError(f"Failed to persist master key at {path}: {exc}") from exc


def _resolve_kek(kek: bytes | None, *, create: bool) -> bytes:
    if kek is not None:
        if not isinstance(kek, (bytes, bytearray)) or len(kek) != _KEY_BYTES:
            raise CryptoError(f"KEK must be exactly {_KEY_BYTES} bytes")
        return bytes(kek)
    return load_master_key(create=create)


def is_encrypted_secret(value: str) -> bool:
    """Return True if *value* starts with the DP-3 ``enc:v1:`` envelope prefix."""
    return isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX)


def encrypt_secret(plaintext: str, *, kek: bytes | None = None) -> str:
    """Encrypt *plaintext* with AES-256-GCM and return ``enc:v1:<b64>``."""
    if not isinstance(plaintext, str):
        raise CryptoError("Secret plaintext must be a string")
    key = _resolve_kek(kek, create=True)
    nonce = os.urandom(_NONCE_BYTES)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), None)
    blob = base64.b64encode(nonce + ct).decode("ascii")
    return f"{ENCRYPTED_PREFIX}{blob}"


def decrypt_secret(value: str, *, kek: bytes | None = None) -> str:
    """Decrypt a DP-3 ``enc:v1:`` envelope. Fails closed on any error."""
    if not is_encrypted_secret(value):
        raise CryptoError("Value is not an enc:v1: encrypted secret")
    key = _resolve_kek(kek, create=False)
    b64_part = value[len(ENCRYPTED_PREFIX):]
    try:
        raw = base64.b64decode(b64_part.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise CryptoError("Malformed base64 in encrypted secret envelope") from exc
    # 12-byte nonce + at least 16-byte GCM authentication tag
    if len(raw) < _NONCE_BYTES + 16:
        raise CryptoError("Encrypted secret envelope is truncated")
    nonce = raw[:_NONCE_BYTES]
    ct = raw[_NONCE_BYTES:]
    try:
        plaintext_bytes = AESGCM(key).decrypt(nonce, ct, None)
    except InvalidTag as exc:
        raise CryptoError("Failed to authenticate/decrypt secret envelope") from exc
    try:
        return plaintext_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CryptoError("Decrypted secret is not valid UTF-8") from exc


def generate_ed25519_keypair() -> tuple[bytes, bytes]:
    """Generate an Ed25519 keypair and return ``(private_pem, public_pem)``."""
    priv = Ed25519PrivateKey.generate()
    private_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return private_pem, public_pem
