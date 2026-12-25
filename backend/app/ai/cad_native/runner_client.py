"""Async HTTP client for the isolated `cad-freecad-runner` sandbox."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import zlib
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import settings


class NativeRunnerUnavailable(RuntimeError):
    """Raised when `cad-freecad-runner` cannot be reached or returns 5xx."""


@dataclass
class NativeRunResult:
    ok: bool
    error: str | None = None
    brep_zlib_b64: str | None = None
    brep_sha256: str | None = None
    brep_bytes: bytes | None = None
    measurements: dict[str, Any] = field(default_factory=dict)
    part_meta: dict[str, Any] | None = None
    pmi_meta: dict[str, Any] | None = None
    duration_s: float = 0.0
    stdout_tail: str = ""


async def execute_freecad_script(
    code: str,
    *,
    timeout_s: float = 90.0,
    max_busy_retries: int = 6,
    busy_base_delay_s: float = 1.5,
) -> NativeRunResult:
    """Execute a FreeCAD Part Python script inside `cad-freecad-runner`."""
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/execute"
    response: httpx.Response | None = None
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_s) + 20.0, connect=5.0)
        ) as client:
            for attempt in range(max_busy_retries + 1):
                response = await client.post(
                    url,
                    json={"code": code, "timeout_s": float(timeout_s)},
                )
                if response.status_code != 429:
                    break
                if attempt < max_busy_retries:
                    retry_after_raw = response.headers.get("Retry-After")
                    delay: float | None = None
                    if retry_after_raw is not None:
                        try:
                            delay = max(0.2, min(10.0, float(retry_after_raw)))
                        except ValueError:
                            delay = None
                    if delay is None:
                        delay = min(8.0, busy_base_delay_s * (1.5**attempt))
                    await asyncio.sleep(delay)
                    continue
                raise NativeRunnerUnavailable(
                    f"cad-freecad-runner занят (HTTP 429 после {max_busy_retries} повторов): {response.text[:300]}"
                )
    except httpx.HTTPError as exc:
        detail = str(exc).strip() or type(exc).__name__
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {detail}") from exc

    assert response is not None

    if response.status_code >= 500:
        raise NativeRunnerUnavailable(
            f"cad-freecad-runner вернул HTTP {response.status_code}: {response.text[:400]}"
        )
    if response.status_code != 200:
        return NativeRunResult(
            ok=False,
            error=f"cad-freecad-runner отклонил запрос (HTTP {response.status_code}): {response.text[:400]}",
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner вернул не-JSON: {exc}") from exc

    duration_s = float(data.get("duration_s") or 0.0)
    stdout_tail = str(data.get("stdout_tail") or "")
    if not data.get("ok"):
        return NativeRunResult(
            ok=False,
            error=str(data.get("error") or "Неизвестная ошибка выполнения FreeCAD-скрипта"),
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    res = data.get("result") or {}
    b64 = res.get("brep_zlib_b64")
    if not isinstance(b64, str) or not b64:
        return NativeRunResult(
            ok=False,
            error="cad-freecad-runner не вернул brep_zlib_b64",
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    try:
        raw_brep = zlib.decompress(base64.b64decode(b64.encode("ascii"), validate=True))
    except Exception as exc:  # noqa: BLE001
        return NativeRunResult(
            ok=False,
            error=f"Повреждённый BREP от cad-freecad-runner: {exc}",
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    actual_sha = hashlib.sha256(raw_brep).hexdigest().lower()
    reported_sha = str(res.get("brep_sha256") or "").strip().lower()
    if reported_sha and actual_sha != reported_sha:
        return NativeRunResult(
            ok=False,
            error=f"Несовпадение sha256 BREP ({actual_sha[:12]} != {reported_sha[:12]})",
            duration_s=duration_s,
            stdout_tail=stdout_tail,
        )

    return NativeRunResult(
        ok=True,
        brep_zlib_b64=b64,
        brep_sha256=actual_sha,
        brep_bytes=raw_brep,
        measurements=dict(res.get("measurements") or {}),
        part_meta=res.get("part_meta") if isinstance(res.get("part_meta"), dict) else None,
        pmi_meta=res.get("pmi_meta") if isinstance(res.get("pmi_meta"), dict) else None,
        duration_s=duration_s,
        stdout_tail=stdout_tail,
    )


async def create_freecad_session() -> str:
    """Open a new live stateful FreeCAD session in ``cad-freecad-runner``."""
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
            resp = await client.post(url)
    except httpx.HTTPError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {exc}") from exc
    if resp.status_code != 200:
        raise NativeRunnerUnavailable(
            f"Не удалось открыть сессию FreeCAD (HTTP {resp.status_code}): {resp.text[:300]}"
        )
    data = resp.json()
    sid = str(data.get("session_id") or "")
    if not sid:
        raise NativeRunnerUnavailable("cad-freecad-runner не вернул session_id")
    return sid


async def exec_freecad_session(
    session_id: str,
    code: str,
    *,
    step_name: str | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute one incremental FreeCAD Python fragment inside an active session."""
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session/{session_id}/exec"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_s) + 15.0, connect=5.0)
        ) as client:
            resp = await client.post(
                url,
                json={"code": code, "step_name": step_name, "timeout_s": float(timeout_s)},
            )
    except httpx.HTTPError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {exc}") from exc
    if resp.status_code == 404:
        return {"ok": False, "session_expired": True, "error": "Сессия FreeCAD истекла"}
    if resp.status_code >= 500:
        raise NativeRunnerUnavailable(
            f"cad-freecad-runner вернул HTTP {resp.status_code}: {resp.text[:300]}"
        )
    return resp.json()


async def get_freecad_session_objects(session_id: str) -> dict[str, Any]:
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session/{session_id}/objects"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            resp = await client.get(url)
    except httpx.HTTPError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {exc}") from exc
    if resp.status_code == 404:
        return {"ok": False, "session_expired": True, "error": "Сессия FreeCAD истекла"}
    return resp.json()


async def undo_freecad_session(session_id: str, *, steps: int = 1) -> dict[str, Any]:
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session/{session_id}/undo"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as client:
            resp = await client.post(url, json={"steps": int(steps)})
    except httpx.HTTPError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {exc}") from exc
    if resp.status_code == 404:
        return {"ok": False, "session_expired": True, "error": "Сессия FreeCAD истекла"}
    return resp.json()


async def snapshot_freecad_session(
    session_id: str,
    *,
    target: str = "result",
    timeout_s: float = 60.0,
) -> tuple[NativeRunResult, str]:
    """Export validated B-Rep + assembled script from a live session."""
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session/{session_id}/snapshot"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_s) + 15.0, connect=5.0)
        ) as client:
            resp = await client.post(url, json={"target": target, "timeout_s": float(timeout_s)})
    except httpx.HTTPError as exc:
        raise NativeRunnerUnavailable(f"cad-freecad-runner недоступен: {exc}") from exc
    if resp.status_code != 200:
        return NativeRunResult(ok=False, error=f"HTTP {resp.status_code}: {resp.text[:300]}"), ""
    data = resp.json()
    assembled = str(data.get("assembled_script") or "")
    if not data.get("ok"):
        return NativeRunResult(
            ok=False, error=str(data.get("error") or "Ошибка snapshot")
        ), assembled
    res = data.get("result") or {}
    b64 = res.get("brep_zlib_b64")
    if not isinstance(b64, str) or not b64:
        return NativeRunResult(ok=False, error="Snapshot не вернул brep_zlib_b64"), assembled
    raw_brep = zlib.decompress(base64.b64decode(b64.encode("ascii"), validate=True))
    actual_sha = hashlib.sha256(raw_brep).hexdigest().lower()
    return (
        NativeRunResult(
            ok=True,
            brep_zlib_b64=b64,
            brep_sha256=actual_sha,
            brep_bytes=raw_brep,
            measurements=dict(res.get("measurements") or {}),
            part_meta=res.get("part_meta") if isinstance(res.get("part_meta"), dict) else None,
            pmi_meta=res.get("pmi_meta") if isinstance(res.get("pmi_meta"), dict) else None,
            duration_s=float(data.get("duration_s") or 0.0),
        ),
        assembled,
    )


async def delete_freecad_session(session_id: str) -> None:
    url = f"{settings.cad_freecad_runner_url.rstrip('/')}/session/{session_id}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
            await client.delete(url)
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass
