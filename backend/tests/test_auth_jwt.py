"""Tests for app/auth/jwt.py and app/auth/passwords.py."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException

from app.auth.jwt import (
    _DEV_USER,
    _assert_user_active,
    _groups_to_roles,
    _verify_token,
    get_current_user,
    require_role,
)
from app.auth.models import ROLE_PERMISSIONS, UserInfo, UserRole
from app.auth.passwords import hash_password, verify_password

# ── _groups_to_roles ──────────────────────────────────────────────────────────


def test_admins_group_maps_to_admin():
    assert UserRole.admin in _groups_to_roles(["admins"])


def test_managers_group_maps_to_manager():
    assert UserRole.manager in _groups_to_roles(["managers"])


def test_accountants_group_maps_to_accountant():
    assert UserRole.accountant in _groups_to_roles(["accountants"])


def test_buyers_group_maps_to_buyer():
    assert UserRole.buyer in _groups_to_roles(["buyers"])


def test_engineers_group_maps_to_engineer():
    assert UserRole.engineer in _groups_to_roles(["engineers"])


def test_technologists_group_maps_to_technologist():
    assert UserRole.technologist in _groups_to_roles(["technologists"])


def test_unknown_group_falls_back_to_viewer():
    roles = _groups_to_roles(["unknown-department"])
    assert roles == [UserRole.viewer]


def test_empty_groups_falls_back_to_viewer():
    assert _groups_to_roles([]) == [UserRole.viewer]


def test_multiple_groups_accumulates_roles():
    roles = _groups_to_roles(["engineers", "technologists"])
    assert UserRole.engineer in roles
    assert UserRole.technologist in roles


def test_group_name_is_case_insensitive():
    assert UserRole.admin in _groups_to_roles(["Admins"])
    assert UserRole.manager in _groups_to_roles(["MANAGERS"])


# ── UserRole enum completeness ─────────────────────────────────────────────────


def test_technologist_in_user_role_enum():
    assert UserRole.technologist.value == "technologist"


def test_all_roles_have_permissions():
    for role in UserRole:
        if role != UserRole.viewer:
            assert role in ROLE_PERMISSIONS, f"Role {role} has no permissions"


def test_admin_has_wildcard():
    assert "*" in ROLE_PERMISSIONS[UserRole.admin]


def test_technologist_has_technology_permissions():
    perms = ROLE_PERMISSIONS[UserRole.technologist]
    assert "technology.read" in perms
    assert "technology.create" in perms
    assert "technology.normcontrol" in perms


# ── Dev mode bypass ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dev_mode_returns_dev_user():
    """When auth_enabled=False, get_current_user returns _DEV_USER."""
    mock_request = MagicMock()
    mock_request.headers.get.return_value = None

    with patch("app.auth.jwt.settings") as mock_settings:
        mock_settings.auth_enabled = False
        user = await get_current_user(mock_request, None)

    assert user is _DEV_USER
    assert UserRole.admin in user.roles


@pytest.mark.asyncio
async def test_auth_enabled_no_token_raises_401():
    """When auth_enabled=True and no token provided, raises 401."""
    mock_request = MagicMock()
    mock_request.headers.get.return_value = None

    with patch("app.auth.jwt.settings") as mock_settings:
        mock_settings.auth_enabled = True
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(mock_request, None)

    assert exc_info.value.status_code == 401


# ── _assert_user_active (token revocation) ─────────────────────────────────────


@pytest.mark.asyncio
async def test_active_cache_hit_allows():
    """Cached '1' (active) returns without touching the DB."""
    redis = MagicMock()
    redis.get = AsyncMock(return_value="1")
    with patch("app.utils.redis_client.get_async_redis", return_value=redis):
        await _assert_user_active("sub-active")  # no exception


@pytest.mark.asyncio
async def test_active_cache_inactive_raises_403():
    """Cached '0' (deactivated) rejects with 403."""
    redis = MagicMock()
    redis.get = AsyncMock(return_value="0")
    with patch("app.utils.redis_client.get_async_redis", return_value=redis):
        with pytest.raises(HTTPException) as exc_info:
            await _assert_user_active("sub-inactive")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_active_check_fails_open_on_infra_error():
    """If Redis and DB both fail, access is allowed (no global lockout)."""
    with (
        patch("app.utils.redis_client.get_async_redis", side_effect=RuntimeError("down")),
        patch("app.db.session._get_session_factory", side_effect=RuntimeError("db down")),
    ):
        await _assert_user_active("sub-any")  # no exception


# ── require_role ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_require_role_passes_for_matching_role():
    user = UserInfo(
        sub="u1",
        email="e@t.com",
        name="T",
        preferred_username="t",
        roles=[UserRole.technologist],
    )
    checker = require_role(UserRole.technologist)
    # Patch get_current_user to return our user
    with patch("app.auth.jwt.get_current_user", return_value=user):
        result = await checker(user)
    assert result is user


@pytest.mark.asyncio
async def test_require_role_passes_for_admin():
    """Admin always passes any role check."""
    admin = UserInfo(
        sub="a1",
        email="a@t.com",
        name="A",
        preferred_username="a",
        roles=[UserRole.admin],
    )
    checker = require_role(UserRole.accountant)
    with patch("app.auth.jwt.get_current_user", return_value=admin):
        result = await checker(admin)
    assert result is admin


@pytest.mark.asyncio
async def test_require_role_raises_403_for_wrong_role():
    viewer = UserInfo(
        sub="v1",
        email="v@t.com",
        name="V",
        preferred_username="v",
        roles=[UserRole.viewer],
    )
    checker = require_role(UserRole.manager)
    with patch("app.auth.jwt.get_current_user", return_value=viewer):
        with pytest.raises(HTTPException) as exc_info:
            await checker(viewer)
    assert exc_info.value.status_code == 403


# ── RS256 JWKS verification (PyJWT) ───────────────────────────────────────────


def _make_rsa_keypair_and_jwks(kid: str = "test-kid-1"):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, {"keys": [jwk_dict]}


@pytest.mark.asyncio
async def test_verify_rs256_token_with_matching_kid():
    private_key, jwks = _make_rsa_keypair_and_jwks(kid="kid-match")
    now = int(time.time())
    token = jwt.encode(
        {
            "sub": "sso-user-1",
            "email": "sso@example.com",
            "name": "SSO User",
            "preferred_username": "sso",
            "groups": ["engineers"],
            "aud": "ai-workspace",
            "iat": now,
            "exp": now + 300,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "kid-match"},
    )

    with (
        patch("app.auth.jwt.settings") as mock_settings,
        patch("app.auth.jwt._get_jwks", new=AsyncMock(return_value=jwks)),
        patch("app.auth.jwt._assert_user_active", new=AsyncMock(return_value=None)),
        patch("app.auth.jwt._db_role_for_sub", new=AsyncMock(return_value=None)),
        patch("app.auth.jwt._db_section_access_for_sub", new=AsyncMock(return_value=None)),
        patch("app.auth.jwt._db_department_id_for_sub", new=AsyncMock(return_value=None)),
        patch("app.auth.jwt._db_timezone_for_sub", new=AsyncMock(return_value=None)),
    ):
        mock_settings.oauth_client_id = "ai-workspace"
        user = await _verify_token(token)

    assert user.sub == "sso-user-1"
    assert user.email == "sso@example.com"
    assert UserRole.engineer in user.roles


@pytest.mark.asyncio
async def test_verify_rs256_token_rejects_invalid_signature():
    signing_key, _ = _make_rsa_keypair_and_jwks(kid="kid-1")
    _, other_jwks = _make_rsa_keypair_and_jwks(kid="kid-1")
    now = int(time.time())
    token = jwt.encode(
        {"sub": "sso-user-2", "aud": "ai-workspace", "iat": now, "exp": now + 300},
        signing_key,
        algorithm="RS256",
        headers={"kid": "kid-1"},
    )

    with (
        patch("app.auth.jwt.settings") as mock_settings,
        patch("app.auth.jwt._get_jwks", new=AsyncMock(return_value=other_jwks)),
    ):
        mock_settings.oauth_client_id = "ai-workspace"
        with pytest.raises(HTTPException) as exc_info:
            await _verify_token(token)

    assert exc_info.value.status_code == 401


@pytest.mark.asyncio
async def test_verify_rs256_token_rejects_expired_token():
    private_key, jwks = _make_rsa_keypair_and_jwks(kid="kid-exp")
    now = int(time.time())
    token = jwt.encode(
        {"sub": "sso-user-3", "aud": "ai-workspace", "iat": now - 600, "exp": now - 60},
        private_key,
        algorithm="RS256",
        headers={"kid": "kid-exp"},
    )

    with (
        patch("app.auth.jwt.settings") as mock_settings,
        patch("app.auth.jwt._get_jwks", new=AsyncMock(return_value=jwks)),
    ):
        mock_settings.oauth_client_id = "ai-workspace"
        with pytest.raises(HTTPException) as exc_info:
            await _verify_token(token)

    assert exc_info.value.status_code == 401


# ── Password hashing (SEC-02: Argon2id >72 bytes & legacy bcrypt) ─────────────


def test_hash_and_verify_password_standard():
    hashed = hash_password("correct-horse-battery-staple")
    assert hashed.startswith("$argon2")
    ok, updated = verify_password("correct-horse-battery-staple", hashed)
    assert ok is True
    assert updated is None

    bad_ok, bad_updated = verify_password("wrong-password", hashed)
    assert bad_ok is False
    assert bad_updated is None


def test_hash_and_verify_password_over_100_bytes():
    long_password = "ДлинныйПарольСКириллицей-и-спецсимволами!" * 4
    assert len(long_password.encode()) > 100

    hashed = hash_password(long_password)
    ok, updated = verify_password(long_password, hashed)
    assert ok is True
    assert updated is None

    wrong_ok, _ = verify_password(long_password + "x", hashed)
    assert wrong_ok is False


def test_verify_legacy_bcrypt_upgrades_to_argon2():
    import bcrypt

    legacy_pw = "legacy-short-password"
    legacy_hash = bcrypt.hashpw(legacy_pw.encode(), bcrypt.gensalt()).decode()
    ok, updated = verify_password(legacy_pw, legacy_hash)
    assert ok is True
    assert updated is not None
    assert updated.startswith("$argon2")

    # >72-byte input against legacy bcrypt must fail cleanly without ValueError
    long_ok, long_updated = verify_password("a" * 120, legacy_hash)
    assert long_ok is False
    assert long_updated is None
