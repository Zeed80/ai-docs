"""End-to-end native FreeCAD Part Python reconstruction pipeline (`cad_native`)."""

from __future__ import annotations

import asyncio
import base64
import re
import time
from typing import Any

import structlog

from app.ai.cad_api_constructor import pipeline as _api
from app.ai.cad_api_constructor.builder import extract_python_code
from app.ai.cad_api_constructor.inspection import (
    evaluate_brep_dimension_coverage,
    render_orthographic_audit_panel,
)
from app.ai.cad_ir.feature_tree import Feature3D, FeatureTreeCandidate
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


def _build_brep_candidate(
    run_res: NativeRunResult,
    part_info: dict[str, Any],
) -> FeatureTreeCandidate:
    name = str(part_info.get("name") or "Деталь").strip() or "Деталь"
    params: dict[str, Any] = {
        "brep_zlib_b64": run_res.brep_zlib_b64,
        "brep_ref": {"sha256": run_res.brep_sha256},
        "measurements": run_res.measurements,
    }
    feat = Feature3D(
        kind="brep",
        body_index=0,
        source_entity_ids=[],
        params=params,
        confidence=0.95,
    )
    return FeatureTreeCandidate(
        features=[feat],
        score=0.92,
        label=f"{name} (FreeCAD Python)"[:500],
        missing_data=[],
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
    if isinstance(pmi, dict):
        for item in pmi.get("tolerances") or []:
            if isinstance(item, dict) and str(item.get("target") or "").upper().startswith("M"):
                threads.append(str(item["target"]))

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
        levels = [float(v) for v in (planes.get(axis) or [])]
        for i in range(len(levels)):
            for j in range(i + 1, min(len(levels), i + 12)):
                span = round(abs(levels[j] - levels[i]), 2)
                if span > 0.05:
                    linear.append(span)
    return {
        "diameters_mm": sorted(set(diams)),
        "linear_mm": sorted(set(linear)),
    }


def _build_compat_spec(
    part_info: dict[str, Any],
    pmi: dict[str, Any],
    measurements: dict[str, Any],
) -> dict[str, Any]:
    name = str(part_info.get("name") or "Деталь").strip() or "Деталь"
    tb: dict[str, Any] = {"name": name}
    for k in ("designation", "material", "scale", "mass_kg", "sheet_format"):
        if part_info.get(k) is not None:
            tb[k] = part_info[k]
    bbox = measurements.get("bbox") or {}
    return {
        "title_block": tb,
        "part_info": dict(part_info),
        "pmi": dict(pmi),
        "engine": "cad_native",
        "bounds_mm": [
            float(bbox.get("x") or 0.0),
            float(bbox.get("y") or 0.0),
            float(bbox.get("z") or 0.0),
        ],
        "views": [],
        "dimensions": [],
        "notes": list((pmi or {}).get("technical_requirements") or []),
    }


async def run_cad_native_pipeline(
    gray: Any,
    *,
    router: Any | None = None,
    confidential: bool = True,
    seed_passport: dict[str, Any] | None = None,
    digitization_type: str | None = None,
    record: Any | None = None,
    enable_visual_audit: bool = True,
    budget_s: float = 720.0,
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
    reading = await _api.read_drawing_sheet(
        gray,
        router=router,
        confidential=confidential,
        seed_passport=seed_passport,
        record=record,
        stage_prefix="cad_native",
        vlm_model_name=vlm_model_name,
    )
    arr = reading.arr
    notes = list(reading.notes)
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
    raw_reply = await _api._ask_vlm_free(
        synth_prompt,
        overview_b64,
        router=router,
        confidential=confidential,
        max_tokens=16384 if use_thinking else 6144,
        temperature=0.1,
        timeout_s=300.0,
        thinking=use_thinking,
    )
    refusal = _extract_refusal(raw_reply)
    if refusal:
        await _log("cad_native.synth", "completed", f"Честный отказ модели: {refusal}")
        return _api.CadApiPipelineResult(
            ok=False,
            refused=True,
            reason=refusal,
            labels=extracted_labels,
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
                "thinking": "",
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
            cur_cand = _build_brep_candidate(res, cur_part)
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
                repaired_reply = await _api._ask_vlm_free(
                    repair_prompt,
                    overview_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=12288 if use_thinking else 6144,
                    temperature=repair_temp,
                    timeout_s=240.0,
                    thinking=use_thinking,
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
                            "thinking": "",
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
            labels=extracted_labels,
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
    projected_views = None
    overlay_png: bytes | None = None
    try:
        projected_views = await project_candidate(candidate, views=("front", "top", "side"))
        overlay_png = render_orthographic_audit_panel(arr, projected_views, brep_summary)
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
        )
        score = (
            -_api._envelope_penalty(hard),
            -len(hard),
            round(float(cov.get("share") or 0.0), 3),
            -len(k_rep.get("warnings") or []),
        )
        return hard, score

    best_hard, best_score = _score_state(brep_summary, coverage, kernel_report, part_info)

    # Stage 4: Closed-loop visual orthographic self-audit (up to 3 rounds), keeping best score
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
                audit_b64 = base64.b64encode(overlay_png).decode("ascii")
                cov_found = len(coverage.get("explained") or [])
                cov_miss = coverage.get("missing") or []
                envelope_warning = "\n".join(best_hard)
                if best_hard:
                    envelope_warning += (
                        "\n- ЗАПРЕЩЕНО отвечать VERIFIED: обнаружены расхождения выше! "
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
                    code=code[:10000],
                )
                audit_reply = await _api._ask_vlm_free(
                    audit_prompt,
                    audit_b64,
                    router=router,
                    confidential=confidential,
                    max_tokens=12288 if use_thinking else 6144,
                    temperature=0.1,
                    timeout_s=240.0,
                    thinking=use_thinking,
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
                            "thinking": "",
                            "parsed": bool(audit_reply.strip()),
                        },
                    },
                )
                if audit_reply.strip().upper().startswith("VERIFIED") and not best_hard:
                    notes.append("визуальная сверка проекций FreeCAD (нативный): VERIFIED")
                    break

                rev_code = extract_python_code(audit_reply)
                if not rev_code or rev_code == code:
                    break

                rev_run = await execute_freecad_script(rev_code, timeout_s=90.0)
                if not rev_run.ok:
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) отклонена песочницей — сохранена лучшая сборка"
                    )
                    continue

                rev_part = dict(rev_run.part_meta or part_info)
                rev_pmi = dict(rev_run.pmi_meta or pmi)
                rev_cand = _build_brep_candidate(rev_run, rev_part)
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

                if rev_score >= best_score:
                    old_cov_share = best_score[2]
                    run_res = rev_run
                    candidate = rev_cand
                    artifacts = rev_art
                    kernel_report = rev_rep
                    part_info = rev_part
                    pmi = rev_pmi
                    brep_summary = rev_sum
                    coverage = rev_cov
                    code = rev_code
                    best_hard = rev_hard
                    best_score = rev_score
                    try:
                        projected_views = await project_candidate(
                            candidate, views=("front", "top", "side")
                        )
                        overlay_png = render_orthographic_audit_panel(
                            arr, projected_views, brep_summary
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    notes.append(
                        f"уточнено после сверки проекций FreeCAD (раунд {audit_round}, "
                        f"покрытие {old_cov_share:.0%}→{rev_score[2]:.0%})"
                    )
                    if not rev_hard:
                        break
                else:
                    notes.append(
                        f"ревизия аудита (раунд {audit_round}) ухудшила метрики — сохранена лучшая сборка"
                    )
            except Exception as audit_exc:  # noqa: BLE001
                logger.warning("cad_native_audit_failed", error=str(audit_exc)[:180])
                break

    review_reasons: list[str] = []
    for line in best_hard:
        if "КРИТИЧНО" in line:
            cleaned = line.lstrip("- ").strip()
            if cleaned and cleaned not in review_reasons:
                review_reasons.append(cleaned)
    review_reasons = review_reasons[:10]
    degraded = bool(review_reasons)

    compat_spec = _build_compat_spec(part_info, pmi, run_res.measurements)
    notes.append(
        f"FreeCAD Python B-Rep: {' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм, "
        f"объём {brep_summary['volume_mm3']:g} мм³, граней: {brep_summary.get('faces') or 0}"
    )
    await _log(
        "cad_native.compile",
        "completed",
        f"FreeCAD Python (нативный): тело построено ({' × '.join(f'{v:g}' for v in brep_summary['bounds_mm'])} мм)",
        {**brep_summary, "degraded": degraded, "review_reasons": review_reasons},
    )
    return _api.CadApiPipelineResult(
        ok=True,
        sheet_kind="detail",
        candidate=candidate,
        artifacts=artifacts,
        kernel_report=kernel_report,
        compatibility_spec=compat_spec,
        part_info=part_info,
        pmi=pmi,
        labels=extracted_labels,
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
