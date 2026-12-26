"""Parse and execute `cad_native` FreeCAD script steps as editable `brep_step` EMG nodes (P7.1)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.ai.cad_ir.feature_tree import Feature3D, ParamProvenance
from app.ai.cad_native.runner_client import (
    NativeRunResult,
    create_freecad_session,
    delete_freecad_session,
    exec_freecad_session,
    snapshot_freecad_session,
)

# Matches either `# STEP("name")` / `# STEP('name')` / `# STEP: name` or top-level `STEP("name")`
_STEP_MARKER_RE = re.compile(
    r"""^\s*(?:
        \#\s*STEP\s*(?:\(\s*['"]([^'"]+)['"]\s*\)|:\s*(.+?)\s*)
        |
        STEP\s*\(\s*['"]([^'"]+)['"]\s*\)\s*(?:\#.*)?
    )$""",
    re.VERBOSE,
)


@dataclass
class BrepStepRecord:
    """One executed step fragment with its measured volume contribution."""

    step_index: int
    step_name: str
    code_fragment: str
    volume_after_mm3: float | None = None
    volume_delta_mm3: float | None = None

    def to_feature(self, *, body_index: int = 0) -> Feature3D:
        params: dict[str, Any] = {
            "step_index": int(self.step_index),
            "step_name": str(self.step_name or f"step_{self.step_index + 1}"),
            "code_fragment": str(self.code_fragment or ""),
        }
        if self.volume_after_mm3 is not None:
            params["volume_after_mm3"] = round(float(self.volume_after_mm3), 3)
        if self.volume_delta_mm3 is not None:
            params["volume_delta_mm3"] = round(float(self.volume_delta_mm3), 3)
        prov = {
            "step_name": ParamProvenance(origin="measured", detail="шаг скрипта cad_native"),
            "code_fragment": ParamProvenance(origin="measured", detail="фрагмент кода FreeCAD"),
        }
        if self.volume_delta_mm3 is not None:
            prov["volume_delta_mm3"] = ParamProvenance(
                origin="measured", detail="вклад шага в объём (OpenCascade)"
            )
        return Feature3D(
            kind="brep_step",
            body_index=body_index,
            source_entity_ids=[],
            params=params,
            param_provenance=prov,
            confidence=0.95,
        )


@dataclass
class NativeStepsRunResult:
    """Outcome of running ordered `brep_step` fragments inside one FreeCAD session."""

    ok: bool
    run_res: NativeRunResult | None = None
    steps: list[BrepStepRecord] = field(default_factory=list)
    assembled_script: str = ""
    error: str = ""
    failed_step_index: int | None = None


def extract_step_name(fragment: str, fallback: str) -> str:
    """Return the first `STEP("...")` / `# STEP(...)` label in a fragment, or ``fallback``."""
    for line in (fragment or "").splitlines():
        m = _STEP_MARKER_RE.match(line)
        if m:
            raw = m.group(1) or m.group(2) or m.group(3) or ""
            cleaned = raw.strip()
            if cleaned:
                return cleaned
    return fallback


def parse_native_script_steps(code: str) -> list[tuple[str, str]]:
    """Split a FreeCAD Python script into ordered ``(step_name, code_fragment)`` pairs.

    Any preamble before the first ``STEP(...)`` marker (imports, constants, helper
    defs) is prepended to the first step so every step runs cleanly in sequence.
    When no markers are present, returns a single ``("body", code)`` entry.
    """
    text = (code or "").strip()
    if not text:
        return []

    lines = text.splitlines()
    markers: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        m = _STEP_MARKER_RE.match(line)
        if m:
            name = (m.group(1) or m.group(2) or m.group(3) or "").strip()
            if name:
                markers.append((idx, name))

    if not markers:
        return [("body", text)]

    preamble = "\n".join(lines[: markers[0][0]]).strip()
    out: list[tuple[str, str]] = []
    for pos, (start_idx, name) in enumerate(markers):
        end_idx = markers[pos + 1][0] if pos + 1 < len(markers) else len(lines)
        body_lines = lines[start_idx + 1 : end_idx]
        frag = "\n".join(body_lines).strip()
        if pos == 0 and preamble:
            frag = f"{preamble}\n\n{frag}" if frag else preamble
        if frag:
            out.append((name, frag))
    return out or [("body", text)]


def make_brep_step_features(
    steps: list[BrepStepRecord],
    *,
    body_index: int = 0,
) -> list[Feature3D]:
    """Convert ``BrepStepRecord`` items to EMG-safe ``Feature3D(kind='brep_step')`` nodes."""
    return [step.to_feature(body_index=body_index) for step in steps]


async def execute_native_steps_in_session(
    steps: list[tuple[str, str]],
    *,
    timeout_per_step_s: float = 60.0,
) -> NativeStepsRunResult:
    """Execute ordered ``(step_name, code_fragment)`` steps in one live runner session.

    Measures ``volume_after_mm3`` and ``volume_delta_mm3`` after each step and
    returns the final validated B-Rep snapshot.
    """
    if not steps:
        return NativeStepsRunResult(ok=False, error="Нет шагов для пересборки cad_native")

    sid = await create_freecad_session()
    prev_vol = 0.0
    records: list[BrepStepRecord] = []
    try:
        for idx, (step_name, frag) in enumerate(steps):
            res = await exec_freecad_session(
                sid,
                frag,
                step_name=step_name,
                timeout_s=timeout_per_step_s,
            )
            if not res.get("ok"):
                return NativeStepsRunResult(
                    ok=False,
                    steps=records,
                    error=str(res.get("error") or f"Ошибка на шаге #{idx + 1} ({step_name})"),
                    failed_step_index=idx,
                )
            meas = res.get("result_measurements")
            vol_after: float | None = None
            if isinstance(meas, dict) and isinstance(meas.get("volume_mm3"), (int, float)):
                vol_after = float(meas["volume_mm3"])
            else:
                objs = res.get("objects") or []
                result_obj = next(
                    (o for o in objs if isinstance(o, dict) and o.get("name") == "result"), None
                )
                if result_obj and isinstance(result_obj.get("volume_mm3"), (int, float)):
                    vol_after = float(result_obj["volume_mm3"])

            vol_delta: float | None = None
            if vol_after is not None:
                vol_delta = round(vol_after - prev_vol, 3)
                prev_vol = vol_after

            records.append(
                BrepStepRecord(
                    step_index=idx,
                    step_name=step_name,
                    code_fragment=frag,
                    volume_after_mm3=round(vol_after, 3) if vol_after is not None else None,
                    volume_delta_mm3=vol_delta,
                )
            )

        snap_res, assembled = await snapshot_freecad_session(
            sid, target="result", timeout_s=timeout_per_step_s
        )
        if not snap_res.ok:
            return NativeStepsRunResult(
                ok=False,
                run_res=snap_res,
                steps=records,
                assembled_script=assembled,
                error=str(snap_res.error or "Не удалось снять итоговый B-Rep snapshot"),
            )
        return NativeStepsRunResult(
            ok=True,
            run_res=snap_res,
            steps=records,
            assembled_script=assembled,
        )
    finally:
        await delete_freecad_session(sid)
