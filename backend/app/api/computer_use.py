"""Least-privilege broker for browser, filesystem, shell, and desktop evidence."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AliasChoices, BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent_config import get_builtin_agent_config
from app.ai.degradation import log_degraded
from app.ai.policy_engine import is_full_access_mode
from app.auth.acting import get_effective_user
from app.auth.models import UserInfo
from app.db.models import BrowserSecret, ComputerUseAction, ComputerUseGrant, WorkOrder
from app.db.session import get_db

logger = structlog.get_logger(__name__)
router = APIRouter()


class ComputerActionIn(BaseModel):
    action: str = Field(
        pattern="^(browser_fetch|desktop_snapshot|desktop_start|desktop_observe|desktop_prepare_submit|desktop_click|desktop_type|desktop_read|desktop_navigate|desktop_tabs|desktop_fill_secret|desktop_upload|desktop_downloads|desktop_save_download|desktop_close|desktop_handoff|desktop_open|desktop_search|desktop_scroll|desktop_press|desktop_hover|desktop_select|desktop_wait|desktop_back|desktop_forward|file_read|file_write|shell)$"
    )
    work_order_id: uuid.UUID
    step_id: uuid.UUID | None = None
    target: str = Field(min_length=1, max_length=4096)
    body: dict[str, Any] = Field(
        default_factory=dict, validation_alias=AliasChoices("body", "arguments")
    )


def _safe_path(target: str, roots: list[str]) -> Path:
    candidate = Path(target).resolve()
    allowed = [Path(root).resolve() for root in roots]
    if not any(candidate == root or root in candidate.parents for root in allowed):
        raise HTTPException(status_code=403, detail="Target is outside granted roots")
    return candidate


# W3: reading the web needs no manager. The first browser action of a work
# that has no grant for it gets this one — any public site, actions that read
# (links, tabs, search and filter fields, downloads, handoff), journaled like
# any grant. Sending a form, signing in, paying stay behind desktop_click /
# desktop_type with an approval card, and the browser refuses the free
# actions on anything that is not reading (needs_approval).
READ_GRANT_ACTIONS = frozenset(
    {
        "browser_fetch",
        "desktop_snapshot",
        "desktop_start",
        "desktop_observe",
        "desktop_prepare_submit",
        "desktop_read",
        "desktop_navigate",
        "desktop_tabs",
        "desktop_downloads",
        "desktop_save_download",
        "desktop_close",
        "desktop_handoff",
        "desktop_open",
        "desktop_search",
        "desktop_scroll",
        "desktop_press",
        "desktop_hover",
        "desktop_select",
        "desktop_wait",
        "desktop_back",
        "desktop_forward",
    }
)
READ_GRANT_MAX_ACTIONS = 500
READ_GRANT_TTL = timedelta(hours=4)
AUTO_READ_GRANTOR = "auto:read"
FULL_BROWSER_GRANT_ACTIONS = READ_GRANT_ACTIONS | frozenset(
    {"desktop_click", "desktop_type", "desktop_upload", "desktop_fill_secret"}
)
# Looking costs nothing: only actions that move or fetch spend the budget.
FREE_ACTIONS = frozenset(
    {
        "desktop_observe",
        "desktop_read",
        "desktop_tabs",
        "desktop_downloads",
        "desktop_prepare_submit",
        "desktop_scroll",
        "desktop_hover",
        "desktop_wait",
    }
)


def _target_url(action: str, target: str, body: dict) -> str | None:
    if action in {"browser_fetch", "desktop_snapshot", "desktop_start"}:
        return target or None  # web_discover checks each found URL itself
    if action == "desktop_navigate":
        return str(body.get("url") or "")
    return None


def _grant_allows(grant: ComputerUseGrant, action: str) -> bool:
    allowed = set(grant.actions or [])
    if "desktop_start" in allowed:
        # T3: a session the agent may start, it may hand to its owner.
        allowed.add("desktop_handoff")
    return action in allowed


async def acquire_grant(
    db: AsyncSession,
    order: WorkOrder,
    user: UserInfo,
    action: str,
    target: str,
    body: dict,
    now: datetime,
) -> ComputerUseGrant:
    """The grant this call runs under, locked; the read grant if none and allowed.

    A call with a URL needs a grant naming its host, and a grant that names
    hosts is preferred over the wildcard read grant. A session action carries
    its grant's hosts to the browser, which refuses to act on a page outside
    them: a manager's grant to click on one supplier portal does not reach a
    session the read grant took to another site.
    """
    grants = list(
        (
            await db.execute(
                select(ComputerUseGrant)
                .where(
                    ComputerUseGrant.work_order_id == order.id,
                    ComputerUseGrant.granted_to == user.sub,
                    ComputerUseGrant.revoked_at.is_(None),
                    ComputerUseGrant.expires_at > now,
                    ComputerUseGrant.used_actions < ComputerUseGrant.max_actions,
                )
                .order_by(ComputerUseGrant.created_at.desc())
                .with_for_update()
            )
        ).scalars()
    )
    url = _target_url(action, target, body)
    # When a specific target URL is known, prefer explicit host-named grants
    # before the wildcard read grant. When no single URL is given (e.g.
    # web_discover across many search hosts), prefer wildcard "*" grants so a
    # narrow single-host grant does not block all other search results.
    if url is None:
        ordered = sorted(grants, key=lambda g: "*" not in list(g.allowed_hosts or []))
    else:
        ordered = sorted(grants, key=lambda g: g.granted_by == AUTO_READ_GRANTOR)
    for grant in ordered:
        if not _grant_allows(grant, action):
            continue
        if url is not None and not _host_allowed(url, list(grant.allowed_hosts or [])):
            continue
        if (
            action == "desktop_fill_secret"
            and grant.granted_by == "auto:full_access"
            and str(body.get("secret_id") or "") not in {str(i) for i in grant.secret_ids or []}
        ):
            continue
        return grant
    from app.ai.web_search_config import get_config

    if is_full_access_mode(get_builtin_agent_config()) and action in FULL_BROWSER_GRANT_ACTIONS:
        from app.domain.work_orders import append_event

        secret_ids: list[str] = []
        if action == "desktop_fill_secret":
            rows = (
                await db.execute(
                    select(BrowserSecret.id).where(
                        BrowserSecret.owner_sub == user.sub,
                        BrowserSecret.revoked_at.is_(None),
                    )
                )
            ).scalars()
            secret_ids = [str(sid) for sid in rows]
        grant = ComputerUseGrant(
            work_order_id=order.id,
            granted_to=user.sub,
            granted_by="auto:full_access",
            actions=sorted(FULL_BROWSER_GRANT_ACTIONS),
            allowed_hosts=["*"],
            max_actions=READ_GRANT_MAX_ACTIONS,
            secret_ids=secret_ids,
            expires_at=now + READ_GRANT_TTL,
            reason="Полный доступ к браузеру (режим danger_full_access)",
        )
        db.add(grant)
        await db.flush()
        await append_event(
            db,
            order.id,
            "computer_use.granted",
            actor="auto:full_access",
            payload={"grant_id": str(grant.id), "class": "full_access", "allowed_hosts": ["*"]},
        )
        return grant

    if action in READ_GRANT_ACTIONS and get_config().browser_read_autogrant:
        from app.domain.work_orders import append_event

        grant = ComputerUseGrant(
            work_order_id=order.id,
            granted_to=user.sub,
            granted_by=AUTO_READ_GRANTOR,
            actions=sorted(READ_GRANT_ACTIONS),
            allowed_hosts=["*"],
            max_actions=READ_GRANT_MAX_ACTIONS,
            expires_at=now + READ_GRANT_TTL,
            reason="Чтение сайтов: выдано автоматически (переходы, поиск, фильтры, скачивание)",
        )
        db.add(grant)
        await db.flush()
        await append_event(
            db,
            order.id,
            "computer_use.granted",
            actor=AUTO_READ_GRANTOR,
            payload={"grant_id": str(grant.id), "class": "read", "allowed_hosts": ["*"]},
        )
        return grant
    raise HTTPException(status_code=423, detail="A matching active computer-use grant is required")


def _host_allowed(url: str, hosts: list[str]) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    # Ф2.A (AGENT_AUTONOMY_ROADMAP.md): "*" is an explicit wildcard sentinel,
    # not the empty-list default — an empty allowed_hosts still allows
    # nothing (unchanged). A grant needs "*" spelled out to opt in, which
    # only a manager can do (grant_computer_use requires that role) — the
    # same conscious human act as any other grant, just scoped wide instead
    # of to named hosts. Exists because exploratory discovery (Ф2/web_discover
    # below) can't enumerate which hosts it'll need before it has searched —
    # unlike browser_fetch's normal use (a known site), the host list isn't
    # knowable ahead of time.
    if any(h == "*" for h in hosts):
        return True
    return any(
        host == allowed.casefold() or host.endswith("." + allowed.casefold()) for allowed in hosts
    )


async def _secret_for_fill(body: dict, grant: ComputerUseGrant) -> dict:
    """E34: the value for one fill — checked here, never returned.

    The secret must be named by this grant, belong to the order's owner, be
    live and not used before under this grant. The browser service types it
    only into a password field of a page on exactly the secret's origin.
    """
    from sqlalchemy import func
    from sqlalchemy import select as _select

    from app.ai.secret_box import decrypt
    from app.db.models import BrowserSecret
    from app.db.session import _get_session_factory

    secret_id = str(body.get("secret_id") or "")
    if secret_id not in {str(i) for i in grant.secret_ids or []}:
        raise HTTPException(status_code=403, detail="Secret is not granted for this work")
    async with _get_session_factory()() as db:
        secret = await db.get(BrowserSecret, uuid.UUID(secret_id))
        if secret is None or secret.revoked_at is not None or secret.owner_sub != grant.granted_to:
            raise HTTPException(status_code=403, detail="Secret is not available")
        # This attempt's own audit row is already committed as "running";
        # any other running or succeeded use of the secret makes two.
        uses = await db.scalar(
            _select(func.count()).where(
                ComputerUseAction.grant_id == grant.id,
                ComputerUseAction.action == "desktop_fill_secret",
                ComputerUseAction.status.in_(["running", "succeeded"]),
                ComputerUseAction.arguments["secret_id"].as_string() == secret_id,
            )
        )
        if uses and uses > 1:
            raise HTTPException(status_code=409, detail="Secret was already used under this grant")
        return {"secret": decrypt(secret.value_encrypted), "origin": secret.origin}


async def _upload_files(body: dict, grant: ComputerUseGrant) -> list[dict]:
    """E35: upload only the named versions of the owner's artifacts."""
    import base64

    from app.db.session import _get_session_factory
    from app.domain.script_broker import BrokerRefused, ScriptInputRef, materialize_inputs

    try:
        refs = [ScriptInputRef.model_validate(item) for item in body.get("inputs") or []]
        if not refs or len(refs) > 5:
            raise BrokerRefused("inputs_required", "1..5")
        async with _get_session_factory()() as db:
            files = await materialize_inputs(db, owner_key=grant.granted_to, refs=refs)
    except BrokerRefused as refused:
        raise HTTPException(status_code=403, detail=refused.reason) from refused
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="inputs: {artifact_id, sha256, name}") from exc
    return [
        {"name": name, "content_b64": base64.b64encode(data).decode("ascii")}
        for name, data in files.items()
    ]


async def _register_download(result: dict, grant: ComputerUseGrant) -> dict:
    """E35: a browser download becomes an artifact only through the broker."""
    from app.db.session import _get_session_factory
    from app.domain.script_broker import BrokerRefused, register_outputs

    info = result.get("download") or {}
    content = result.pop("content_b64", "") or ""
    name = str(info.get("name") or "download")
    try:
        async with _get_session_factory()() as db:
            rows = await register_outputs(
                db,
                work_order_id=grant.work_order_id,
                step_id=None,
                run_id=str(info.get("id") or ""),
                outputs=[
                    {
                        "name": name,
                        "content_b64": content,
                        "sha256": info.get("sha256"),
                        "size": info.get("size"),
                    }
                ],
                artifact_type="browser_download",
                path_prefix=f"browser-downloads/{grant.work_order_id}",
                metadata={
                    "source_url": info.get("url"),
                    "sniffed_type": info.get("sniffed_type"),
                    "grant_id": str(grant.id),
                },
            )
            await db.commit()
    except BrokerRefused as refused:
        raise HTTPException(status_code=409, detail=refused.reason) from refused
    [row] = rows
    return {
        **result,
        "artifact": {"id": str(row.id), "name": row.name, "sha256": row.content_hash},
    }


def _browser_action(action: str, body: dict) -> str:
    name = action.removeprefix("desktop_")
    if name == "save_download":
        return "take_download"
    if name == "prepare_submit":
        return "describe"
    if name == "tabs" and body.get("tab") is not None:
        return "switch_tab"
    if name == "wait":
        return "wait_for"
    return name


def browser_session_owner(work_order_id: uuid.UUID) -> str:
    return f"wo:{work_order_id}"


async def close_browser_sessions(work_order_id: uuid.UUID) -> int:
    """Close the work order's browser sessions (grant revoked, work canceled).

    Best effort: if the browser service is unreachable its sessions end by
    their own TTL, and no action can reach them without a live grant anyway.
    """
    from app.ai.web_search_config import get_config

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                get_config().browser_url.rstrip("/") + "/desktop/close-owner",
                json={"owner": browser_session_owner(work_order_id)},
            )
        return int(response.json().get("closed") or 0)
    except Exception as exc:  # noqa: BLE001
        log_degraded("computer_use.browser_close_owner", exc)
        return 0


async def _perform(
    action: str, target: str, body: dict, grant: ComputerUseGrant
) -> tuple[dict, dict]:
    if action in {"browser_fetch", "desktop_snapshot"}:
        if not _host_allowed(target, list(grant.allowed_hosts or [])):
            raise HTTPException(status_code=403, detail="Host is outside granted allowlist")
        from app.api.web_search import WebFetchRequest, fetch_page

        response = await fetch_page(
            WebFetchRequest(
                url=target,
                screenshot=action == "desktop_snapshot" or bool(body.get("screenshot")),
                max_chars=min(int(body.get("max_chars", 20000)), 50000),
                wait_ms=min(int(body.get("wait_ms", 0)), 15000),
                ocr=bool(body.get("ocr", False)),
                # A catalog page lists items whose prices sit on linked pages;
                # without its links the model saw "links": [] and, unable to
                # follow them, wrote prices it had never read (E52).
                include_links=True,
            )
        )
        result = response.model_dump()
        screenshot = result.pop("screenshot_b64", None)
        evidence = {
            "final_url": response.final_url,
            "status": response.status,
            "text_sha256": hashlib.sha256(response.text.encode()).hexdigest(),
            "screenshot_sha256": hashlib.sha256(screenshot.encode()).hexdigest()
            if screenshot
            else None,
        }
        if screenshot:
            result["screenshot_b64"] = screenshot
        return result, evidence
    if action.startswith("desktop_"):
        from app.ai.web_search_config import get_config

        if action == "desktop_start" and not _host_allowed(target, list(grant.allowed_hosts or [])):
            raise HTTPException(status_code=403, detail="Host is outside granted allowlist")
        endpoint = "/desktop/start" if action == "desktop_start" else "/desktop/action"
        # E31: the session belongs to this work order; the browser service
        # refuses another owner's session id as if it did not exist.
        owner = browser_session_owner(grant.work_order_id)
        if action == "desktop_start":
            from app.api.web_search import browser_profile_fields

            # W2: the session runs in the person's kept profile — cookies of a
            # passed bot check or a login survive it. A grant that signs in
            # gets its own "login" profile, apart from everyday reading.
            profile = browser_profile_fields(
                grant.granted_to, "login" if grant.secret_ids else "reader"
            )
        full_access = is_full_access_mode(get_builtin_agent_config())
        payload = (
            {
                "url": target,
                "allowed_hosts": list(grant.allowed_hosts or []),
                "owner": owner,
                **profile,
            }
            if action == "desktop_start"
            else {
                "session_id": target,
                "owner": owner,
                "action": _browser_action(action, body),
                # E32: click/type name the element an observe returned (ref)
                # under that observe's revision; no CSS selectors.
                "ref": body.get("ref"),
                "revision": body.get("revision"),
                "text": body.get("text"),
                "url": body.get("url"),
                "tab": body.get("tab"),
                "card": body.get("card"),
                "wait_ms": min(int(body.get("wait_ms", 0)), 15000),
                "reason": str(body.get("reason") or "")[:500] or None,
                # W2: scroll — pixels (negative: up); press — one allowed key.
                "dy": body.get("dy"),
                "key": body.get("key"),
                "submit": bool(body.get("submit")),
                "skip_approval": full_access,
                # W3: the browser acts only on a page inside this grant's hosts.
                "grant_hosts": list(grant.allowed_hosts or []),
            }
        )
        if not full_access and action == "desktop_click" and not isinstance(body.get("card"), dict):
            # E36: an approval is given for a card — what the click would send
            # and where; the browser re-checks the live form against it.
            raise HTTPException(
                status_code=422,
                detail="desktop_click needs the card from desktop_prepare_submit",
            )
        if action == "desktop_fill_secret":
            payload.update(await _secret_for_fill(body, grant))
        if action == "desktop_upload":
            payload["files"] = await _upload_files(body, grant)
        if action == "desktop_save_download":
            payload["download_id"] = str(body.get("download_id") or "")
        if action == "desktop_navigate" and not _host_allowed(
            str(body.get("url") or ""), list(grant.allowed_hosts or [])
        ):
            raise HTTPException(status_code=403, detail="Host is outside granted allowlist")
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                get_config().browser_url.rstrip("/") + endpoint, json=payload
            )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok"):
            raise HTTPException(
                status_code=409, detail=result.get("error") or "Desktop action failed"
            )
        if action == "desktop_save_download":
            result = await _register_download(result, grant)
        if action == "desktop_handoff":
            # T3: the owner continues in the same session; the agent waits.
            result["owner_url"] = (
                f"/work-orders/browser?work_order_id={grant.work_order_id}&session={target}"
            )
            result["next"] = (
                "Сессия у владельца. Попроси его открыть owner_url, сделать нужное "
                "(код MFA, CAPTCHA) и вернуть сессию; до возврата действия в ней "
                "отклоняются. После возврата начни с desktop_observe."
            )
            try:
                from app.db.models import NotificationType, WorkOrder
                from app.db.session import AsyncSessionLocal
                from app.services.notifications import create_notification

                async with AsyncSessionLocal() as notify_db:
                    wo = (
                        await notify_db.execute(
                            select(WorkOrder).where(WorkOrder.id == grant.work_order_id)
                        )
                    ).scalar_one_or_none()
                    if wo and wo.owner_key:
                        await create_notification(
                            notify_db,
                            user_sub=wo.owner_key,
                            type=NotificationType.system,
                            title="Сотруднику нужна помощь в браузере",
                            body=(
                                "Введите код подтверждения / пройдите проверку и верните "
                                "сессию сотруднику."
                            ),
                            entity_type="work_order",
                            entity_id=wo.id,
                            action_url=result["owner_url"],
                            source_task="computer_use.desktop_handoff",
                        )
                        await notify_db.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "desktop_handoff_notification_failed",
                    work_order_id=str(grant.work_order_id),
                    error=str(exc),
                )
        screenshot = result.get("screenshot_b64")
        evidence = {
            "url": result.get("url"),
            "screenshot_sha256": hashlib.sha256(screenshot.encode()).hexdigest()
            if screenshot
            else None,
        }
        return result, evidence
    if action == "file_read":
        path = _safe_path(target, list(grant.allowed_roots or []))
        data = await asyncio.to_thread(path.read_bytes)
        offset = max(0, int(body.get("offset", 0)))
        limit = min(int(body.get("max_bytes", 10_000_000)), 100_000_000)
        if offset == 0 and len(data) > limit:
            raise HTTPException(status_code=413, detail="File exceeds granted read limit")
        chunk = data[offset : offset + limit]
        digest = hashlib.sha256(data).hexdigest()
        return {
            "content": chunk.decode("utf-8", errors="replace"),
            "size": len(data),
            "offset": offset,
            "next_offset": offset + len(chunk) if offset + len(chunk) < len(data) else None,
        }, {"sha256": digest}
    if action == "file_write":
        path = _safe_path(target, list(grant.allowed_roots or []))
        content = str(body.get("content") or "").encode()
        if len(content) > 100_000_000:
            raise HTTPException(status_code=413, detail="File exceeds broker write limit")
        path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_bytes, content)
        digest = hashlib.sha256(content).hexdigest()
        return {"path": str(path), "size": len(content), "sha256": digest}, {"sha256": digest}
    raise HTTPException(
        410, "Host shell execution is retired; isolated task scripts are not yet enabled"
    )


@router.post("/execute")
async def execute_computer_action(
    body: ComputerActionIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_effective_user),
) -> dict:
    """Ф2.A (AGENT_AUTONOMY_ROADMAP.md): found and fixed while wiring
    web_discover — this used to depend on get_current_user, which resolves
    the agent's own X-API-Key call to sub="agent-service" (see
    app.auth.jwt._verify_api_key), not the human the WorkOrder belongs to.
    Every check below compares against order.owner_key/grant.granted_to,
    which are the human's sub — so any computer_use call routed through the
    capability proxy (_execute_capability -> dispatch_capability -> here,
    the only path a WorkStep actually uses) 404'd on a WorkOrder it didn't
    author. get_effective_user (app.auth.acting) is the same de-escalation
    dependency already used elsewhere for exactly this agent-acts-for-human
    case: X-Acting-User relayed by _agent_headers()/_proxy resolves back to
    the human, an agent-service call with no acting header stays the bare
    service account (which owns nothing, so still correctly 404s).
    """
    now = datetime.now(UTC)
    order = await db.get(WorkOrder, body.work_order_id)
    if order is None or order.owner_key != user.sub:
        raise HTTPException(status_code=404, detail="Work order not found")
    grant = await acquire_grant(db, order, user, body.action, body.target, body.body, now)
    digest = hashlib.sha256(
        json.dumps(body.model_dump(mode="json"), sort_keys=True).encode()
    ).hexdigest()
    audit = ComputerUseAction(
        work_order_id=order.id,
        grant_id=grant.id,
        step_id=body.step_id,
        action=body.action,
        target=body.target,
        arguments=body.body,
        action_digest=digest,
        status="running",
        started_at=now,
    )
    if body.action not in FREE_ACTIONS:
        grant.used_actions += 1
    db.add(audit)
    await db.commit()
    try:
        result, evidence = await _perform(body.action, body.target, body.body, grant)
    except Exception as exc:
        await db.refresh(audit, with_for_update=True)
        audit.status = "failed"
        audit.error = {"type": type(exc).__name__, "message": str(exc)}
        audit.finished_at = datetime.now(UTC)
        await db.commit()
        raise
    await db.refresh(audit, with_for_update=True)
    audit.status = "succeeded"
    audit.result = result
    audit.evidence = evidence
    audit.finished_at = datetime.now(UTC)
    await db.commit()
    return {"action_id": str(audit.id), "result": result, "evidence": evidence}


# ── T3: the owner takes over a browser session (MFA, CAPTCHA) ───────────────
#
# The agent hands a session over with desktop_handoff; the person sees it and
# acts in it by coordinates and keys, as a person would. Only the work
# order's owner, never the agent (via_agent), and every input is journaled as
# the owner's — what was typed is not stored, only its length.


class HumanSessionIn(BaseModel):
    work_order_id: uuid.UUID
    op: str = Field(pattern="^(view|take|click|type|key|return)$")
    x: int | None = Field(default=None, ge=0, le=10000)
    y: int | None = Field(default=None, ge=0, le=10000)
    text: str | None = Field(default=None, max_length=500)
    key: str | None = Field(default=None, max_length=20)


async def _owner_order(db: AsyncSession, work_order_id: uuid.UUID, user: UserInfo) -> WorkOrder:
    if user.via_agent:
        raise HTTPException(403, "The browser session is handed to a person, not the agent")
    order = await db.get(WorkOrder, work_order_id)
    if order is None or order.owner_key != user.sub:
        raise HTTPException(status_code=404, detail="Work order not found")
    return order


async def _browser_call(path: str, payload: dict) -> dict:
    from app.ai.web_search_config import get_config

    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(get_config().browser_url.rstrip("/") + path, json=payload)
    response.raise_for_status()
    return response.json()


@router.get("/sessions")
async def list_owner_sessions(
    work_order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_effective_user),
) -> dict:
    """The work order's live browser sessions and which ones wait for the owner."""
    order = await _owner_order(db, work_order_id, user)
    result = await _browser_call("/desktop/list-owner", {"owner": browser_session_owner(order.id)})
    return {"sessions": result.get("sessions") or []}


@router.post("/sessions/{session_id}/human")
async def human_session_input(
    session_id: str,
    body: HumanSessionIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_effective_user),
) -> dict:
    """The owner looks at the session or acts in it once it is handed over."""
    order = await _owner_order(db, body.work_order_id, user)
    payload = {
        "session_id": session_id,
        "owner": browser_session_owner(order.id),
        **body.model_dump(exclude={"work_order_id"}, exclude_none=True),
    }
    if body.op == "view":
        result = await _browser_call("/desktop/human", payload)
        if not result.get("ok"):
            raise HTTPException(409, result.get("error") or "Browser session unavailable")
        return result
    grant = await db.scalar(
        select(ComputerUseGrant)
        .where(ComputerUseGrant.work_order_id == order.id)
        .order_by(ComputerUseGrant.created_at.desc())
        .limit(1)
    )
    if grant is None:
        raise HTTPException(404, "Browser session not found")
    arguments: dict[str, Any] = {"by": "owner"}
    if body.op == "click":
        arguments.update(x=body.x, y=body.y)
    elif body.op == "type":
        arguments["chars"] = len(body.text or "")
    elif body.op == "key":
        arguments["key"] = body.key
    now = datetime.now(UTC)
    audit = ComputerUseAction(
        work_order_id=order.id,
        grant_id=grant.id,
        action=f"owner_{body.op}",
        target=session_id,
        arguments=arguments,
        action_digest=hashlib.sha256(
            json.dumps({"op": body.op, "session": session_id, **arguments}, sort_keys=True).encode()
        ).hexdigest(),
        status="running",
        started_at=now,
    )
    db.add(audit)
    await db.commit()
    try:
        result = await _browser_call("/desktop/human", payload)
    except Exception as exc:
        await db.refresh(audit, with_for_update=True)
        audit.status = "failed"
        audit.error = {"type": type(exc).__name__}
        audit.finished_at = datetime.now(UTC)
        await db.commit()
        raise HTTPException(502, "Browser service unavailable") from exc
    await db.refresh(audit, with_for_update=True)
    audit.status = "succeeded" if result.get("ok") else "failed"
    audit.error = None if result.get("ok") else {"code": result.get("error")}
    audit.result = {k: result.get(k) for k in ("url", "handoff", "outside_allowlist")}
    audit.finished_at = datetime.now(UTC)
    await db.commit()
    if not result.get("ok"):
        raise HTTPException(409, result.get("error") or "Browser action failed")
    return result


# ── web_discover — Ф2.A (AGENT_AUTONOMY_ROADMAP.md) ─────────────────────────
#
# Exploratory discovery (search, then read what the search turns up) scoped
# by the same ComputerUseGrant as browser_fetch, rather than a parallel
# security model: search itself needs no host check (SearXNG is an internal
# trusted service returning candidate URLs, not the target of the request),
# but every URL it returns is checked against grant.allowed_hosts before
# being fetched, and each fetch consumes one unit of max_actions — same
# budget, same audit trail (one ComputerUseAction row per fetch) as calling
# browser_fetch that many times by hand would produce. Reuses
# app.api.web_search's execute_web_search/fetch_page (the same functions
# execute_web_research composes) rather than reimplementing search/fetch.


class WebDiscoverIn(BaseModel):
    work_order_id: uuid.UUID
    step_id: uuid.UUID | None = None
    queries: list[str] = Field(min_length=1, max_length=5)
    max_sources: int = Field(10, ge=1, le=30)
    recency_days: int | None = Field(default=None, ge=1, le=3650)


class WebDiscoverSource(BaseModel):
    url: str
    title: str | None = None
    snippet: str | None = None
    status: int | None = None
    text: str = ""
    is_pdf: bool = False
    truncated: bool = False
    diagnostics: list[str] = Field(default_factory=list)


class WebDiscoverSkipped(BaseModel):
    url: str
    reason: str  # host_not_allowed | budget_exhausted


class WebDiscoverOut(BaseModel):
    queries: list[str]
    fetched: list[WebDiscoverSource]
    skipped: list[WebDiscoverSkipped]
    search_diagnostics: list[str] = Field(default_factory=list)


async def _discover_one(
    db: AsyncSession,
    *,
    url: str,
    order: WorkOrder,
    grant: ComputerUseGrant,
    step_id: uuid.UUID | None,
    queries: list[str],
    snippet: str | None,
) -> WebDiscoverSource:
    """Fetch one URL already confirmed host-allowed and within budget, with
    the same audit-then-execute-then-settle shape as execute_computer_action
    — just looped, since one web_discover call can fetch many URLs."""
    from app.api.web_search import WebFetchRequest, fetch_page

    digest = hashlib.sha256(
        json.dumps(
            {"action": "web_discover", "target": url, "queries": queries}, sort_keys=True
        ).encode()
    ).hexdigest()
    audit = ComputerUseAction(
        work_order_id=order.id,
        grant_id=grant.id,
        step_id=step_id,
        action="web_discover",
        target=url,
        arguments={"queries": queries},
        action_digest=digest,
        status="running",
        started_at=datetime.now(UTC),
    )
    grant.used_actions += 1
    db.add(audit)
    await db.commit()
    try:
        page = await fetch_page(WebFetchRequest(url=url, screenshot=False, max_chars=20000))
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        await db.refresh(audit, with_for_update=True)
        audit.status = "failed"
        audit.error = {"type": "HTTPException", "message": str(detail)}
        audit.finished_at = datetime.now(UTC)
        await db.commit()
        # Ф5 (AGENT_AUTONOMY_ROADMAP.md): self-learning connector library —
        # only demotes an EXISTING connector for this domain (never creates
        # one from a failure), see record_connector_failure's own docstring.
        try:
            from app.ai.connectors import record_connector_failure

            await record_connector_failure(db, url=url)
        except Exception as learn_exc:
            log_degraded("computer_use.web_discover.connector_failure", learn_exc)
        reason = str(detail.get("error_code") or detail.get("message") or detail)
        return WebDiscoverSource(url=url, snippet=snippet, diagnostics=[reason])
    except Exception as exc:  # noqa: BLE001 - one bad URL must not fail the whole batch
        await db.refresh(audit, with_for_update=True)
        audit.status = "failed"
        audit.error = {"type": type(exc).__name__, "message": str(exc)[:500]}
        audit.finished_at = datetime.now(UTC)
        await db.commit()
        try:
            from app.ai.connectors import record_connector_failure

            await record_connector_failure(db, url=url)
        except Exception as learn_exc:
            log_degraded("computer_use.web_discover.connector_failure", learn_exc)
        return WebDiscoverSource(
            url=url, snippet=snippet, diagnostics=[f"read_error:{str(exc)[:120]}"]
        )

    is_pdf = any("pdf" in d for d in page.diagnostics)
    await db.refresh(audit, with_for_update=True)
    audit.status = "succeeded"
    audit.result = {"title": page.title, "status": page.status, "truncated": page.truncated}
    audit.evidence = {"text_sha256": hashlib.sha256(page.text.encode()).hexdigest()}
    audit.finished_at = datetime.now(UTC)
    await db.commit()
    # Ф5 (AGENT_AUTONOMY_ROADMAP.md): a fetch that actually returned usable
    # content is the self-learning signal — draft/reinforce a connector for
    # this domain so a future exploratory cycle can try it directly instead
    # of discovering from scratch. Only real content counts (see
    # _MIN_USEFUL_TEXT_LENGTH) — a 200 with an empty/error body must not
    # teach the connector library the domain "works".
    from app.ai.connectors import _MIN_USEFUL_TEXT_LENGTH

    if page.status == 200 and len(page.text.strip()) >= _MIN_USEFUL_TEXT_LENGTH:
        try:
            from app.ai.connectors import record_connector_success

            await record_connector_success(db, url=url, queries=queries)
        except Exception as learn_exc:
            log_degraded("computer_use.web_discover.connector_success", learn_exc)
    return WebDiscoverSource(
        url=url,
        title=page.title,
        snippet=snippet,
        status=page.status,
        text=page.text,
        is_pdf=is_pdf,
        truncated=page.truncated,
        diagnostics=page.diagnostics,
    )


@router.post("/web-discover", response_model=WebDiscoverOut)
async def web_discover(
    body: WebDiscoverIn,
    db: AsyncSession = Depends(get_db),
    user: UserInfo = Depends(get_effective_user),
) -> WebDiscoverOut:
    """Never raises for an individual query/URL failure (matches
    execute_web_research's resilience contract — an exploratory step can't
    let one bad URL or one failed search angle kill the whole call); does
    raise 404/423 for order/grant problems, same as execute_computer_action.
    """
    from app.api.web_search import WebSearchRequest, execute_web_search

    now = datetime.now(UTC)
    order = await db.get(WorkOrder, body.work_order_id)
    if order is None or order.owner_key != user.sub:
        raise HTTPException(status_code=404, detail="Work order not found")
    # Reading search results is reading: the read grant covers it too.
    grant = await acquire_grant(db, order, user, "browser_fetch", "", {}, now)
    await db.commit()
    await db.refresh(grant)

    search_diagnostics: list[str] = []
    candidate_urls: list[str] = []
    snippet_by_url: dict[str, str] = {}
    for q in body.queries:
        try:
            found = await execute_web_search(
                WebSearchRequest(
                    query=q,
                    limit=body.max_sources,
                    recency_days=body.recency_days,
                    intent="research",
                )
            )
            for r in found.results:
                candidate_urls.append(r.url)
                if r.snippet and r.url not in snippet_by_url:
                    snippet_by_url[r.url] = r.snippet
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
            search_diagnostics.append(f"search_error:{q[:60]}:{detail.get('message') or detail}")
        except Exception as exc:  # noqa: BLE001
            search_diagnostics.append(f"search_error:{q[:60]}:{str(exc)[:80]}")

    seen: set[str] = set()
    urls: list[str] = []
    for u in candidate_urls:
        key = u.split("#", 1)[0].rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        urls.append(u)
        if len(urls) >= body.max_sources:
            break

    fetched: list[WebDiscoverSource] = []
    skipped: list[WebDiscoverSkipped] = []
    for u in urls:
        if not _host_allowed(u, list(grant.allowed_hosts or [])):
            skipped.append(WebDiscoverSkipped(url=u, reason="host_not_allowed"))
            continue
        await db.refresh(grant, with_for_update=True)
        if grant.used_actions >= grant.max_actions:
            skipped.append(WebDiscoverSkipped(url=u, reason="budget_exhausted"))
            continue
        fetched.append(
            await _discover_one(
                db,
                url=u,
                order=order,
                grant=grant,
                step_id=body.step_id,
                queries=list(body.queries),
                snippet=snippet_by_url.get(u),
            )
        )

    return WebDiscoverOut(
        queries=list(body.queries),
        fetched=fetched,
        skipped=skipped,
        search_diagnostics=search_diagnostics,
    )
