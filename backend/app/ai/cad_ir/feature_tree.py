"""2D CAD IR -> ranked 3D feature-tree HYPOTHESES (Ф10).

Per the critique: reconstructing a 3D model from a single 2D orthographic
view is fundamentally under-determined — depth along the view axis is
invisible in the drawing. This module does NOT compute "the" 3D model. It
proposes several candidate feature trees, each with a confidence-like score
and an explicit list of missing data that would resolve the ambiguity (a
side view, a stated depth dimension, a section marker). The human picks;
nothing here is asserted as fact — every extrude-depth candidate below a
stated-dimension match is a labeled GUESS, not a measurement.

Canon is the returned ``FeatureTreeCandidate`` (a feature/constraint graph
over the SAME 2D IR entities, via ``source_entity_ids``), not any compiled
solid — ``compile_to_step`` is a COMPILER TARGET for a human-CONFIRMED
candidate, never the source of truth. It degrades honestly (returns None,
never a fake result) when the cad-kernel (CadQuery/OCP) isn't available in
this environment.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.ai.cad_ir.schema import CadIR, Circle, DimensionEntity, TextEntity

# Deliberately no bare "h" alternative: a lone "h" immediately followed by a
# number is the single most common ГОСТ tolerance-class notation on real
# drawings ("40h7", "Ø30h6") — matching it as a stated DEPTH would turn the
# most common shaft/hole fit callout on the sheet into a false high-
# confidence 3D hypothesis. Only explicit depth/thickness words count.
_DEPTH_PATTERN = re.compile(r"(?:глубина|толщина|depth)\s*[=:]?\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE)
_THROUGH_PATTERN = re.compile(r"сквозн|through", re.IGNORECASE)


class ParamProvenance(BaseModel):
    """D2: where a 3D parameter's value came from — the explicit origin of
    every 3D dimension, so nothing reads as fact without a traceable source.

    Ф3.3: "human" is a human decision made directly in the 3D editor (an
    override on a server-derived guess, or a whole feature the human added)
    — distinct from "guessed" (the SERVER's own unconfirmed guess) and from
    "stated"/"measured" (read off the sheet): a value a person just typed
    or picked is neither of those, and showing it as "guessed" after a
    human explicitly confirmed it would be actively misleading.
    """

    origin: Literal["measured", "stated", "standard", "guessed", "propagated", "human"]
    detail: str
    # 2D IR entity the value was read/measured from
    source_entity_id: str | None = None
    # named sketch parameter the value propagated from (ir.parameters)
    source_parameter: str | None = None


class Feature3D(BaseModel):
    # Kept in lockstep with infra/cad-kernel/server.py Feature.kind (the
    # kernel boundary is extra="forbid" — a mismatch breaks every 3D build).
    kind: Literal[
        "extrude",
        "hole",
        "boss",
        "pocket",
        "fillet",
        "chamfer",
        # Ф2.4: sweep — a profile (circle or the sketch_profile below) swept
        # along a real 3D path (params.path, [x,y,z] points), the tube/rail
        # class of parts neither extrude nor revolve can express.
        "revolve",
        "loft",
        "sweep",
        "shell",
        "thread",
        # A pocket is cut from the top face straight down; an annular groove
        # runs all the way round a turned surface and a keyway is milled into
        # it from the side. Neither is expressible as a pocket, and both are on
        # every real shaft drawing.
        "groove",
        "keyway",
        # Ф2.5: rib — a thin reinforcing wall, fused exactly like a boss.
        "rib",
        # Метод views: контур вида насквозь вдоль оси взгляда ∩ тело;
        # cut_prism — полость по разрезу в пределах range_mm.
        "intersect",
        "cut_prism",
        # Multi-body boolean operations (fuse / cut / common between bodies).
        "boolean",
        # Pre-built OpenCascade B-Rep solid from sandboxed FreeCAD Python (`cad_native`).
        "brep",
        # Editable step fragment of a `cad_native` FreeCAD script (P7.1 / A6).
        "brep_step",
    ]
    source_entity_ids: list[str] = Field(default_factory=list)
    # Ф2.6c: which native EMG Feature node(s) (cad_emg_compat.py, ids from
    # assign_stable_feature_ids — e.g. "0:chamfers:0") this operation was
    # compiled from — a DIFFERENT id namespace than source_entity_ids above
    # (2D CadIR entity ids, Ф10's own ranked-hypothesis mechanism). Kept as
    # its own field rather than reused so a reader of either never has to
    # guess which namespace a value is in. Empty when the operation has no
    # single source item (a base extrude/revolve built from the whole
    # profile) or the item was never id-tagged.
    source_feature_ids: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    # D2: per-parameter provenance, keyed by the param name in ``params``
    param_provenance: dict[str, ParamProvenance] = Field(default_factory=dict)
    confidence: float = 0.5
    # Ф2.1: which independent body this feature belongs to, when a sheet
    # reads more than one (SpecView.body_index: [main_view, *parts]). Default
    # 0 keeps every existing single-body tree unchanged — the kernel treats
    # "all features share body_index 0" identically to today's single-shape
    # build. A base feature (extrude/revolve/loft) with a body_index the
    # kernel has not seen among the OTHER bases is a second, independent
    # solid; every non-base feature with that body_index is scoped to it.
    # Bodies are never positioned relative to one another beyond a
    # non-overlapping layout offset — no read spec states their true mutual
    # placement, so none is guessed.
    body_index: int = 0


class FeatureTreeCandidate(BaseModel):
    features: list[Feature3D]
    score: float
    label: str
    missing_data: list[str] = Field(default_factory=list)


def _footprint_mm(ir: CadIR) -> tuple[float, float, float, float] | None:
    """Bounding box of the main-weight contour geometry, in mm — the part's
    footprint as seen from this view. A simplification: the true outer
    silhouette would need real contour tracing (shapely union of the
    contour entities); the bounding box is a coarser but honest stand-in,
    good enough for depth-guess heuristics that are approximate by
    construction anyway."""
    scale = ir.scale or 1.0
    xs: list[float] = []
    ys: list[float] = []
    for e in ir.entities:
        if e.line_class != "contour" or e.width_class != "main":
            continue
        if e.type == "segment":
            xs += [e.p1.x, e.p2.x]
            ys += [e.p1.y, e.p2.y]
        elif e.type == "circle":
            xs += [e.center.x - e.radius, e.center.x + e.radius]
            ys += [e.center.y - e.radius, e.center.y + e.radius]
        elif e.type in ("arc", "polyline"):
            pts = e.points if e.type == "polyline" else []
            if e.type == "arc":
                xs += [e.center.x - e.radius, e.center.x + e.radius]
                ys += [e.center.y - e.radius, e.center.y + e.radius]
            else:
                xs += [p.x for p in pts]
                ys += [p.y for p in pts]
    if not xs or not ys:
        return None
    x0 = min(xs) * scale
    y0 = min(ys) * scale
    return x0, y0, (max(xs) - min(xs)) * scale, (max(ys) - min(ys)) * scale


def _stated_depth_mm(ir: CadIR) -> tuple[float, str] | None:
    """A depth actually written on the sheet (dimension/text) beats any
    geometric guess — real data, not a heuristic. Returns (value, entity_id)
    so the parameter carries its provenance (D2)."""
    for e in ir.entities:
        text = getattr(e, "text", None)
        if not text:
            continue
        m = _DEPTH_PATTERN.search(text)
        if m:
            try:
                return float(m.group(1).replace(",", ".")), e.id
            except ValueError:
                continue
    return None


def _propagated_parameter(ir: CadIR, value_mm: float) -> str | None:
    """A named sketch parameter (ir.parameters) whose value matches this 3D
    dimension — the 2D parameter propagates to 3D, not an independent guess."""
    for p in ir.parameters:
        if p.unit == "mm" and abs(p.value - value_mm) <= max(0.01, abs(value_mm) * 0.005):
            return p.name
    return None


def _hole_features(
    ir: CadIR,
    footprint: tuple[float, float, float, float],
) -> list[Feature3D]:
    scale = ir.scale or 1.0
    x0_mm, y0_mm, width_mm, height_mm = footprint
    features: list[Feature3D] = []
    for e in ir.entities:
        if not isinstance(e, Circle):
            continue
        diameter_mm = 2 * e.radius * scale
        center_x_mm = e.center.x * scale - x0_mm
        center_y_mm = e.center.y * scale - y0_mm
        # A circle that defines the complete footprint is an outer cylindrical
        # silhouette, not a hole. Without this guard a round flange becomes a
        # rectangular block with a full-size cut through it.
        if (
            abs(diameter_mm - width_mm) <= max(0.1, width_mm * 0.01)
            and abs(diameter_mm - height_mm) <= max(0.1, height_mm * 0.01)
            and abs(center_x_mm - width_mm / 2) <= max(0.1, width_mm * 0.01)
            and abs(center_y_mm - height_mm / 2) <= max(0.1, height_mm * 0.01)
        ):
            continue
        through = any(
            isinstance(other, (TextEntity, DimensionEntity))
            and getattr(other, "text", None)
            and _THROUGH_PATTERN.search(other.text)
            for other in ir.entities
        )
        # D2: every hole parameter is measured from this circle; a diameter
        # that matches a named sketch parameter propagated from it.
        propagated = _propagated_parameter(ir, diameter_mm)
        dia_prov = (
            ParamProvenance(
                origin="propagated",
                detail=f"параметр эскиза «{propagated}»",
                source_entity_id=e.id,
                source_parameter=propagated,
            )
            if propagated
            else ParamProvenance(
                origin="measured", detail="измерено по окружности", source_entity_id=e.id
            )
        )
        features.append(
            Feature3D(
                kind="hole",
                source_entity_ids=[e.id],
                params={
                    "diameter_mm": diameter_mm,
                    "center_x_mm": center_x_mm,
                    "center_y_mm": center_y_mm,
                    "through": through if through else None,
                },
                param_provenance={
                    "diameter_mm": dia_prov,
                    "center_x_mm": ParamProvenance(
                        origin="measured", detail="центр окружности", source_entity_id=e.id
                    ),
                    "center_y_mm": ParamProvenance(
                        origin="measured", detail="центр окружности", source_entity_id=e.id
                    ),
                },
                confidence=0.8 if through else 0.5,
            )
        )
    return features


def _footprint_provenance() -> dict[str, ParamProvenance]:
    measured = lambda: ParamProvenance(origin="measured", detail="габарит контура вида")  # noqa: E731
    return {"width_mm": measured(), "height_mm": measured()}


# Depth-guess heuristics, each a distinct, labeled hypothesis — deliberately
# NOT trying to pick "the best one": that decision needs data this module
# doesn't have (a side view), so it's left to the human.
_DEPTH_HEURISTICS: tuple[tuple[str, float, str], ...] = (
    ("square", 1.0, "глубина = меньшая сторона footprint (предположение о квадратном сечении)"),
    ("half_width", 0.5, "глубина = половина ширины footprint (предположение)"),
)


def generate_feature_tree_candidates(ir: CadIR) -> list[FeatureTreeCandidate]:
    footprint = _footprint_mm(ir)
    if footprint is None:
        return []
    x0_mm, y0_mm, width_mm, height_mm = footprint
    holes = _hole_features(ir, footprint)
    hole_missing = (
        []
        if not holes
        else [
            f"глубина отверстия {h.params['diameter_mm']:g}мм не указана на чертеже (сквозное/глухое)"
            for h in holes
            if h.params.get("through") is None
        ]
    )

    stated = _stated_depth_mm(ir)
    candidates: list[FeatureTreeCandidate] = []

    if stated is not None:
        stated_depth, depth_src = stated
        propagated = _propagated_parameter(ir, stated_depth)
        depth_prov = (
            ParamProvenance(
                origin="propagated",
                detail=f"параметр эскиза «{propagated}»",
                source_parameter=propagated,
            )
            if propagated
            else ParamProvenance(
                origin="stated", detail="указана на чертеже", source_entity_id=depth_src
            )
        )
        base = Feature3D(
            kind="extrude",
            source_entity_ids=[],
            confidence=0.9,
            params={
                "depth_mm": stated_depth,
                "width_mm": width_mm,
                "height_mm": height_mm,
                "source_origin_x_mm": x0_mm,
                "source_origin_y_mm": y0_mm,
            },
            param_provenance={"depth_mm": depth_prov, **_footprint_provenance()},
        )
        candidates.append(
            FeatureTreeCandidate(
                features=[base, *holes],
                score=0.9,
                label=f"глубина {stated_depth:g}мм — указана на чертеже",
                missing_data=hole_missing,
            )
        )

    for name, ratio, label in _DEPTH_HEURISTICS:
        depth = min(width_mm, height_mm) * ratio if name == "square" else width_mm * ratio
        base = Feature3D(
            kind="extrude",
            source_entity_ids=[],
            confidence=0.2,
            params={
                "depth_mm": depth,
                "width_mm": width_mm,
                "height_mm": height_mm,
                "source_origin_x_mm": x0_mm,
                "source_origin_y_mm": y0_mm,
            },
            param_provenance={
                "depth_mm": ParamProvenance(origin="guessed", detail=label),
                **_footprint_provenance(),
            },
        )
        candidates.append(
            FeatureTreeCandidate(
                features=[base, *holes],
                score=0.2,
                label=label,
                missing_data=[
                    "нет бокового вида/разреза — глубина выдавливания не измерена, это эвристика",
                    *hole_missing,
                ],
            )
        )

    candidates.sort(key=lambda c: c.score, reverse=True)
    return candidates


def compile_to_step(candidate: FeatureTreeCandidate) -> bytes | None:
    """Compile a HUMAN-CONFIRMED candidate to a STEP file via CadQuery.

    Returns None (never raises, never fakes a result) when the cad-kernel
    (CadQuery/OCP — a heavy native dependency, deliberately NOT installed in
    the main backend image) isn't available in this environment. A real
    deployment runs this in a dedicated `cad-kernel` container, same
    isolation pattern as `skill-runner` — building/wiring that container is
    explicitly NOT done in this pass (unverified without a live environment
    to build and smoke-test it in); this function is the integration point
    ready for it.
    """
    try:
        import cadquery as cq
    except ImportError:
        return None

    import tempfile
    from pathlib import Path

    result = None
    for feature in candidate.features:
        if feature.kind == "extrude":
            w = feature.params.get("width_mm", 10.0)
            h = feature.params.get("height_mm", 10.0)
            d = feature.params.get("depth_mm", 10.0)
            result = cq.Workplane("XY").box(w, h, d)
    if result is None:
        return None
    for feature in candidate.features:
        if feature.kind == "hole":
            dia = feature.params.get("diameter_mm", 5.0)
            result = result.faces(">Z").workplane().hole(dia)

    # cadquery.exporters.export writes to a path, not a byte buffer — round
    # trip through a temp file (untested in this session: cadquery isn't
    # installed here, see the module docstring).
    with tempfile.TemporaryDirectory() as tmp:
        out_path = Path(tmp) / "candidate.step"
        cq.exporters.export(result, str(out_path))
        return out_path.read_bytes()
