"""Auth API — OIDC login/logout, /me, /users endpoints."""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import get_current_user
from app.auth.models import UserInfo
from app.config import settings
from app.db.session import get_db

router = APIRouter()
logger = structlog.get_logger()


# ── OAuth state helpers (Redis-backed, TTL 600s) ──────────────────────────────


async def _store_state(state: str, redirect_uri: str) -> None:
    from app.utils.redis_client import get_async_redis

    r = get_async_redis()
    await r.setex(f"oauth_state:{state}", 600, redirect_uri)


async def _pop_state(state: str) -> str | None:
    from app.utils.redis_client import get_async_redis

    r = get_async_redis()
    key = f"oauth_state:{state}"
    pipe = r.pipeline()
    pipe.get(key)
    pipe.delete(key)
    result = await pipe.execute()
    return result[0]  # None if state not found or expired


# ── Auth endpoints ────────────────────────────────────────────────────────────


@router.get("/me", response_model=UserInfo)
async def me(user: UserInfo = Depends(get_current_user)) -> UserInfo:
    """Return current user info."""
    return user


class ProfileUpdate(BaseModel):
    """То, что человек меняет себе сам. Пока — часовой пояс.

    Роль, доступы и подразделение сюда не входят: их назначает администратор,
    и смешивать «мои настройки» с «моими правами» в одном endpoint нельзя.
    """

    timezone: str | None = Field(None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str | None) -> str | None:
        if not value:
            return None
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
            raise ValueError(f"Неизвестный часовой пояс: {value}") from exc
        return value


@router.patch("/me", response_model=UserInfo)
async def update_me(
    payload: ProfileUpdate,
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> UserInfo:
    """Изменить собственный профиль.

    Часовой пояс — свойство человека: по нему считаются тихие часы и час
    сводки и по нему же интерфейс показывает даты. Раньше он жил в настройках
    уведомлений, и любому другому потребителю пришлось бы читать чужую
    таблицу.
    """
    from sqlalchemy import select

    from app.auth.jwt import invalidate_active_cache
    from app.db.models import User

    row = (await db.execute(select(User).where(User.sub == user.sub))).scalar_one_or_none()
    if row is None:
        # Аутентифицированный человек без строки в users — обычное дело до
        # первого upsert'а на логине. Отказ здесь означал бы «настройте
        # профиль позже», хотя настраивать нечего: личность уже известна.
        row = User(
            sub=user.sub,
            email=user.email,
            name=user.name or user.preferred_username or user.sub,
            preferred_username=user.preferred_username or "",
            role=(user.roles[0].value if user.roles else "viewer"),
        )
        db.add(row)
    row.timezone = payload.timezone
    await db.commit()
    # Зона читается через кэш при каждой проверке токена — сбрасываем, иначе
    # смена вступит в силу только через несколько минут.
    await invalidate_active_cache(user.sub)
    return user.model_copy(update={"timezone": payload.timezone})


def _frontend_base_from_uri(redirect_uri: str) -> str:
    """Extract frontend origin from redirect_uri (e.g. http://192.168.1.246:3000)."""
    from urllib.parse import urlparse

    parsed = urlparse(redirect_uri)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return settings.frontend_url


@router.get("/login")
async def login(
    redirect_uri: str = Query(default="http://localhost/auth/callback"),
    next: str = Query(default="/inbox"),
) -> RedirectResponse:
    """Redirect to Authentik OIDC authorization endpoint."""
    # Validate redirect_uri origin against allowed frontends to prevent open-redirect
    # token theft (especially in dev mode where a dev-token cookie is issued directly).
    if settings.auth_enabled:
        from urllib.parse import urlparse as _up

        _req_netloc = _up(redirect_uri).netloc
        _allowed = {_up(settings.frontend_url).netloc}
        if _req_netloc and _req_netloc not in _allowed:
            raise HTTPException(status_code=400, detail="redirect_uri origin is not allowed")

    if not settings.auth_enabled:
        # Dev mode: set cookie and redirect back to caller's origin + next path
        base = _frontend_base_from_uri(redirect_uri)
        # Sanitize next to prevent open redirect
        if not next.startswith("/"):
            next = "/inbox"
        resp = RedirectResponse(url=f"{base}{next}", status_code=302)
        resp.set_cookie(
            key="access_token",
            value="dev-token",
            httponly=True,
            secure=False,
            samesite="lax",
            max_age=86400,
            path="/",
        )
        return resp

    from urllib.parse import urlencode

    # Encode `next` into state so it survives the OAuth round-trip
    state = secrets.token_urlsafe(32)
    await _store_state(state, redirect_uri)
    # Also store next under a derived key
    try:
        from app.utils.redis_client import get_async_redis

        await get_async_redis().setex(
            f"oauth_next:{state}", 600, next if next.startswith("/") else "/inbox"
        )
    except Exception:
        pass

    params = {
        "response_type": "code",
        "client_id": settings.oauth_client_id,
        "redirect_uri": redirect_uri,
        # offline_access: Authentik issues a refresh token only for it, and the
        # access token lives an hour — without it every session ended hourly.
        "scope": "openid profile email groups offline_access",
        "state": state,
    }
    # Derive the Authentik authorize base URL from redirect_uri (built by the browser
    # from window.location.origin). This makes the flow work regardless of how the user
    # reaches the server: direct, SSH tunnel, LAN IP, or custom domain — Authentik OAuth
    # paths are all proxied through Traefik on the same host:port as the frontend.
    # Authentik 2024.12+: authorize endpoint is /application/o/authorize/ (no app slug).
    _ext = _frontend_base_from_uri(redirect_uri)
    auth_url = f"{_ext}/application/o/authorize/?{urlencode(params)}"
    return RedirectResponse(url=auth_url)


@router.get("/callback")
async def callback(
    code: str = Query(...),
    state: str = Query(...),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Exchange OIDC code for token, set httpOnly cookie, redirect to frontend."""
    redirect_uri = await _pop_state(state)
    if redirect_uri is None:
        raise HTTPException(status_code=400, detail="Invalid or expired state")

    import httpx

    token_url = f"{settings.authentik_url}/application/o/token/"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            token_url,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": settings.oauth_client_id,
                "client_secret": settings.oauth_client_secret,
                "redirect_uri": redirect_uri,
            },
        )
        resp.raise_for_status()
        tokens = resp.json()

    access_token = tokens["access_token"]

    # Verify token and upsert user into DB
    from app.auth.jwt import _verify_token
    from app.auth.user_service import upsert_user

    try:
        user_info = await _verify_token(access_token)
    except HTTPException as exc:
        # A deliberate rejection (deactivated account, bad signature, …) must
        # NOT fall through to setting a cookie below — Authentik's own SSO
        # session is still live at this point, so a swallowed rejection here
        # sends the browser straight back through /auth/login → Authentik →
        # this same callback in a tight loop, until the login rate limiter
        # stops it with an opaque "Too many requests" (see incident 2026-08-20:
        # a deactivated duplicate account produced exactly this loop). Land on
        # a plain error page instead so the loop can't start.
        logger.warning("oidc_callback_rejected", status=exc.status_code, detail=exc.detail)
        frontend_base = _frontend_base_from_uri(redirect_uri)
        reason = "deactivated" if exc.status_code == 403 else "verification_failed"
        return RedirectResponse(url=f"{frontend_base}/auth/login?error={reason}", status_code=302)

    try:
        await upsert_user(db, user_info)
        await db.commit()
    except Exception as exc:
        # The token itself is already verified-good — a DB hiccup on the
        # denormalized sync shouldn't block login, just log it.
        logger.warning("user_upsert_failed", error=str(exc))
        await db.rollback()

    # Retrieve next-path stored during login (default to /inbox)
    try:
        from app.utils.redis_client import get_async_redis

        _r = get_async_redis()
        _nkey = f"oauth_next:{state}"
        _pipe = _r.pipeline()
        _pipe.get(_nkey)
        _pipe.delete(_nkey)
        _next_path = (await _pipe.execute())[0] or "/inbox"
    except Exception:
        _next_path = "/inbox"
    if not _next_path.startswith("/"):
        _next_path = "/inbox"

    logger.info("oidc_callback_success")

    # Determine cookie lifetime from token's 'expires_in' claim (or exp - iat),
    # falling back to a generous 8 hours for development.
    _token_ttl = int(tokens.get("expires_in", 0))
    if not _token_ttl:
        # Parse exp from JWT directly (no signature check needed here — already verified above)
        try:
            import base64 as _b64
            import json as _json

            _payload_b64 = access_token.split(".")[1]
            _payload_b64 += "=" * (-len(_payload_b64) % 4)
            _claims = _json.loads(_b64.urlsafe_b64decode(_payload_b64))
            import time as _time

            _token_ttl = max(0, int(_claims.get("exp", 0)) - int(_time.time()))
        except Exception:
            pass
    # Default to 8 hours if we couldn't determine expiry from the token
    _cookie_max_age = _token_ttl if _token_ttl > 60 else 28800

    is_production = settings.app_env == "production"
    cookie_opts = dict(
        httponly=True,
        secure=is_production,
        samesite="lax",
        max_age=_cookie_max_age,
    )

    frontend_base = _frontend_base_from_uri(redirect_uri)
    resp = RedirectResponse(url=f"{frontend_base}{_next_path}", status_code=302)
    resp.set_cookie(key="access_token", value=access_token, path="/", **cookie_opts)
    if tokens.get("refresh_token"):
        _set_refresh_cookie(resp, tokens["refresh_token"])
    return resp


# ── Session refresh ───────────────────────────────────────────────────────────
# Authentik's access token lives an hour and nothing renewed it, so every
# session ended hourly — and a screen that did not redirect on 401 showed it as
# "could not save settings" (live, 2026-10-06). The refresh token sits in its
# own httpOnly cookie, scoped to /api/auth and SameSite=Strict, so it only
# ever reaches these endpoints from this site.

REFRESH_COOKIE = "refresh_token"
_REFRESH_COOKIE_PATH = "/api/auth"
# Two tabs refreshing at once must not both spend the same refresh token: the
# first exchange's result is shared with the others for a short while.
_REFRESH_RESULT_TTL_S = 60


def _set_refresh_cookie(resp: Response, refresh_token: str) -> None:
    resp.set_cookie(
        key=REFRESH_COOKIE,
        value=refresh_token,
        path=_REFRESH_COOKIE_PATH,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="strict",
        max_age=settings.oauth_refresh_cookie_days * 86400,
    )


def _clear_session_cookies(resp: Response) -> None:
    resp.delete_cookie("access_token", path="/")
    resp.delete_cookie(REFRESH_COOKIE, path=_REFRESH_COOKIE_PATH)


def _seconds_left(access_token: str | None) -> int | None:
    if not access_token:
        return None
    try:
        import base64 as _b64
        import json as _json
        import time as _time

        payload = access_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = int(_json.loads(_b64.urlsafe_b64decode(payload)).get("exp", 0))
        return exp - int(_time.time())
    except Exception:
        return None


async def _exchange_refresh_token(refresh_token: str) -> dict:
    """Authentik refresh grant, single-flight per refresh token via Redis."""
    import json as _json

    import httpx

    from app.utils.redis_client import get_async_redis

    redis = get_async_redis()
    key = f"auth_refresh:{_token_hash(refresh_token)}"
    lock_key = f"{key}:lock"
    for _ in range(50):  # up to ~5 s waiting for a concurrent exchange
        cached = await redis.get(key)
        if cached:
            return _json.loads(cached)
        if await redis.set(lock_key, "1", nx=True, ex=15):
            break
        import asyncio

        await asyncio.sleep(0.1)
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{settings.authentik_url}/application/o/token/",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": settings.oauth_client_id,
                    "client_secret": settings.oauth_client_secret,
                },
            )
        if resp.status_code >= 400:
            raise HTTPException(status_code=401, detail="refresh_rejected")
        tokens = resp.json()
        await redis.set(key, _json.dumps(tokens), ex=_REFRESH_RESULT_TTL_S)
        return tokens
    finally:
        await redis.delete(lock_key)


@router.post("/refresh")
async def refresh_session(
    request: Request,
    if_expiring_within: int = Query(default=0, ge=0, le=86400),
) -> Response:
    """Renew the access-token cookie from the refresh-token cookie.

    ``if_expiring_within`` lets the page's keep-alive ask "only if the current
    token ends within N seconds", so a timer can call this freely. 401 means
    there is nothing to renew from (no or rejected refresh token): the page
    then sends the user to log in.
    """
    if not settings.auth_enabled:
        return JSONResponse({"ok": True, "refreshed": False})
    current = request.cookies.get("access_token")
    left = _seconds_left(current)
    if if_expiring_within and left is not None and left > if_expiring_within:
        return JSONResponse({"ok": True, "refreshed": False, "expires_in": left})
    refresh_token = request.cookies.get(REFRESH_COOKIE)
    if not refresh_token:
        return JSONResponse({"detail": "no_refresh_token"}, status_code=401)
    try:
        tokens = await _exchange_refresh_token(refresh_token)
    except HTTPException as exc:
        resp = JSONResponse({"detail": exc.detail}, status_code=401)
        resp.delete_cookie(REFRESH_COOKIE, path=_REFRESH_COOKIE_PATH)
        return resp

    access_token = tokens.get("access_token")
    if not access_token:
        return JSONResponse({"detail": "refresh_rejected"}, status_code=401)
    from app.auth.jwt import _verify_token

    try:
        await _verify_token(access_token)
    except HTTPException as exc:
        # Deactivated account or a bad token: no renewal, and no session left.
        resp = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        _clear_session_cookies(resp)
        return resp

    ttl = _seconds_left(access_token) or int(tokens.get("expires_in") or 0) or 3600
    resp = JSONResponse({"ok": True, "refreshed": True, "expires_in": ttl})
    resp.set_cookie(
        key="access_token",
        value=access_token,
        path="/",
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        max_age=ttl,
    )
    _set_refresh_cookie(resp, tokens.get("refresh_token") or refresh_token)
    logger.info("session_refreshed", expires_in=ttl)
    return resp


# ── QR login (authenticated desktop → mobile, passwordless) ───────────────────
# Flow: an authenticated desktop calls /qr-login/create → mints a DURABLE session
# token for the caller and stores it under a short-lived, single-use QR token. The
# mobile app scans it and calls /qr-login/redeem → backend sets that session as the
# device's httpOnly cookie (long-lived, so the phone stays logged in). The session
# JWT lives only server-side (Redis) until redeemed — it never appears in the QR.
# Revoke all of a user's QR sessions via /api/admin/users/{sub}/revoke-sessions.

_QR_TTL_SECONDS = 120  # time to scan the QR; NOT the session lifetime


def _request_ip(request: Request) -> str:
    xff = request.headers.get("X-Forwarded-For", "")
    if xff and settings.trusted_proxy:
        return xff.split(",")[0].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _token_max_age(access_token: str) -> int:
    """Cookie lifetime from the JWT's exp claim (fallback 8h)."""
    try:
        import base64 as _b64
        import json as _json
        import time as _time

        p = access_token.split(".")[1]
        p += "=" * (-len(p) % 4)
        claims = _json.loads(_b64.urlsafe_b64decode(p))
        ttl = int(claims.get("exp", 0)) - int(_time.time())
        return ttl if ttl > 60 else 28800
    except Exception:
        return 28800


class QrRedeemRequest(BaseModel):
    token: str


async def _audit_mobile_event(
    db: AsyncSession,
    *,
    user_id: str | None,
    action: str,
    ip: str | None,
    details: dict | None = None,
) -> None:
    """Best-effort audit record for mobile auth / session lifecycle events."""
    from app.db.models import AuditLog

    try:
        db.add(
            AuditLog(
                user_id=user_id,
                action=action,
                entity_type="mobile_auth",
                entity_id=None,
                details=details or {},
                ip_address=ip,
            )
        )
        await db.commit()
    except Exception as exc:
        logger.warning("mobile_audit_write_failed", action=action, error=str(exc))
        try:
            await db.rollback()
        except Exception:
            pass


@router.post("/qr-login/create")
async def qr_login_create(
    request: Request,
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Mint a durable session for the caller and stash it under a single-use QR token.

    The scanning phone gets a long-lived session (see qr_login_session_ttl_minutes),
    so it stays logged in. Role/active status are still re-checked from the DB on
    every request, and the session can be revoked via the admin or self-service endpoint.
    """
    from app.auth.jwt import current_session_epoch, mint_local_session
    from app.utils.redis_client import get_async_redis

    ttl_seconds = max(3600, settings.qr_login_session_ttl_minutes * 60)
    epoch = await current_session_epoch(user.sub)
    session_jwt = mint_local_session(
        sub=user.sub,
        email=user.email,
        name=user.name,
        preferred_username=user.preferred_username,
        groups=[],  # role resolved from DB at verify time
        ttl_seconds=ttl_seconds,
        session_epoch=epoch,
    )
    r = get_async_redis()
    token = secrets.token_urlsafe(32)
    token_hash = _token_hash(token)
    await r.setex(f"qrlogin:{token}", _QR_TTL_SECONDS, session_jwt)
    await r.setex(f"qrlogin_status:{token_hash}", _QR_TTL_SECONDS, f"pending:{user.sub}")
    ip = _request_ip(request)
    logger.info(
        "qr_login_created",
        user=user.sub,
        ip=ip,
        token_hash=token_hash,
    )
    await _audit_mobile_event(
        db,
        user_id=user.sub,
        action="mobile.qr_login_created",
        ip=ip,
        details={"token_hash": token_hash, "ttl_seconds": _QR_TTL_SECONDS},
    )
    return {"token": token, "token_hash": token_hash, "expires_in": _QR_TTL_SECONDS}


@router.get("/qr-login/status")
async def qr_login_status(
    token_hash: str = Query(..., min_length=6, max_length=64),
    user: UserInfo = Depends(get_current_user),
) -> dict:
    """Poll whether a QR-login code issued by the caller has been redeemed."""
    from app.utils.redis_client import get_async_redis

    r = get_async_redis()
    val = await r.get(f"qrlogin_status:{token_hash}")
    if not val:
        return {"status": "expired"}
    if val == f"redeemed:{user.sub}":
        return {"status": "redeemed"}
    if val == f"pending:{user.sub}":
        return {"status": "pending"}
    return {"status": "expired"}


@router.post("/qr-login/redeem")
async def qr_login_redeem(
    payload: QrRedeemRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Redeem a QR-login token: set the mobile device's session cookie. Public."""
    from app.utils.redis_client import get_async_redis

    r = get_async_redis()
    key = f"qrlogin:{payload.token}"
    token_hash = _token_hash(payload.token)
    ip = _request_ip(request)
    pipe = r.pipeline()
    pipe.get(key)
    pipe.delete(key)  # single-use
    session_jwt = (await pipe.execute())[0]
    if not session_jwt:
        logger.warning(
            "qr_login_redeem_rejected",
            ip=ip,
            token_hash=token_hash,
            reason="missing_or_expired",
        )
        await _audit_mobile_event(
            db,
            user_id=None,
            action="mobile.qr_login_rejected",
            ip=ip,
            details={"token_hash": token_hash, "reason": "missing_or_expired"},
        )
        raise HTTPException(status_code=400, detail="QR-код недействителен или истёк")

    # Make sure the relayed session is still valid (not expired/revoked).
    from app.auth.jwt import _verify_token

    try:
        redeemed_user = await _verify_token(session_jwt)
    except Exception:
        logger.warning(
            "qr_login_redeem_rejected",
            ip=ip,
            token_hash=token_hash,
            reason="invalid_session",
        )
        await _audit_mobile_event(
            db,
            user_id=None,
            action="mobile.qr_login_rejected",
            ip=ip,
            details={"token_hash": token_hash, "reason": "invalid_session"},
        )
        raise HTTPException(status_code=400, detail="Сессия истекла — обновите QR-код")

    is_production = settings.app_env == "production"
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key="access_token",
        value=session_jwt,
        path="/",
        httponly=True,
        secure=is_production,
        samesite="lax",
        max_age=_token_max_age(session_jwt),
    )
    await r.setex(f"qrlogin_status:{token_hash}", 120, f"redeemed:{redeemed_user.sub}")
    user_agent = (request.headers.get("user-agent") or "")[:160]
    logger.info(
        "qr_login_redeemed",
        user=redeemed_user.sub,
        ip=ip,
        token_hash=token_hash,
    )
    await _audit_mobile_event(
        db,
        user_id=redeemed_user.sub,
        action="mobile.qr_login_redeemed",
        ip=ip,
        details={"token_hash": token_hash, "user_agent": user_agent},
    )
    try:
        from app.db.models import NotificationType
        from app.services.notifications import create_notification

        await create_notification(
            db,
            user_sub=redeemed_user.sub,
            type=NotificationType.system,
            title="Новый вход в мобильное приложение",
            body=(
                f"Выполнен вход по QR-коду (IP: {ip or 'неизвестен'}). "
                "Если это были не вы, отзовите мобильные сессии в настройках."
            ),
            action_url="/settings/interface",
            source_task="mobile.qr_login_redeemed",
        )
        await db.commit()
    except Exception as exc:
        logger.warning("qr_login_notification_failed", user=redeemed_user.sub, error=str(exc))
        try:
            await db.rollback()
        except Exception:
            pass
    return resp


# ── Device quick-login (biometric / PIN) ─────────────────────────────────────
#
# The device stores an opaque random secret behind the OS biometric keystore, or
# PIN-encrypted in app storage, and presents it on launch to re-mint a session
# without the password. Only the secret's hash is stored server-side; deleting or
# revoking the row instantly kills that device's quick-login. Enrolling requires
# an authenticated session (proves the password was entered at least once);
# redeeming is public (the secret is the proof) and — like the rest of /api/auth
# — CSRF-exempt.


class DeviceUnlockEnrollRequest(BaseModel):
    method: str = "biometric"  # "biometric" | "pin" (how the device guards it)
    label: str | None = None
    platform: str = "android"
    app_version: str | None = None


class DeviceUnlockRedeemRequest(BaseModel):
    handle: str
    secret: str


class DeviceUnlockRevokeRequest(BaseModel):
    handle: str | None = None  # None → revoke all of the caller's credentials


def _hash_unlock_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@router.post("/device-unlock/enroll")
async def device_unlock_enroll(
    payload: DeviceUnlockEnrollRequest,
    request: Request,
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Register a quick-login credential for the caller's device. Returns the
    one-time `secret` (shown only here) which the device must store securely."""
    from app.db.models import DeviceUnlockCredential

    method = payload.method if payload.method in ("biometric", "pin") else "biometric"
    handle = secrets.token_urlsafe(24)
    secret = secrets.token_urlsafe(32)
    cred = DeviceUnlockCredential(
        handle=handle,
        user_sub=user.sub,
        secret_hash=_hash_unlock_secret(secret),
        method=method,
        label=payload.label,
        platform=payload.platform,
        app_version=payload.app_version,
    )
    db.add(cred)
    await db.commit()
    logger.info("device_unlock_enrolled", user=user.sub, method=method)
    await _audit_mobile_event(
        db,
        user_id=user.sub,
        action="mobile.device_unlock_enrolled",
        ip=_request_ip(request),
        details={
            "method": method,
            "platform": payload.platform,
            "app_version": payload.app_version,
        },
    )
    return {"handle": handle, "secret": secret}


@router.post("/device-unlock/redeem")
async def device_unlock_redeem(
    payload: DeviceUnlockRedeemRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Redeem a device secret: set a fresh session cookie without the password."""
    from app.auth.jwt import current_session_epoch, mint_local_session
    from app.db.models import DeviceUnlockCredential, User

    res = await db.execute(
        select(DeviceUnlockCredential).where(DeviceUnlockCredential.handle == payload.handle)
    )
    cred = res.scalar_one_or_none()
    ok = (
        cred is not None
        and not cred.revoked
        and secrets.compare_digest(cred.secret_hash, _hash_unlock_secret(payload.secret))
    )
    if not ok:
        logger.warning(
            "device_unlock_rejected",
            ip=_request_ip(request),
            handle_hash=_token_hash(payload.handle),
            reason="invalid_or_revoked",
        )
        raise HTTPException(status_code=401, detail="Быстрый вход недоступен — войдите паролем")

    ures = await db.execute(select(User).where(User.sub == cred.user_sub))
    u = ures.scalar_one_or_none()
    if u is None or not u.is_active:
        logger.warning("device_unlock_rejected", user=cred.user_sub, reason="user_inactive")
        raise HTTPException(status_code=401, detail="Учётная запись недоступна — войдите паролем")

    epoch = await current_session_epoch(cred.user_sub)
    ttl_seconds = max(3600, settings.qr_login_session_ttl_minutes * 60)
    session_jwt = mint_local_session(
        sub=cred.user_sub,
        email=u.email,
        name=u.name,
        preferred_username=u.preferred_username,
        groups=[],  # role resolved from DB at verify time
        ttl_seconds=ttl_seconds,
        session_epoch=epoch,
    )

    from datetime import datetime

    cred.last_used_at = datetime.now(UTC)
    await db.commit()

    is_production = settings.app_env == "production"
    resp = JSONResponse({"ok": True})
    resp.set_cookie(
        key="access_token",
        value=session_jwt,
        path="/",
        httponly=True,
        secure=is_production,
        samesite="lax",
        max_age=_token_max_age(session_jwt),
    )
    logger.info("device_unlock_redeemed", user=cred.user_sub, ip=_request_ip(request))
    return resp


@router.get("/device-unlock/status")
async def device_unlock_status(
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """List active quick-login credentials for the caller (for settings UI)."""
    from app.db.models import DeviceUnlockCredential

    res = await db.execute(
        select(DeviceUnlockCredential)
        .where(
            DeviceUnlockCredential.user_sub == user.sub,
            DeviceUnlockCredential.revoked == False,  # noqa: E712
        )
        .order_by(DeviceUnlockCredential.created_at.desc())
    )
    creds = res.scalars().all()
    items = [
        {
            "id": str(c.id),
            "handle": c.handle,
            "method": c.method,
            "label": c.label,
            "platform": c.platform,
            "app_version": c.app_version,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "last_used_at": c.last_used_at.isoformat() if c.last_used_at else None,
        }
        for c in creds
    ]
    return {"count": len(items), "items": items}


@router.post("/device-unlock/revoke")
async def device_unlock_revoke(
    payload: DeviceUnlockRevokeRequest,
    request: Request,
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Revoke one (by handle) or all of the caller's quick-login credentials."""
    from app.db.models import DeviceUnlockCredential

    stmt = select(DeviceUnlockCredential).where(
        DeviceUnlockCredential.user_sub == user.sub,
        DeviceUnlockCredential.revoked == False,  # noqa: E712
    )
    if payload.handle:
        stmt = stmt.where(DeviceUnlockCredential.handle == payload.handle)
    res = await db.execute(stmt)
    n = 0
    for cred in res.scalars().all():
        cred.revoked = True
        n += 1
    await db.commit()
    logger.info("device_unlock_revoked", user=user.sub, count=n)
    await _audit_mobile_event(
        db,
        user_id=user.sub,
        action="mobile.device_unlock_revoked",
        ip=_request_ip(request),
        details={"count": n, "single_handle": bool(payload.handle)},
    )
    return {"revoked": n}


@router.post("/revoke-my-sessions")
async def revoke_my_sessions(
    request: Request,
    user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Self-service revocation of all caller's mobile QR sessions and quick-login keys."""
    from app.auth.jwt import revoke_user_sessions
    from app.db.models import DeviceUnlockCredential

    await revoke_user_sessions(user.sub)
    res = await db.execute(
        select(DeviceUnlockCredential).where(
            DeviceUnlockCredential.user_sub == user.sub,
            DeviceUnlockCredential.revoked == False,  # noqa: E712
        )
    )
    creds_revoked = 0
    for cred in res.scalars().all():
        cred.revoked = True
        creds_revoked += 1
    await db.commit()
    ip = _request_ip(request)
    logger.info("mobile_sessions_revoked_self", user=user.sub, credentials_revoked=creds_revoked)
    await _audit_mobile_event(
        db,
        user_id=user.sub,
        action="mobile.sessions_revoked_self",
        ip=ip,
        details={"credentials_revoked": creds_revoked},
    )
    return {"revoked": True, "credentials_revoked": creds_revoked}


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    origin: str = Query(default=""),
) -> dict:
    """Clear auth cookie and return Authentik end-session URL for RP-initiated logout.

    `origin` should be window.location.origin from the browser — this ensures the
    returned URL works regardless of port (direct, SSH tunnel, LAN IP, etc.).
    Falls back to the Referer header, then to authentik_external_url.
    """
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("csrf_token", path="/")
    response.delete_cookie(REFRESH_COOKIE, path=_REFRESH_COOKIE_PATH)

    if settings.auth_enabled:
        from urllib.parse import urlencode

        # Derive base from: explicit origin param → Referer header → configured external URL
        base = (
            origin.rstrip("/")
            or _frontend_base_from_uri(request.headers.get("referer", ""))
            or settings.authentik_external_url.rstrip("/")
            or "http://localhost"
        )
        post_logout = f"{base}/auth/login"
        params = urlencode({"post_logout_redirect_uri": post_logout})
        logout_url = f"{base}/application/o/{settings.authentik_slug}/end-session/?{params}"
    else:
        logout_url = "/auth/login"

    return {"status": "logged_out", "logout_url": logout_url}


# ── User directory (for approval assignment) ──────────────────────────────────


@router.get("/users")
async def user_directory(
    role: str | None = Query(default=None),
    _user: UserInfo = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List active users — used for approval assignment dropdowns."""
    from app.db.models import User

    stmt = select(User).where(User.is_active == True)  # noqa: E712
    if role:
        stmt = stmt.where(User.role == role)
    stmt = stmt.order_by(User.name)

    result = await db.execute(stmt)
    users = result.scalars().all()

    return [
        {
            "sub": u.sub,
            "name": u.name,
            "email": u.email,
            "role": u.role,
            "last_seen_at": u.last_seen_at.isoformat() if u.last_seen_at else None,
        }
        for u in users
    ]
