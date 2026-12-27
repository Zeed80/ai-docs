"""Typed client for the isolated FreeCAD/OpenCascade compilation service."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
import zipfile
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import httpx

from app.ai.cad_ir.feature_tree import FeatureTreeCandidate
from app.config import settings


class CadKernelError(RuntimeError):
    pass


class CadKernelUnavailable(CadKernelError):
    pass


class CadKernelRejected(CadKernelError):
    pass


@dataclass(frozen=True)
class CadKernelArtifacts:
    step: bytes
    fcstd: bytes
    stl: bytes
    report: dict[str, Any]
    iges: bytes | None = None  # D4: optional exact-geometry IGES export
    # Ф3.1: per-face tessellation keyed by content-stable face id — what an
    # interactive 3D viewer raycasts against. Optional for the same reason
    # IGES is: a caller that only wants the solid must not break on it.
    topology: dict[str, Any] | None = None


_EXPECTED_FILES = {"model.step", "model.FCStd", "model.stl", "report.json"}
_OPTIONAL_FILES = {"model.iges", "topology.json"}
_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
_MAX_MEMBER_BYTES = 80 * 1024 * 1024

_BREP_ZLIB_CACHE_MAX = 16
_BREP_ZLIB_CACHE: OrderedDict[str, str] = OrderedDict()
_BREP_CACHE_LOCK = threading.Lock()


def _brep_cache_get(sha256_hex: str) -> str | None:
    with _BREP_CACHE_LOCK:
        val = _BREP_ZLIB_CACHE.get(sha256_hex)
        if val is not None:
            _BREP_ZLIB_CACHE.move_to_end(sha256_hex)
        return val


def _brep_cache_put(sha256_hex: str, b64_payload: str) -> None:
    with _BREP_CACHE_LOCK:
        _BREP_ZLIB_CACHE[sha256_hex] = b64_payload
        _BREP_ZLIB_CACHE.move_to_end(sha256_hex)
        while len(_BREP_ZLIB_CACHE) > _BREP_ZLIB_CACHE_MAX:
            _BREP_ZLIB_CACHE.popitem(last=False)


def _clear_brep_cache() -> None:
    with _BREP_CACHE_LOCK:
        _BREP_ZLIB_CACHE.clear()


async def _kernel_candidate_json(candidate: FeatureTreeCandidate) -> dict[str, Any]:
    """Serialize candidate for cad-kernel, resolving `brep_ref` from MinIO."""
    data = candidate.model_dump(mode="json")
    features = data.get("features")
    if not isinstance(features, list):
        return data

    from app.storage import download_file

    for feat in features:
        if not isinstance(feat, dict) or feat.get("kind") != "brep":
            continue
        params = feat.get("params")
        if not isinstance(params, dict):
            continue
        if params.get("brep_zlib_b64"):
            continue
        brep_ref = params.get("brep_ref")
        if not isinstance(brep_ref, dict) or not brep_ref.get("path"):
            raise CadKernelError("BREP недоступен: отсутствует brep_ref.path")

        path = str(brep_ref["path"])
        expected_sha = str(brep_ref.get("sha256") or "").strip().lower()

        cached = _brep_cache_get(expected_sha) if expected_sha else None
        if cached is not None:
            params["brep_zlib_b64"] = cached
            continue

        try:
            raw_brep = await asyncio.to_thread(download_file, path)
        except Exception as exc:  # noqa: BLE001
            raise CadKernelError(f"BREP недоступен: не удалось загрузить {path}: {exc}") from exc

        actual_sha = hashlib.sha256(raw_brep).hexdigest().lower()
        if expected_sha and actual_sha != expected_sha:
            raise CadKernelError(
                f"BREP недоступен: несовпадение sha256 для {path} "
                f"(ожидалось {expected_sha[:12]}, получено {actual_sha[:12]})"
            )

        b64_payload = base64.b64encode(zlib.compress(raw_brep, level=6)).decode("ascii")
        _brep_cache_put(actual_sha, b64_payload)
        params["brep_zlib_b64"] = b64_payload

    return data


def _error_tail(response: Any, limit: int = 600) -> str:
    """Хвост ответа ядра — то место трассировки, где названа причина."""
    try:
        text = response.text or ""
    except Exception:  # noqa: BLE001 — бинарный ответ тоже бывает
        return "(тело не читается)"
    text = " ".join(text.split())
    return text[-limit:] if text else "(пустое тело)"


def _decode_artifacts(content: bytes) -> CadKernelArtifacts:
    if len(content) > _MAX_ARCHIVE_BYTES:
        raise CadKernelError("cad-kernel вернул слишком большой пакет")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            names = {info.filename for info in members}
            if not _EXPECTED_FILES <= names or not names <= (_EXPECTED_FILES | _OPTIONAL_FILES):
                raise CadKernelError("cad-kernel вернул неполный пакет артефактов")
            for info in members:
                if info.file_size <= 0 or info.file_size > _MAX_MEMBER_BYTES:
                    raise CadKernelError(f"Некорректный размер {info.filename}")
            step = archive.read("model.step")
            fcstd = archive.read("model.FCStd")
            stl = archive.read("model.stl")
            report = json.loads(archive.read("report.json"))
            iges = archive.read("model.iges") if "model.iges" in names else None
            topology = (
                json.loads(archive.read("topology.json")) if "topology.json" in names else None
            )
    except (zipfile.BadZipFile, KeyError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise CadKernelError("cad-kernel вернул повреждённый пакет") from exc

    if b"ISO-10303-21" not in step[:256] or not fcstd.startswith(b"PK") or len(stl) < 84:
        raise CadKernelError("cad-kernel вернул артефакт с неверной сигнатурой")
    if not isinstance(report, dict):
        raise CadKernelError("cad-kernel вернул некорректный отчёт валидации")
    for item in report.get("feature_results") or []:
        if isinstance(item, dict) and isinstance(item.get("requested_params"), dict):
            item["requested_params"].pop("brep_zlib_b64", None)
    if topology is not None and not isinstance(topology, dict):
        raise CadKernelError("cad-kernel вернул некорректную топологию")
    try:
        valid_solid = bool(report.get("valid")) and int(report.get("solid_count") or 0) >= 1
    except (TypeError, ValueError) as exc:
        raise CadKernelError("cad-kernel вернул некорректный отчёт валидации") from exc
    if not valid_solid:
        raise CadKernelError("OpenCascade не подтвердил валидный solid")
    return CadKernelArtifacts(
        step=step,
        fcstd=fcstd,
        stl=stl,
        report=report,
        iges=iges,
        topology=topology,
    )


async def compile_candidate(
    candidate: FeatureTreeCandidate,
    *,
    confirm_assumptions: bool,
    metadata: dict[str, str | int | float | bool | None],
) -> CadKernelArtifacts:
    cand_json = await _kernel_candidate_json(candidate)
    payload = {
        "candidate": cand_json,
        "confirm_assumptions": confirm_assumptions,
        "metadata": metadata,
    }
    from app.core import metrics

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(150.0, connect=5.0)) as client:
            response = await client.post(
                f"{settings.cad_kernel_url.rstrip('/')}/compile", json=payload
            )
    except httpx.HTTPError as exc:
        metrics.cad_kernel_compile_total.labels(status="error").inc()
        detail = str(exc).strip() or type(exc).__name__
        raise CadKernelUnavailable(f"cad-kernel недоступен: {detail}") from exc
    if response.status_code != 200:
        metrics.cad_kernel_compile_total.labels(status="error").inc()
    if response.status_code == 409:
        raise CadKernelRejected("Нужно явно подтвердить допущения выбранной 3D-гипотезы")
    if response.status_code == 422:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise CadKernelRejected(str(detail or "CAD-ядро отклонило некорректную геометрию"))
    if response.status_code != 200:
        # С телом ответа. Без него «HTTP 500» не говорит НИЧЕГО: ядро пишет в
        # свой журнал только строку доступа, и причину падения приходилось
        # угадывать, сравнивая спеки соседних прогонов. Тело обрезается —
        # трассировка ядра длинная, а нужен её хвост.
        raise CadKernelUnavailable(
            f"cad-kernel вернул HTTP {response.status_code}: {_error_tail(response)}"
        )
    metrics.cad_kernel_compile_total.labels(status="ok").inc()
    return _decode_artifacts(response.content)


def candidate_compile_payload(
    candidate: FeatureTreeCandidate,
    *,
    confirm_assumptions: bool,
    metadata: dict[str, str | int | float | bool | None],
) -> dict[str, Any]:
    """Return the exact JSON boundary and its stable digest for audit/UI.

    ``httpx(..., json=payload)`` serializes this same object.  The digest uses a
    canonical representation so key ordering in a browser cannot change it.
    """
    payload = {
        "candidate": candidate.model_dump(mode="json"),
        "confirm_assumptions": confirm_assumptions,
        "metadata": metadata,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return {"payload": payload, "sha256": hashlib.sha256(canonical).hexdigest()}


async def project_candidate(
    candidate: FeatureTreeCandidate, *, views: tuple[str, ...] = ("front", "side")
) -> dict[str, Any] | None:
    """Orthographic views of a compiled candidate, as exact 2D primitives.

    Returns None when the kernel does not expose ``/project`` (older image), so
    a deployment mid-upgrade degrades to "no derived views" instead of failing
    the whole digitization.
    """
    cand_json = await _kernel_candidate_json(candidate)
    payload = {
        "candidate": cand_json,
        "views": list(views),
        "confirm_assumptions": True,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=5.0)) as client:
            response = await client.post(
                f"{settings.cad_kernel_url.rstrip('/')}/project", json=payload
            )
    except httpx.HTTPError as exc:
        detail = str(exc).strip() or type(exc).__name__
        raise CadKernelUnavailable(f"cad-kernel недоступен: {detail}") from exc
    if response.status_code == 404:
        return None
    if response.status_code == 422:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise CadKernelRejected(str(detail or "CAD-ядро отклонило проекцию"))
    if response.status_code != 200:
        # С телом ответа. Без него «HTTP 500» не говорит НИЧЕГО: ядро пишет в
        # свой журнал только строку доступа, и причину падения приходилось
        # угадывать, сравнивая спеки соседних прогонов. Тело обрезается —
        # трассировка ядра длинная, а нужен её хвост.
        raise CadKernelUnavailable(
            f"cad-kernel вернул HTTP {response.status_code}: {_error_tail(response)}"
        )
    return response.json().get("views")


async def draw_candidate_sheet(
    candidate: FeatureTreeCandidate,
    *,
    views: list[dict[str, Any]],
    scale: float = 1.0,
    hidden_lines: bool = True,
    dimensions: list[dict[str, Any]] | None = None,
    true_orientation: bool = False,
) -> dict[str, Any] | None:
    """Sheet views built by TechDraw, sections included.

    ``project_candidate`` returns raw orthographic projections; this returns
    what a drawing needs and those cannot express — above all a section view,
    which for a hollow turned part IS the main view. Returns None on a kernel
    without ``/drawing`` so a deployment mid-upgrade degrades to the older
    projections instead of failing the digitization.
    """
    cand_json = await _kernel_candidate_json(candidate)
    payload = {
        "candidate": cand_json,
        "views": views,
        "scale": scale,
        "hidden_lines": hidden_lines,
        "dimensions": dimensions or [],
        "confirm_assumptions": True,
    }
    if true_orientation:
        # Старое ядро поле не знает (extra=forbid) — только по запросу.
        payload["true_orientation"] = True
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0)) as client:
            response = await client.post(
                f"{settings.cad_kernel_url.rstrip('/')}/drawing", json=payload
            )
    except httpx.HTTPError as exc:
        raise CadKernelUnavailable(f"cad-kernel недоступен: {exc}") from exc
    if response.status_code == 404:
        return None
    if response.status_code == 422:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise CadKernelRejected(str(detail or "CAD-ядро отклонило построение листа"))
    if response.status_code != 200:
        # С телом ответа. Без него «HTTP 500» не говорит НИЧЕГО: ядро пишет в
        # свой журнал только строку доступа, и причину падения приходилось
        # угадывать, сравнивая спеки соседних прогонов. Тело обрезается —
        # трассировка ядра длинная, а нужен её хвост.
        raise CadKernelUnavailable(
            f"cad-kernel вернул HTTP {response.status_code}: {_error_tail(response)}"
        )
    return response.json()


async def compare_step_iou(
    truth_step: bytes,
    pred_step: bytes,
    *,
    timeout_s: float = 240.0,
) -> dict[str, Any]:
    """Compare two STEP solids in cad-kernel by aligned volumetric 3D IoU."""
    payload = {
        "truth_step_b64": base64.b64encode(truth_step).decode("ascii"),
        "pred_step_b64": base64.b64encode(pred_step).decode("ascii"),
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=5.0)) as client:
            response = await client.post(
                f"{settings.cad_kernel_url.rstrip('/')}/compare-step-iou", json=payload
            )
    except httpx.HTTPError as exc:
        detail = str(exc).strip() or type(exc).__name__
        raise CadKernelUnavailable(f"cad-kernel недоступен: {detail}") from exc
    if 400 <= response.status_code < 500:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise CadKernelError(
            str(detail or f"cad-kernel отклонил сравнение STEP ({response.status_code})")
        )
    if response.status_code != 200:
        raise CadKernelUnavailable(
            f"cad-kernel вернул HTTP {response.status_code}: {_error_tail(response)}"
        )
    data = response.json()
    if not isinstance(data, dict):
        raise CadKernelError("cad-kernel вернул некорректный ответ сравнения STEP")
    return data


async def step_to_brep_candidate(
    step_bytes: bytes,
    *,
    scale_xyz: tuple[float, float, float] = (1.0, 1.0, 1.0),
    label: str = "step_candidate",
    timeout_s: float = 120.0,
) -> tuple[FeatureTreeCandidate, dict[str, Any]]:
    """Convert raw STEP bytes (with optional scale) into a ``FeatureTreeCandidate(kind='brep')``."""
    from app.ai.cad_ir.feature_tree import Feature3D

    payload = {
        "step_b64": base64.b64encode(step_bytes).decode("ascii"),
        "scale_xyz": [float(v) for v in scale_xyz],
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(timeout_s, connect=5.0)) as client:
            response = await client.post(
                f"{settings.cad_kernel_url.rstrip('/')}/step-to-brep", json=payload
            )
    except httpx.HTTPError as exc:
        detail = str(exc).strip() or type(exc).__name__
        raise CadKernelUnavailable(f"cad-kernel недоступен: {detail}") from exc
    if 400 <= response.status_code < 500:
        try:
            detail = response.json().get("detail")
        except ValueError:
            detail = None
        raise CadKernelError(
            str(detail or f"cad-kernel отклонил импорт STEP ({response.status_code})")
        )
    if response.status_code != 200:
        raise CadKernelUnavailable(
            f"cad-kernel вернул HTTP {response.status_code}: {_error_tail(response)}"
        )
    data = response.json()
    if not isinstance(data, dict) or not data.get("brep_zlib_b64"):
        raise CadKernelError("cad-kernel вернул некорректный ответ /step-to-brep")

    cand = FeatureTreeCandidate(
        label=label,
        score=0.95,
        features=[
            Feature3D(
                kind="brep",
                params={
                    "brep_zlib_b64": data["brep_zlib_b64"],
                    "brep_ref": {"sha256": str(data.get("brep_sha256") or "")},
                },
            )
        ],
    )
    return cand, data
