"""End-to-end native FreeCAD Part Python reconstruction pipeline (`cad_native`)."""

from __future__ import annotations

import asyncio
import base64
import math
import re
import time
from typing import Any

import structlog

from app.ai.cad_api_constructor import pipeline as _api
from app.ai.cad_api_constructor.builder import extract_python_code
from app.ai.cad_api_constructor.inspection import (
    evaluate_brep_dimension_coverage,
    evaluate_unified_kernel_coverage,
    is_z_rotational_part,
    render_model_inspection_panel,
    render_orthographic_audit_panel,
)
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate, ParamProvenance
from app.ai.cad_native.prompts import (
    NATIVE_API_GUIDE,
    NATIVE_AUDIT_PROMPT,
    NATIVE_REPAIR_PROMPT,
    NATIVE_SYNTHESIS_PROMPT,
)
from app.ai.cad_native.runner_client import (
    NativeRunnerUnavailable,
    NativeRunResult,
    execute_freecad_script,
)
from app.ai.cad_views.labels import parse_label

logger = structlog.get_logger(__name__)


def _extract_refusal(raw_reply: str) -> str | None:
    text = (raw_reply or "").strip()
    if not text:
        return None
    if extract_python_code(text).strip():
        return None
    m = re.match(r"(?is)^\s*REFUSE\s*:\s*(.+)$", text)
    if m:
        return m.group(1).strip()[:400]
    return None


_PMI_THREAD_RE = re.compile(
    r"^[MМ]\s*(\d+(?:[.,]\d+)?)(?:\s*[xх×]\s*(\d+(?:[.,]\d+)?))?",
    re.IGNORECASE,
)


def _pos_float(raw: Any, *, maximum: float) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if not math.isfinite(val) or not (0.0 < val <= maximum):
        return None
    return round(val, 4)


def _normalize_pmi_threads(pmi: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Validate and deduplicate structured ``PMI['threads']`` entries."""
    raw_list = (pmi or {}).get("threads") or []
    if not isinstance(raw_list, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, float, float, bool]] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        spec = str(item.get("spec") or "").strip()
        if len(spec) < 2:
            continue
        if len(spec) > 40:
            spec = spec[:40].strip()
        m = _PMI_THREAD_RE.match(spec)
        diam = _pos_float(item.get("diameter_mm"), maximum=10_000.0)
        if diam is None and m:
            try:
                parsed_d = float(m.group(1).replace(",", "."))
            except ValueError:
                parsed_d = 0.0
            if 0.0 < parsed_d <= 10_000.0:
                diam = round(parsed_d, 4)
        if diam is None:
            continue

        pitch = _pos_float(item.get("pitch_mm"), maximum=100.0)
        if pitch is None and m and m.group(2):
            try:
                parsed_p = float(m.group(2).replace(",", "."))
            except ValueError:
                parsed_p = 0.0
            if 0.0 < parsed_p <= 100.0:
                pitch = round(parsed_p, 4)

        length = _pos_float(item.get("length_mm"), maximum=100_000.0)
        raw_start = item.get("axial_start_mm")
        axial_start: float | None = None
        if not isinstance(raw_start, bool) and isinstance(raw_start, (int, float)):
            val_s = float(raw_start)
            if math.isfinite(val_s) and 0.0 <= val_s <= 100_000.0:
                axial_start = round(val_s, 4)

        internal = bool(item.get("internal"))
        raw_cnt = item.get("count")
        cnt = 1
        if raw_cnt is not None and not isinstance(raw_cnt, bool):
            try:
                cnt = max(1, int(raw_cnt))
            except (TypeError, ValueError):
                cnt = 1

        dedup_key = (spec, round(diam, 3), round(axial_start or 0.0, 2), internal)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        out.append(
            {
                "spec": spec,
                "diameter_mm": diam,
                "pitch_mm": pitch,
                "length_mm": length,
                "axial_start_mm": axial_start,
                "internal": internal,
                "count": cnt,
            }
        )
    return out


def _build_brep_candidate(
    run_res: NativeRunResult,
    part_info: dict[str, Any],
    pmi: dict[str, Any] | None = None,
    *,
    code: str = "",
    step_records: list[Any] | None = None,
) -> FeatureTreeCandidate:
    from app.ai.cad_native.steps import (
        BrepStepRecord,
        make_brep_step_features,
        parse_native_script_steps,
    )

    name = str(part_info.get("name") or "Деталь").strip() or "Деталь"
    assumptions = [str(a).strip() for a in (part_info.get("assumptions") or []) if str(a).strip()]
    params: dict[str, Any] = {
        "brep_zlib_b64": run_res.brep_zlib_b64,
        "brep_ref": {"sha256": run_res.brep_sha256},
        "measurements": run_res.measurements,
    }
    brep_prov: dict[str, ParamProvenance] = {
        "brep_ref": ParamProvenance(origin="measured", detail="B-Rep из cad-freecad-runner"),
        "measurements": ParamProvenance(origin="measured", detail="измерения OpenCascade"),
    }
    if assumptions:
        brep_prov["assumed_dimension"] = ParamProvenance(
            origin="guessed",
            detail="; ".join(assumptions)[:240],
        )
    features: list[Feature3D] = [
        Feature3D(
            kind="brep",
            body_index=0,
            source_entity_ids=[],
            params=params,
            param_provenance=brep_prov,
            confidence=0.95,
        )
    ]
    if step_records:
        features.extend(make_brep_step_features(list(step_records), body_index=0))
    elif code.strip():
        parsed_steps = parse_native_script_steps(code)
        total_vol = (run_res.measurements or {}).get("volume_mm3")
        total_vol_f = float(total_vol) if isinstance(total_vol, (int, float)) else None
        built_records = [
            BrepStepRecord(
                step_index=idx,
                step_name=step_name,
                code_fragment=frag,
                volume_after_mm3=(total_vol_f if idx == len(parsed_steps) - 1 else None),
                volume_delta_mm3=(total_vol_f if len(parsed_steps) == 1 else None),
            )
            for idx, (step_name, frag) in enumerate(parsed_steps)
        ]
        features.extend(make_brep_step_features(built_records, body_index=0))
    for th in _normalize_pmi_threads(pmi):
        kernel_thread_params: dict[str, Any] = {
            "spec": th["spec"],
            "diameter_mm": th["diameter_mm"],
            "internal": th["internal"],
        }
        if th["pitch_mm"] is not None:
            kernel_thread_params["pitch_mm"] = th["pitch_mm"]
        if th["length_mm"] is not None:
            kernel_thread_params["length_mm"] = th["length_mm"]
        if th["axial_start_mm"] is not None:
            kernel_thread_params["axial_start_mm"] = th["axial_start_mm"]
        features.append(
            Feature3D(
                kind="thread",
                body_index=0,
                source_entity_ids=[],
                params=kernel_thread_params,
                param_provenance={
                    k: ParamProvenance(origin="measured", detail="резьба из PMI чертежа")
                    for k in kernel_thread_params
                },
                confidence=0.95,
            )
        )
    return FeatureTreeCandidate(
        features=features,
        score=0.92,
        label=f"{name} (FreeCAD Python)"[:500],
        missing_data=list(assumptions),
    )


def _summarize_native_brep(
    measurements: dict[str, Any],
    kernel_report: dict[str, Any],
    pmi: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bbox = measurements.get("bbox") or {}
    if bbox and all(k in bbox for k in ("x", "y", "z")):
        bounds = [
            round(float(bbox["x"]), 2),
            round(float(bbox["y"]), 2),
            round(float(bbox["z"]), 2),
        ]
    else:
        k_bounds = kernel_report.get("bounds_mm") or [0.0, 0.0, 0.0]
        bounds = [round(float(v), 2) for v in k_bounds[:3]]

    volume = round(
        float(measurements.get("volume_mm3") or kernel_report.get("volume_mm3") or 0.0), 1
    )
    cyl_diams = sorted(
        {round(float(d), 2) for d in (measurements.get("cylinder_diameters_mm") or [])}
    )
    inner_diams = sorted(
        {round(float(d), 2) for d in (measurements.get("inner_cylinder_diameters_mm") or [])}
    )
    threads: list[str] = []
    for th in _normalize_pmi_threads(pmi):
        if th["spec"] not in threads:
            threads.append(th["spec"])
    for kt in kernel_report.get("cosmetic_threads") or []:
        if isinstance(kt, dict) and kt.get("spec"):
            sp = str(kt["spec"]).strip()
            if sp and sp not in threads:
                threads.append(sp)
    if not threads and isinstance(pmi, dict):
        for item in pmi.get("tolerances") or []:
            if isinstance(item, dict) and str(item.get("target") or "").upper().startswith("M"):
                sp = str(item["target"]).strip()
                if sp and sp not in threads:
                    threads.append(sp)

    return {
        "bounds_mm": bounds,
        "volume_mm3": volume,
        "body_count": int(kernel_report.get("solid_count") or 1),
        "has_bore": bool(inner_diams),
        "diameters_mm": cyl_diams,
        "inner_diameters_mm": inner_diams,
        "faces": int(measurements.get("faces") or kernel_report.get("face_count") or 0),
        "threads": threads,
    }


def _extra_dims_from_measurements(measurements: dict[str, Any]) -> dict[str, list[float]]:
    diams = [float(d) for d in (measurements.get("cylinder_diameters_mm") or []) if d]
    linear: list[float] = []
    bbox = measurements.get("bbox") or {}
    for axis in ("x", "y", "z"):
        val = bbox.get(axis)
        if isinstance(val, (int, float)) and val > 0:
            linear.append(round(float(val), 2))
    planes = measurements.get("planar_levels_mm") or {}
    for axis in ("x", "y", "z"):
        levels = sorted(float(v) for v in (planes.get(axis) or []))
        if len(levels) < 2:
            continue
        for i in range(len(levels) - 1):
            span = round(levels[i + 1] - levels[i], 2)
            if span > 0.05:
                linear.append(span)
        for i in range(1, len(levels)):
            from_start = round(levels[i] - levels[0], 2)
            if from_start > 0.05:
                linear.append(from_start)
        for i in range(len(levels) - 1):
            from_end = round(levels[-1] - levels[i], 2)
            if from_end > 0.05:
                linear.append(from_end)
    return {
        "diameters_mm": sorted(set(diams)),
        "linear_mm": sorted(set(linear)),
    }


def _build_compat_spec(
    part_info: dict[str, Any],
    pmi: dict[str, Any],
    measurements: dict[str, Any],
    *,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    name = str(part_info.get("name") or "Деталь").strip() or "Деталь"
    tb: dict[str, Any] = {"name": name}
    for k in ("designation", "material", "scale", "mass_kg", "sheet_format"):
        if part_info.get(k) is not None:
            tb[k] = part_info[k]
    bbox = measurements.get("bbox") or {}
    pmi_data = dict(pmi or {})

    annotations: list[dict[str, Any]] = []
    if pmi_data.get("default_roughness"):
        raw_def_rough = str(pmi_data["default_roughness"])
        annotations.append(
            {
                "kind": "roughness",
                "text": (
                    f"Ra {raw_def_rough} (✓)"
                    if not raw_def_rough.lower().startswith(("ra", "rz"))
                    else raw_def_rough
                ),
                "value": raw_def_rough,
            }
        )
    for r_item in pmi_data.get("roughness") or []:
        if not isinstance(r_item, dict):
            continue
        val = str(r_item.get("value") or "").strip()
        tgt = str(r_item.get("target") or "").strip()
        if val:
            annotations.append(
                {
                    "kind": "roughness",
                    "text": f"{val} ({tgt})" if tgt else val,
                    "value": val,
                }
            )
    for d_item in pmi_data.get("datums") or []:
        if not isinstance(d_item, dict):
            continue
        sym = str(d_item.get("symbol") or "").strip()
        if sym:
            annotations.append({"kind": "datum", "text": sym, "symbol": sym})
    for g_item in pmi_data.get("gdt") or []:
        if not isinstance(g_item, dict):
            continue
        txt = str(g_item.get("text") or "").strip()
        if txt:
            annotations.append(
                {
                    "kind": "tolerance",
                    "text": txt,
                    "symbol": g_item.get("symbol"),
                    "value": g_item.get("value"),
                    "datum_refs": [g_item["datum"]] if g_item.get("datum") else [],
                }
            )
    for h_item in pmi_data.get("hardness") or []:
        if not isinstance(h_item, dict):
            continue
        txt = str(h_item.get("text") or "").strip()
        if txt:
            annotations.append({"kind": "hardness", "text": txt})

    seen_dims: set[tuple[str, float, str]] = set()
    dimensions: list[dict[str, Any]] = []
    tolerances = pmi_data.get("tolerances") or []
    for raw_label in (coverage or {}).get("explained") or []:
        lbl = parse_label(str(raw_label))
        if lbl.kind not in (
            "diameter",
            "thread",
            "linear",
            "radius",
            "chamfer",
            "pcd",
            "thickness",
            "square",
        ):
            continue
        if not isinstance(lbl.value, (int, float)) or lbl.value <= 0:
            continue
        dedup_key = (lbl.kind, round(float(lbl.value), 2), lbl.text)
        if dedup_key in seen_dims:
            continue
        seen_dims.add(dedup_key)

        fit = lbl.fit
        label_text = lbl.text
        if fit is None and lbl.kind in ("diameter", "linear"):
            for t_item in tolerances:
                if not isinstance(t_item, dict):
                    continue
                nom = t_item.get("nominal_mm")
                tol_str = str(t_item.get("tolerance") or "").strip()
                if (
                    isinstance(nom, (int, float))
                    and tol_str
                    and abs(float(nom) - float(lbl.value)) <= 0.05
                ):
                    fit = tol_str
                    if tol_str not in label_text:
                        label_text = (
                            f"{label_text}{tol_str}"
                            if tol_str[0].isalpha()
                            else f"{label_text} {tol_str}"
                        )
                    break

        dimensions.append(
            {
                "label": label_text,
                "kind": lbl.kind,
                "value_mm": round(float(lbl.value), 3),
                "fit": fit,
                "count": lbl.count,
                "depth_mm": lbl.depth,
                "pitch_mm": lbl.pitch,
            }
        )

    norm_threads = _normalize_pmi_threads(pmi_data)
    for th in norm_threads:
        cnt = int(th.get("count") or 1)
        spec_str = str(th["spec"])
        internal = bool(th.get("internal"))
        label = f"{cnt} отв. {spec_str}" if cnt > 1 and internal else spec_str
        spec_norm = spec_str.upper().replace("М", "M").replace(",", ".").replace(" ", "")
        already_present = any(
            d.get("kind") == "thread"
            and abs(float(d.get("value_mm") or 0.0) - float(th["diameter_mm"])) <= 0.05
            and spec_norm
            in str(d.get("label") or "")
            .upper()
            .replace("М", "M")
            .replace(",", ".")
            .replace(" ", "")
            for d in dimensions
        )
        if not already_present:
            dimensions.append(
                {
                    "label": label,
                    "kind": "thread",
                    "value_mm": round(float(th["diameter_mm"]), 3),
                    "fit": None,
                    "count": cnt,
                    "depth_mm": th.get("length_mm"),
                    "pitch_mm": th.get("pitch_mm"),
                }
            )

    spec: dict[str, Any] = {
        "schema_version": 1,
        "part": name,
        "title_block": tb,
        "part_info": dict(part_info),
        "pmi": pmi_data,
        "threads": norm_threads,
        "engine": "cad_native",
        "bounds_mm": [
            float(bbox.get("x") or 0.0),
            float(bbox.get("y") or 0.0),
            float(bbox.get("z") or 0.0),
        ],
        "views": [
            {"kind": "front", "view_id": "cad-native-front", "relation": "primary"},
            {"kind": "top", "view_id": "cad-native-top"},
            {"kind": "side", "view_id": "cad-native-side"},
        ],
        "dimensions": dimensions,
        "annotations": annotations,
        "notes": list(pmi_data.get("technical_requirements") or []),
        "unresolved": [],
    }
    if pmi_data.get("technical_requirements"):
        spec["technical_requirements"] = list(pmi_data["technical_requirements"])
    if pmi_data.get("default_roughness"):
        spec["default_roughness"] = str(pmi_data["default_roughness"])
    return spec


async def run_cad_native_pipeline(
    gray: Any,
    *,
    router: Any | None = None,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    record: Any | None = None,
    enable_visual_audit: bool = True,
    budget_s: float = 1800.0,
    precomputed_reading: _api.SheetReading | None = None,
) -> _api.CadApiPipelineResult:
    """Run the native FreeCAD Part Python 3D reconstruction pipeline on a raster sheet."""
    from app.services.cad_kernel import (
        CadKernelError,
        CadKernelUnavailable,
        compile_candidate,
        project_candidate,
    )

    deadline = time.monotonic() + max(90.0, float(budget_s))

    if router is None:
        from app.ai.router import ai_router

        router = ai_router

    vlm_model_name = _api._resolve_cad_vlm_model()

    async def _log(
        stage: str, status: str, msg: str, details: dict[str, Any] | None = None
    ) -> None:
        if record is not None:
            await record(stage, status, msg, details or {})

    # Stage 1: Shared high-res drawing reading (rotated vertical dims + zones)
    if precomputed_reading is not None:
        reading = precomputed_reading
        notes = list(reading.notes)
        notes.append("повторно использованы прочитанные зоны Stage 1")
        await _log(
            "cad_native.read",
            "completed",
            "Повторно использованы прочитанные зоны Stage 1",
            {"reused": True},
        )
    else:
        reading = await _api.read_drawing_sheet(
            gray,
            router=router,
            confidential=confidential,
            seed_passport=seed_passport,
            record=record,
            stage_prefix="cad_native",
            vlm_model_name=vlm_model_name,
        )
        notes = list(reading.notes)
    arr = reading.arr
    merged_notes = reading.merged_notes
    extracted_labels = reading.extracted_labels
    detected_regions = reading.detected_regions
    overview_b64 = reading.overview_b64

    if reading.is_scheme:
        return _api.CadApiPipelineResult(
            ok=False,
            refused=True,
            reason="Лист является 2D-схемой; построение 3D-тела неприменимо",
            sheet_kind="scheme",
            build_status="refused",
            labels=extracted_labels,
            label_registry=reading.label_registry.to_dict(),
            notes=notes,
        )

    # Stage 2: Native FreeCAD Part Python synthesis
    synth_prompt = NATIVE_SYNTHESIS_PROMPT.format(
        digitization_hint=_api._digitization_type_hint(digitization_type),
        api_guide=NATIVE_API_GUIDE,
        zone_notes=merged_notes or "(выписка зон пуста — читай размеры напрямую с обзорного листа)",
    )
    await _log(
        "cad_native.synth",
        "started",
        "Синтез нативного скрипта FreeCAD Part Python",
    )
    turns = 1
    use_thinking = _api._cad_thinking_enabled()
    model_profile = _api._resolve_cad_model_profile(router)
    synth_images: str | list[str] = (
        [overview_b64, *reading.zone_b64s[:3]] if reading.zone_b64s else overview_b64
    )
    synth_meta: dict[str, Any] = {}
    raw_reply = await _api._ask_vlm_free(
        synth_prompt,
        synth_images,
        router=router,
        confidential=confidential,
        max_tokens=28672 if use_thinking else 8192,
        temperature=0.1,
        timeout_s=300.0,
        thinking=use_thinking,
        expect_code=True,
        meta_out=synth_meta,
    )
    refusal = _extract_refusal(raw_reply)
    if refusal:
        await _log("cad_native.synth", "completed", f"Честный отказ модели: {refusal}")
        return _api.CadApiPipelineResult(
            ok=False,
            refused=True,
            reason=refusal,
            build_status="refused",
            labels=extracted_labels,
            label_registry=reading.label_registry.to_dict(),
            notes=notes,
            regions=detected_regions,
            turns=turns,
        )

    code = extract_python_code(raw_reply)
    await _log(
        "cad_native.synth",
        "completed" if bool(code.strip()) else "warning",
        "Скрипт FreeCAD Part Python сгенерирован"
        if code.strip()
        else "Модель вернула пустой ответ без кода",
        {
            "code_chars": len(code),
            "_model_output": {
                "kind": "cad_native.synth",
                "model": vlm_model_name,
                "prompt": synth_prompt,
                "answer": raw_reply,
                "thinking": synth_meta.get("thinking", ""),
                "parsed": bool(code.strip()),
            },
        },
    )

    # Stage 3: Execute in sandbox + compile on cad-kernel (up to 4 repair turns)
    run_res: NativeRunResult | None = None
    artifacts: Any = None
    candidate: FeatureTreeCandidate | None = None
    part_info: dict[str, Any] = {}
    pmi: dict[str, Any] = {}
    last_error = ""
    error_history: list[str] = []
    unavail_retries = 0

    for attempt in range(5):
        remaining_s = deadline - time.monotonic()
        try:
            if not code.strip():
                raise ValueError(
                    "пустой ответ модели (вероятно, лимит токенов ушёл на рассуждение)"
                )
            res = await execute_freecad_script(code, timeout_s=90.0)
            if not res.ok:
                raise ValueError(res.error or "Ошибка выполнения скрипта FreeCAD")
            cur_part = dict(res.part_meta or {})
            cur_pmi = dict(res.pmi_meta or {})
            cur_cand = _build_brep_candidate(res, cur_part, cur_pmi, code=code)
            cur_art = await compile_candidate(
                cur_cand,
                confirm_assumptions=True,
                metadata={"source": "cad_native"},
            )
            run_res = res
            candidate = cur_cand
            artifacts = cur_art
            part_info = cur_part
            pmi = cur_pmi
            last_error = ""
            break
        except (NativeRunnerUnavailable, CadKernelUnavailable) as unavail_exc:
            last_error = str(unavail_exc)
            logger.warning(
                "cad_native_service_unavailable",
                attempt=attempt + 1,
                error=last_error[:240],
                remaining_s=round(remaining_s, 1),
            )
            unavail_retries += 1
            if unavail_retries <= 1 and remaining_s >= 75.0:
                await asyncio.sleep(2.0)
                continue
            run_res = None
            artifacts = None
            candidate = None
            break
        except (CadKernelError, ValueError, TypeError) as exc:
            last_error = str(exc)
            error_history.append(f"Попытка {attempt + 1}: {last_error[:240]}")
            logger.info(
                "cad_native_compile_attempt_failed",
                attempt=attempt + 1,
                error=last_error[:240],
            )
            if attempt < 4 and (deadline - time.monotonic()) >= 110.0:
                turns += 1
                await _log(
                    "cad_native.repair",
                    "started",
                    f"Автоисправление FreeCAD-скрипта (попытка {attempt + 1}): {last_error[:140]}",
                )
                prev_err_block = (
                    "\nИСТОРИЯ ПРЕДЫДУЩИХ НЕУДАЧ (НЕ ПОВТОРЯЙ ТЕ ЖЕ ОШИБКИ):\n"
                    + "\n".join(f"- {e}" for e in error_history[:-1])
                    + "\n"
                    if len(error_history) > 1
                    else ""
                )
                repair_prompt = NATIVE_REPAIR_PROMPT.format(
                    error=last_error[:800],
                    prev_errors=prev_err_block,
                    zone_notes=merged_notes or "(выписка зон пуста)",
                    code=code[:10000],
                    api_guide=NATIVE_API_GUIDE,
                )
                repair_temp = min(0.45, 0.15 + 0.1 * attempt)
                repair_max_tokens = 20480 if use_thinking else 8192
                repair_meta: dict[str, Any] = {}
                repaired_reply = await _api._ask_vlm_free(
                    repair_prompt,
                    overview_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=repair_max_tokens,
                    temperature=repair_temp,
                    timeout_s=240.0,
                    thinking=use_thinking,
                    thinking_level="low"
                    if (use_thinking and model_profile.supports_low_effort)
                    else None,
                    expect_code=True,
                    meta_out=repair_meta,
                )
                repaired_code = extract_python_code(repaired_reply)
                await _log(
                    "cad_native.repair",
                    "completed" if bool(repaired_code.strip()) else "warning",
                    f"Автоисправление FreeCAD-скрипта (попытка {attempt + 1}) завершено",
                    {
                        "code_chars": len(repaired_code),
                        "_model_output": {
                            "kind": "cad_native.repair",
                            "model": vlm_model_name,
                            "prompt": repair_prompt,
                            "answer": repaired_reply,
                            "thinking": repair_meta.get("thinking", ""),
                            "parsed": bool(repaired_code.strip()),
                        },
                    },
                )
                if repaired_code:
                    code = repaired_code
            else:
                run_res = None
                artifacts = None
                candidate = None
                break

    if artifacts is None or candidate is None or run_res is None:
        await _log(
            "cad_native.compile",
            "failed",
            f"FreeCAD Python не собрал валидное тело: {last_error[:240]}",
        )
        return _api.CadApiPipelineResult(
            ok=False,
            reason=f"FreeCAD Python (нативный): {last_error[:300] or 'не удалось собрать 3D-модель'}",
            build_status="blocked",
            labels=extracted_labels,
            label_registry=reading.label_registry.to_dict(),
            code=code,
            notes=notes,
            regions=detected_regions,
            turns=turns,
        )

    kernel_report = artifacts.report or {}
    brep_summary = _summarize_native_brep(run_res.measurements, kernel_report, pmi)
    coverage = evaluate_brep_dimension_coverage(
        extracted_labels,
        candidate,
        kernel_report,
        extra_dims=_extra_dims_from_measurements(run_res.measurements),
    )
    kernel_only_cov = evaluate_unified_kernel_coverage(extracted_labels, kernel_report)
    coverage = {**coverage, "kernel_only": kernel_only_cov}
    projected_views = None
    overlay_png: bytes | None = None
    model_panel_png: bytes | None = None
    is_rot = is_z_rotational_part(candidate, brep_summary, part_info)
    try:
        projected_views = await project_candidate(
            candidate, views=("front", "top", "side", "ortho_xz", "ortho_xy", "ortho_yz")
        )
        stl_bytes = getattr(artifacts, "stl", None)
        model_panel_png = render_model_inspection_panel(
            projected_views, brep_summary, stl_bytes=stl_bytes, is_z_rotational=is_rot
        )
        overlay_png = render_orthographic_audit_panel(
            arr, projected_views, brep_summary, stl_bytes=stl_bytes, is_z_rotational=is_rot
        )
    except Exception as proj_exc:  # noqa: BLE001
        logger.warning("cad_native_project_failed", error=str(proj_exc)[:200])

    def _score_state(
        b_sum: dict[str, Any],
        cov: dict[str, Any],
        k_rep: dict[str, Any],
        p_info: dict[str, Any],
    ) -> tuple[list[str], tuple[int, int, float, int]]:
        hard = _api.compute_hard_discrepancies(
            b_sum,
            cov,
            extracted_labels=extracted_labels,
            part_info=p_info,
            merged_notes=merged_notes,
            incomplete_reading=reading.incomplete_reading,
        )
        score = (
            -_api._envelope_penalty(hard),
            -len(hard),
            round(float(cov.get("share") or 0.0), 3),
            -len(k_rep.get("warnings") or []),
        )
        return hard, score

    best_hard, best_score = _score_state(brep_summary, coverage, kernel_report, part_info)
    unresolved_audit_issues: list[str] = []

    # Stage 4: Closed-loop visual 3D + orthographic self-audit (always run at least Round 1!)
    if enable_visual_audit and overlay_png and (deadline - time.monotonic()) < 120.0:
        notes.append(
            "визуальная сверка пропущена по бюджету времени — сохранена валидная 3D-сборка"
        )
    elif enable_visual_audit and overlay_png:
        for audit_round in range(1, 4):
            if audit_round > 1 and (deadline - time.monotonic()) < 120.0:
                break
            try:
                turns += 1
                await _log(
                    "cad_native.audit",
                    "started",
                    f"Визуальная сверка проекций FreeCAD (раунд {audit_round})",
                    {
                        "round": audit_round,
                        "bounds_mm": brep_summary["bounds_mm"],
                        "coverage_share": coverage.get("share"),
                    },
                )
                audit_images: str | list[str] = (
                    [overview_b64, base64.b64encode(model_panel_png).decode("ascii")]
                    if model_panel_png
                    else base64.b64encode(overlay_png).decode("ascii")
                )
                cov_found = len(coverage.get("explained") or [])
                cov_miss = coverage.get("missing") or []
                critical_best = [d for d in best_hard if "КРИТИЧНО" in d]
                envelope_warning = "\n".join(best_hard)
                if critical_best:
                    envelope_warning += (
                        "\n- ЗАПРЕЩЕНО отвечать VERIFIED: обнаружены критические расхождения выше! "
                        "ОБЯЗАТЕЛЬНО выдай ПОЛНЫЙ исправленный Python-скрипт в блоке ```python ... ```."
                    )
                audit_prompt = NATIVE_AUDIT_PROMPT.format(
                    bounds=" × ".join(f"{v:g}" for v in brep_summary["bounds_mm"]) + " мм",
                    volume=brep_summary["volume_mm3"],
                    faces=brep_summary.get("faces") or 0,
                    cyl_diams=", ".join(f"Ø{d:g}" for d in brep_summary["diameters_mm"][:20])
                    or "нет",
                    inner_diams=", ".join(
                        f"Ø{d:g}" for d in (brep_summary.get("inner_diameters_mm") or [])[:16]
                    )
                    or "нет",
                    cov_summary=f"{cov_found} из {cov_found + len(cov_miss)}",
                    missing=", ".join(cov_miss[:16]) or "нет",
                    envelope_warning=envelope_warning,
                    code=code[:12000],
                )
                audit_meta: dict[str, Any] = {}
                audit_reply = await _api._ask_vlm_free(
                    audit_prompt,
                    audit_images,
                    router=router,
                    confidential=confidential,
                    max_tokens=28672 if use_thinking else 8192,
                    temperature=0.1,
                    timeout_s=240.0,
                    thinking=use_thinking,
                    expect_code=True,
                    meta_out=audit_meta,
                )
                await _log(
                    "cad_native.audit",
                    "completed",
                    f"Сверка проекций FreeCAD (раунд {audit_round}) завершена",
                    {
                        "round": audit_round,
                        "_model_output": {
                            "kind": "cad_native.audit",
                            "model": vlm_model_name,
                            "prompt": audit_prompt,
                            "answer": audit_reply,
                            "thinking": audit_meta.get("thinking", ""),
                            "parsed": bool(audit_reply.strip()),
                        },
                    },
                )
                if _api._is_verified_audit_reply(audit_reply) and not critical_best:
                    notes.append("визуальная сверка проекций FreeCAD (нативный): без правок кода")
                    break

                rev_code = extract_python_code(audit_reply)
                if not rev_code or rev_code == code:
                    for item in _api.parse_audit_discrepancies(audit_reply):
                        unresolved_audit_issues.append(
                            f"Аудит проекций ({item['view']}): {item['detail']}"
                        )
                    break

                rev_run = await execute_freecad_script(rev_code, timeout_s=90.0)
                if not rev_run.ok:
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) отклонена песочницей — сохранена лучшая сборка"
                    )
                    continue

                rev_part = dict(rev_run.part_meta or part_info)
                rev_pmi = dict(rev_run.pmi_meta or pmi)
                rev_cand = _build_brep_candidate(rev_run, rev_part, rev_pmi, code=rev_code)
                try:
                    rev_art = await compile_candidate(
                        rev_cand,
                        confirm_assumptions=True,
                        metadata={"source": "cad_native"},
                    )
                except Exception as rev_exc:  # noqa: BLE001
                    logger.info("cad_native_audit_revision_rejected", error=str(rev_exc)[:180])
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) отклонена ядром — сохранена лучшая сборка"
                    )
                    continue

                rev_rep = rev_art.report or {}
                rev_sum = _summarize_native_brep(rev_run.measurements, rev_rep, rev_pmi)
                rev_cov = evaluate_brep_dimension_coverage(
                    extracted_labels,
                    rev_cand,
                    rev_rep,
                    extra_dims=_extra_dims_from_measurements(rev_run.measurements),
                )
                rev_hard, rev_score = _score_state(rev_sum, rev_cov, rev_rep, rev_part)

                rev_critical = [d for d in rev_hard if "КРИТИЧНО" in d]
                old_solids = int(brep_summary.get("body_count") or 1)
                rev_solids = int(rev_sum.get("body_count") or 1)
                no_crit_reg = (
                    _api._envelope_penalty(rev_hard) <= _api._envelope_penalty(best_hard)
                    and len(rev_critical) <= len(critical_best)
                    and rev_solids <= max(1, old_solids)
                )
                cov_ok = rev_score[2] >= (best_score[2] - 0.08)

                if rev_score >= best_score or (no_crit_reg and cov_ok):
                    old_cov_share = best_score[2]
                    run_res = rev_run
                    candidate = rev_cand
                    artifacts = rev_art
                    kernel_report = rev_rep
                    part_info = rev_part
                    pmi = rev_pmi
                    brep_summary = rev_sum
                    coverage = {
                        **rev_cov,
                        "kernel_only": evaluate_unified_kernel_coverage(extracted_labels, rev_rep),
                    }
                    code = rev_code
                    best_hard = rev_hard
                    best_score = rev_score
                    is_rot = is_z_rotational_part(candidate, brep_summary, part_info)
                    try:
                        projected_views = await project_candidate(
                            candidate,
                            views=("front", "top", "side", "ortho_xz", "ortho_xy", "ortho_yz"),
                        )
                        rev_stl = getattr(artifacts, "stl", None)
                        model_panel_png = render_model_inspection_panel(
                            projected_views,
                            brep_summary,
                            stl_bytes=rev_stl,
                            is_z_rotational=is_rot,
                        )
                        overlay_png = render_orthographic_audit_panel(
                            arr,
                            projected_views,
                            brep_summary,
                            stl_bytes=rev_stl,
                            is_z_rotational=is_rot,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    notes.append(
                        f"уточнено после сверки проекций FreeCAD (раунд {audit_round}, "
                        f"покрытие {old_cov_share:.0%}→{rev_score[2]:.0%})"
                    )
                    if not rev_hard and audit_round >= 2:
                        break
                else:
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) ухудшила метрики — сохранена лучшая сборка"
                    )
            except Exception as audit_exc:  # noqa: BLE001
                logger.warning("cad_native_audit_failed", error=str(audit_exc)[:180])
                break

    assumptions = [
        str(a).strip()
        for a in (part_info.get("assumptions") or candidate.missing_data or [])
        if str(a).strip()
    ]
    kcov_final = coverage.get("kernel_only") or evaluate_unified_kernel_coverage(
        extracted_labels, kernel_report
    )
    coverage = {**coverage, "kernel_only": kcov_final}
    build_status, degraded, review_reasons = _api.evaluate_deterministic_build_status(
        ok=True,
        refused=False,
        hard_discrepancies=best_hard,
        kcov_dict=kcov_final,
        assumptions=assumptions,
        unresolved_audit_issues=unresolved_audit_issues,
        solid_count=int(brep_summary.get("body_count") or 1),
    )

    compat_spec = _build_compat_spec(part_info, pmi, run_res.measurements, coverage=coverage)
    notes.append(
        f"FreeCAD Python B-Rep: {' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм, "
        f"объём {brep_summary['volume_mm3']:g} мм³, граней: {brep_summary.get('faces') or 0}"
    )
    await _log(
        "cad_native.compile",
        "completed",
        f"FreeCAD Python (нативный): тело построено ({' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм)",
        {
            **brep_summary,
            "build_status": build_status,
            "degraded": degraded,
            "review_reasons": review_reasons,
        },
    )
    return _api.CadApiPipelineResult(
        ok=True,
        sheet_kind="detail",
        build_status=build_status,
        candidate=candidate,
        artifacts=artifacts,
        kernel_report=kernel_report,
        compatibility_spec=compat_spec,
        part_info=part_info,
        pmi=pmi,
        labels=extracted_labels,
        label_registry=reading.label_registry.to_dict(),
        coverage=coverage,
        overlay_png=overlay_png,
        code=code,
        notes=notes,
        regions=detected_regions,
        degraded=degraded,
        review_reasons=review_reasons,
        turns=turns,
        brep_bytes=run_res.brep_bytes,
    )
