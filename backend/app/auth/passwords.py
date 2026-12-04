"""Password hashing and verification (Argon2id primary, legacy bcrypt verify)."""

from __future__ import annotations

try:
    from pwdlib import PasswordHash
    from pwdlib.exceptions import UnknownHashError
    from pwdlib.hashers.argon2 import Argon2Hasher
    from pwdlib.hashers.bcrypt import BcryptHasher

    _HAS_PWDLIB = True
except ImportError:  # pragma: no cover - host unit-test fallback before rebuild
    _HAS_PWDLIB = False

if _HAS_PWDLIB:
    _password_hash = PasswordHash((Argon2Hasher(), BcryptHasher()))

    def hash_password(password: str) -> str:
        """Hash a password using Argon2id (supports arbitrary UTF-8 byte lengths)."""
        return _password_hash.hash(password)

    def verify_password(password: str, password_hash: str) -> tuple[bool, str | None]:
        """Verify `password` against `password_hash` and return `(valid, updated_hash)`."""
        if not password_hash:
            return False, None
        try:
            return _password_hash.verify_and_update(password, password_hash)
        except (UnknownHashError, ValueError):
            return False, None
else:
    import argon2
    import bcrypt
    from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

    _argon2_hasher = argon2.PasswordHasher()
    _BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")

    def hash_password(password: str) -> str:
        """Hash a password using Argon2id (supports arbitrary UTF-8 byte lengths)."""
        return _argon2_hasher.hash(password)

    def verify_password(password: str, password_hash: str) -> tuple[bool, str | None]:
        """Verify `password` against `password_hash` and return `(valid, updated_hash)`."""
        if not password_hash:
            return False, None
        if password_hash.startswith(_BCRYPT_PREFIXES):
            pw_bytes = password.encode()
            if len(pw_bytes) > 72:
                return False, None
            try:
                valid = bcrypt.checkpw(pw_bytes, password_hash.encode())
            except ValueError:
                return False, None
            if not valid:
                return False, None
            # Upgrade legacy bcrypt hashes to Argon2id on successful verification.
            return True, hash_password(password)
        try:
            valid = _argon2_hasher.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False, None
        if not valid:
            return False, None
        if _argon2_hasher.check_needs_rehash(password_hash):
            return True, hash_password(password)
        return True, None
