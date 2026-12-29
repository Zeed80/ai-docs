"""Tool registry and core/stub tools for the CAD digitization agent."""

from __future__ import annotations

import base64
import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from PIL import Image
from pydantic import BaseModel, Field, ValidationError

from app.ai.cad_agent.methods import list_methods, read_method
from app.ai.cad_agent.workspace import CadAgentWorkspace
from app.ai.schemas import ToolSpec

ToolCostClass = Literal["cheap", "vlm", "kernel"]


@dataclass
class ToolEnvelope:
    """Standard tool result envelope returned to the CAD agent loop."""

    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    image_b64: str | None = None
    image_ref: str | None = None
    warnings: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "summary": self.summary,
            "data": dict(self.data),
            "image": self.image_ref or ("attached" if self.image_b64 else None),
            "warnings": list(self.warnings),
        }


ToolHandler = Callable[[CadAgentWorkspace, BaseModel], Awaitable[ToolEnvelope]]


def to_wire_tool_name(canonical_name: str) -> str:
    """Convert dotted tool name (``sheet.overview``) to wire-safe ``sheet_overview``."""
    return canonical_name.replace(".", "_")


@dataclass
class CadToolDef:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    cost_class: ToolCostClass = "cheap"

    @property
    def wire_name(self) -> str:
        return to_wire_tool_name(self.name)

    def to_tool_spec(self) -> ToolSpec:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(
            name=self.wire_name,
            description=f"[{self.name}] {self.description}",
            input_schema=schema,
        )


class CadToolRegistry:
    """Registry mapping both canonical (dotted) and wire (underscored) tool names."""

    def __init__(self) -> None:
        self._by_canonical: dict[str, CadToolDef] = {}
        self._by_wire: dict[str, str] = {}

    def register(self, tool: CadToolDef) -> None:
        self._by_canonical[tool.name] = tool
        self._by_wire[tool.wire_name] = tool.name

    def resolve(self, name: str) -> CadToolDef | None:
        key = (name or "").strip()
        if key in self._by_canonical:
            return self._by_canonical[key]
        canonical = self._by_wire.get(key)
        if canonical:
            return self._by_canonical.get(canonical)
        return None

    def list_tools(self) -> list[CadToolDef]:
        return list(self._by_canonical.values())

    def to_tool_specs(self) -> list[ToolSpec]:
        return [t.to_tool_spec() for t in self._by_canonical.values()]

    async def invoke(
        self,
        name: str,
        arguments: dict[str, Any],
        workspace: CadAgentWorkspace,
    ) -> tuple[str, ToolEnvelope]:
        tool = self.resolve(name)
        if tool is None:
            known = ", ".join(sorted(self._by_canonical.keys()))
            return name, ToolEnvelope(
                ok=False,
                summary=f"Неизвестный инструмент '{name}'. Доступны: {known}",
                warnings=["unknown_tool"],
            )
        try:
            parsed = tool.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            return tool.name, ToolEnvelope(
                ok=False,
                summary=f"Некорректные аргументы для {tool.name}: {exc.errors()[0].get('msg', str(exc))}",
                data={"validation_errors": exc.errors()[:5]},
                warnings=["invalid_arguments"],
            )
        try:
            env = await tool.handler(workspace, parsed)
        except Exception as exc:  # noqa: BLE001 — never crash agent loop on tool error
            return tool.name, ToolEnvelope(
                ok=False,
                summary=f"Ошибка выполнения {tool.name}: {type(exc).__name__}: {str(exc)[:240]}",
                warnings=["tool_exception"],
            )

        # R2.4 + R6.1.3: First-build-before-step-10 & post-build perception spiral guard
        _perception_prefixes = ("sheet.", "views.", "labels.", "measure.", "methods.")
        _mutating_build_tools = (
            "build.exec",
            "build.boolean",
            "build.undo",
            "build.run",
            "build.patch",
            "build.reset",
        )
        has_build = bool(
            workspace.builds
            or workspace.accepted_steps
            or any(
                str(s.get("tool") or "") in _mutating_build_tools and s.get("ok") is True
                for s in workspace.step_history
            )
        )
        if (
            workspace.mode == "3d"
            and not has_build
            and workspace.completed_steps >= 10
            and tool.name.startswith(_perception_prefixes)
        ):
            if "no_build_after_10_steps" not in env.warnings:
                env.warnings.append("no_build_after_10_steps")
            if workspace.completed_steps >= 11:
                if "perception_image_suppressed_until_rebuild" not in env.warnings:
                    env.warnings.append("perception_image_suppressed_until_rebuild")
                env.image_b64 = None
                env.data["image_suppressed"] = True
                env.data["workspace_summary"] = {
                    "best_build_id": None,
                    "labels_count": len(workspace.label_registry),
                    "views_count": len(workspace.view_registry),
                }
                warn_ru = (
                    f"Выполнено {workspace.completed_steps} шагов без единой сборки — "
                    "подача изображений восприятия приостановлена. Немедленно построй базовое "
                    "тело через build.exec / build.run либо вызови refuse."
                )
            else:
                warn_ru = (
                    f"Выполнено {workspace.completed_steps} шагов без построения build.*! "
                    "Немедленно построй базовое тело через build.exec или build.run "
                    "(либо вызови refuse при невозможности 3D) и проверь через verify.reproject."
                )
            env.data["build_overdue_warning"] = warn_ru
            env.summary = f"{env.summary} [ПРЕДУПРЕЖДЕНИЕ: {warn_ru}]"
        elif workspace.mode == "3d" and has_build and tool.name.startswith(_perception_prefixes):
            # R6.1.3: Count perception steps since the last successful MUTATING build tool
            # (read-only build.inspect/api_help/render and failed build.exec do NOT reset the streak).
            prev_perception_since_rebuild = 0
            for st in reversed(workspace.step_history):
                tname = str(st.get("tool") or "")
                if tname in _mutating_build_tools and st.get("ok") is True:
                    break
                if tname.startswith(_perception_prefixes):
                    prev_perception_since_rebuild += 1
            streak = prev_perception_since_rebuild + 1
            if streak >= 8:
                if "no_rebuild_after_8_perception_steps" not in env.warnings:
                    env.warnings.append("no_rebuild_after_8_perception_steps")
                if streak >= 9:
                    # Second+ firing: suppress image and return compact workspace summary
                    if "perception_image_suppressed_until_rebuild" not in env.warnings:
                        env.warnings.append("perception_image_suppressed_until_rebuild")
                    env.image_b64 = None
                    env.data["image_suppressed"] = True
                    best_rec = workspace.best_so_far
                    env.data["workspace_summary"] = {
                        "best_build_id": best_rec.build_id if best_rec else None,
                        "deterministic_score": best_rec.deterministic_score if best_rec else 0.0,
                        "labels_count": len(workspace.label_registry),
                        "views_count": len(workspace.view_registry),
                    }
                    warn_ru = (
                        f"Повторное срабатывание стража чтения ({streak} шагов восприятия подряд "
                        "без пересборки): изображение не отправлено. Перейди к build.exec / "
                        "build.run для обновления модели либо вызови finalize."
                    )
                else:
                    warn_ru = (
                        f"После последней пересборки выполнено {streak} шагов "
                        "чтения/замеров без обновления 3D-модели! Примени уточнения через "
                        "build.exec / build.run и проверь verify.reproject, либо вызови finalize."
                    )
                env.data["rebuild_overdue_warning"] = warn_ru
                env.summary = f"{env.summary} [ПРЕДУПРЕЖДЕНИЕ: {warn_ru}]"

        return tool.name, env


# ---------------------------------------------------------------------------
# Core / stub tool schemas & handlers (P2.3)
# ---------------------------------------------------------------------------


class _EmptyArgs(BaseModel):
    pass


class _ReadMethodArgs(BaseModel):
    name: str = Field(
        ..., description="Имя методики из списка methods.list (например, split-housings)"
    )


class _NoteAssumptionArgs(BaseModel):
    parameter: str = Field(
        ...,
        description=(
            "Название реально отсутствующего размера (НЕ стандартное правило ГОСТ 2.307 вроде "
            "сквозного отверстия, фазы 0° на осях симметрии, фасок из ТТ или замыкающего звена цепи)"
        ),
    )
    value: float | str = Field(..., description="Принятое значение (в мм или текстом)")
    reason: str = Field(
        ...,
        description="Почему размер невозможно получить ни из надписей/ТТ, ни из цепей, ни из measure.*",
    )


class _AskOperatorArgs(BaseModel):
    question: str = Field(..., description="Неблокирующий вопрос оператору для проверки")
    bbox_px: list[float] | None = Field(
        default=None, description="Необязательная рамка [x0, y0, x1, y1] в пикселях листа"
    )


class _FinalizeArgs(BaseModel):
    build_id: str | None = Field(
        default=None,
        description="Идентификатор выбранной сборки (если пусто — используется best_so_far)",
    )
    summary: str = Field(..., description="Краткое инженерное описание построенной детали")
    open_issues: list[str] = Field(
        default_factory=list, description="Нерешённые расхождения или замечания (если есть)"
    )


class _RefuseArgs(BaseModel):
    code: Literal["UNDERDETERMINED_SINGLE_VIEW", "SCHEME", "ASSEMBLY", "UNREADABLE"] = Field(
        ..., description="Код причины отказа"
    )
    reason: str = Field(..., description="Конкретное обоснование отказа по чертежу")


def _encode_overview_png(raw_png: bytes, max_side: int = 2048) -> tuple[str, int, int]:
    img = Image.open(io.BytesIO(raw_png)).convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii"), w, h


async def _handle_sheet_overview(ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
    if not ws.prepared_png:
        return ToolEnvelope(
            ok=False,
            summary="Подготовленное изображение листа отсутствует в рабочей области.",
            warnings=["missing_prepared_png"],
        )
    b64, w, h = _encode_overview_png(ws.prepared_png, max_side=2048)
    ws.sheet_width_px = w
    ws.sheet_height_px = h
    return ToolEnvelope(
        ok=True,
        summary=f"Обзор листа ({w}×{h} px) прикреплён.",
        data={"width_px": w, "height_px": h, "passport": ws.seed_passport},
        image_b64=b64,
    )


async def _handle_methods_list(_ws: CadAgentWorkspace, _args: BaseModel) -> ToolEnvelope:
    items = [m.to_dict() for m in list_methods()]
    return ToolEnvelope(
        ok=True,
        summary=f"Доступно методик: {len(items)}.",
        data={"methods": items},
    )


async def _handle_methods_read(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _ReadMethodArgs)
    body = read_method(args.name)
    if body is None:
        available = [m.name for m in list_methods()]
        return ToolEnvelope(
            ok=False,
            summary=f"Методика '{args.name}' не найдена. Доступны: {', '.join(available)}",
            warnings=["method_not_found"],
        )
    if args.name not in ws.methods_read:
        ws.methods_read.append(args.name)
    return ToolEnvelope(
        ok=True,
        summary=f"Загружена методика '{args.name}' ({len(body.splitlines())} строк).",
        data={"name": args.name, "content": body},
    )


async def _handle_note_assumption(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _NoteAssumptionArgs)
    entry = {
        "parameter": args.parameter,
        "value": args.value,
        "reason": args.reason,
        "origin": "guessed",
    }
    ws.assumptions.append(entry)
    return ToolEnvelope(
        ok=True,
        summary=f"Записано допущение {args.parameter}={args.value} (origin=guessed).",
        data=entry,
    )


async def _handle_ask_operator(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _AskOperatorArgs)
    entry = {"question": args.question, "bbox_px": args.bbox_px}
    ws.operator_questions.append(entry)
    return ToolEnvelope(
        ok=True,
        summary="Вопрос оператору сохранён в журнал проверки (выполнение продолжается).",
        data=entry,
    )


async def _handle_finalize(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _FinalizeArgs)
    ws.terminal_action = {
        "action": "finalize",
        "build_id": args.build_id,
        "summary": args.summary,
        "open_issues": list(args.open_issues),
    }
    return ToolEnvelope(
        ok=True,
        summary=f"Запрошено завершение (build_id={args.build_id or 'best_so_far'}). Итоговый статус выставит арбитр.",
        data=dict(ws.terminal_action),
    )


async def _handle_refuse(ws: CadAgentWorkspace, args: BaseModel) -> ToolEnvelope:
    assert isinstance(args, _RefuseArgs)
    ws.terminal_action = {
        "action": "refuse",
        "code": args.code,
        "reason": args.reason,
    }
    return ToolEnvelope(
        ok=True,
        summary=f"Зафиксирован честный отказ ({args.code}): {args.reason}",
        data=dict(ws.terminal_action),
    )


def build_default_core_registry(*, router: Any | None = None) -> CadToolRegistry:
    """Create a registry populated with core + P3 perception + P4 build/verify tools."""
    from app.ai.cad_agent.build_tools import register_build_tools
    from app.ai.cad_agent.perception import register_perception_tools
    from app.ai.cad_agent.verify_tools import register_verify_tools

    reg = CadToolRegistry()
    reg.register(
        CadToolDef(
            name="sheet.overview",
            description="Получить обзорное изображение подготовленного чертежа (≤2048 px) и его размеры.",
            args_model=_EmptyArgs,
            handler=_handle_sheet_overview,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="methods.list",
            description="Получить список доступных инженерных методик оцифровки.",
            args_model=_EmptyArgs,
            handler=_handle_methods_list,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="methods.read",
            description="Прочитать методику из библиотеки aiagent/cad_methods по её имени.",
            args_model=_ReadMethodArgs,
            handler=_handle_methods_read,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="note.assumption",
            description=(
                "ТОЛЬКО для реально отсутствующего размера (ставит блокер ручной проверки GUESSED_ASSUMPTION). "
                "НЕ вызывай для правил ГОСТ 2.307: сквозных отверстий без 'гл.', отверстий на осях симметрии (0°) "
                "и равномерных массивов 360°/N, замыкающих звеньев цепи, фасок из ТТ, справочных размеров (*) и measure.*."
            ),
            args_model=_NoteAssumptionArgs,
            handler=_handle_note_assumption,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="ask.operator",
            description="Задать неблокирующий вопрос оператору для экрана проверки.",
            args_model=_AskOperatorArgs,
            handler=_handle_ask_operator,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="finalize",
            description="Завершить работу с выбранной сборкой; приёмку выполнит детерминированный арбитр.",
            args_model=_FinalizeArgs,
            handler=_handle_finalize,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="refuse",
            description="Честно отказаться от построения (сборка, 2D-схема, один плоский вид без толщины, нечитаемый лист).",
            args_model=_RefuseArgs,
            handler=_handle_refuse,
            cost_class="cheap",
        )
    )
    register_perception_tools(reg, router=router)
    register_build_tools(reg)
    register_verify_tools(reg)
    return reg


def build_default_2d_registry(*, router: Any | None = None) -> CadToolRegistry:
    """Create a registry populated with core + perception + P8 2D CadIR editing/verify tools."""
    from app.ai.cad_agent.ir_2d_tools import register_ir_2d_tools
    from app.ai.cad_agent.perception import register_perception_tools

    reg = CadToolRegistry()
    reg.register(
        CadToolDef(
            name="sheet.overview",
            description="Получить обзорное изображение подготовленного чертежа (≤2048 px) и его размеры.",
            args_model=_EmptyArgs,
            handler=_handle_sheet_overview,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="methods.list",
            description="Получить список доступных инженерных методик оцифровки.",
            args_model=_EmptyArgs,
            handler=_handle_methods_list,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="methods.read",
            description="Прочитать методику из библиотеки aiagent/cad_methods по её имени.",
            args_model=_ReadMethodArgs,
            handler=_handle_methods_read,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="note.assumption",
            description=(
                "ТОЛЬКО для реально отсутствующего элемента/размера (ставит блокер ручной проверки). "
                "НЕ вызывай для стандартных правил ГОСТ 2.307 и справочных размеров (*)."
            ),
            args_model=_NoteAssumptionArgs,
            handler=_handle_note_assumption,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="ask.operator",
            description="Задать неблокирующий вопрос оператору для экрана проверки.",
            args_model=_AskOperatorArgs,
            handler=_handle_ask_operator,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="finalize",
            description="Завершить работу с 2D CadIR; приёмку выполнит детерминированный арбитр 2D.",
            args_model=_FinalizeArgs,
            handler=_handle_finalize,
            cost_class="cheap",
        )
    )
    reg.register(
        CadToolDef(
            name="refuse",
            description="Честно отказаться от оцифровки, если лист полностью нечитаем.",
            args_model=_RefuseArgs,
            handler=_handle_refuse,
            cost_class="cheap",
        )
    )
    register_perception_tools(reg, router=router)
    register_ir_2d_tools(reg)
    return reg
