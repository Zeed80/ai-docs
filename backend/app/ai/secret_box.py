"""Symmetric encryption for provider API keys stored in the database.

Keys are encrypted at rest with Fernet (AES-128-CBC + HMAC) using a domain-separated
HKDF-SHA256 key derived from ``settings.app_secret_key``, with transparent decryption
fallback for legacy SHA-256 ciphertexts and retired keys in
``settings.app_previous_secret_keys`` via ``MultiFernet``. Plaintext keys never
leave this module except through :func:`decrypt`; the API surfaces only :func:`mask`.
"""

from __future__ import annotations

import base64
import hashlib

import structlog
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import settings

logger = structlog.get_logger()

_HKDF_SALT = b"aidocs.secret_box.v2"
_HKDF_INFO = b"provider-api-keys"


def _hkdf_fernet(secret: str) -> Fernet:
    """Derive a domain-separated 32-byte Fernet key via HKDF-SHA256."""
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO,
    ).derive(secret.encode("utf-8"))
    return Fernet(base64.urlsafe_b64encode(derived))


def _legacy_sha256_fernet(secret: str) -> Fernet:
    """Legacy SHA-256 key derivation kept for transparent decryption of existing rows."""
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _fernet() -> MultiFernet:
    """Build a MultiFernet prioritizing the current HKDF key, then legacy/previous keys."""
    keys: list[Fernet] = [
        _hkdf_fernet(settings.app_secret_key),
        _legacy_sha256_fernet(settings.app_secret_key),
    ]
    for prev in (k.strip() for k in settings.app_previous_secret_keys.split(",") if k.strip()):
        keys.append(_hkdf_fernet(prev))
        keys.append(_legacy_sha256_fernet(prev))
    return MultiFernet(keys)


def encrypt(plaintext: str) -> str:
    """Encrypt a secret. Empty input returns an empty string (treated as unset)."""
    if not plaintext:
        return ""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(ciphertext: str | None) -> str:
    """Decrypt a secret. Returns "" on empty/invalid input (fail-closed)."""
    if not ciphertext:
        return ""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, Exception) as exc:  # noqa: BLE001
        logger.warning("secret_box_decrypt_failed", error=str(exc))
        return ""


def rotate(ciphertext: str | None) -> str:
    """Re-encrypt a valid ciphertext under the primary HKDF key.

    Empty or invalid inputs return "" (fail-closed).
    """
    if not ciphertext:
        return ""
    try:
        return _fernet().rotate(ciphertext.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, Exception) as exc:  # noqa: BLE001
        logger.warning("secret_box_rotate_failed", error=str(exc))
        return ""


def key_state(ciphertext: str | None) -> str:
    """Различить «ключа нет» и «ключ есть, но не расшифровывается».

    decrypt() возвращает "" в обоих случаях, поэтому испорченная строка — а
    ровно так выглядят все сохранённые ключи после смены app_secret_key —
    показывалась в интерфейсе как «ключ не задан». Человек вводил ключ заново,
    получал тот же результат и не понимал, почему.

    Возвращает "unset" | "set" | "corrupt".
    """
    if not ciphertext:
        return "unset"
    try:
        _fernet().decrypt(ciphertext.encode("ascii"))
    except Exception:  # noqa: BLE001 — любая неудача расшифровки
        return "corrupt"
    return "set"


def mask(plaintext: str | None) -> str:
    """Return a display-safe mask of a secret, e.g. ``sk-…a1b2``.

    Never returns more than the last 4 characters. Empty input → "".
    """
    if not plaintext:
        return ""
    tail = plaintext[-4:]
    prefix = plaintext[:3] if len(plaintext) > 8 else ""
    return f"{prefix}…{tail}" if prefix else f"…{tail}"
