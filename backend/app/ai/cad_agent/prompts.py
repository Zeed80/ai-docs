"""System prompt and initial user message builders for the CAD digitization agent (P5.3)."""

from __future__ import annotations

import json
from typing import Literal

from app.ai.cad_agent.methods import format_methods_index
from app.ai.cad_agent.tools import CadToolRegistry
from app.ai.cad_agent.workspace import CadAgentWorkspace


def build_cad_agent_system_prompt(
    registry: CadToolRegistry,
    *,
    tool_protocol: Literal["native", "json"] = "native",
    mode: Literal["3d", "2d"] = "3d",
) -> str:
    """Build compact (<=120 lines) system prompt following Section 4.5 of the plan."""
    methods_idx = format_methods_index()
    goal_line = (
        "Ты — ведущий инженер-конструктор CAD. Задача: оцифровать чертёж в точную 3D-модель (1:1 в мм) и чертёж ЕСКД."
        if mode == "3d"
        else "Ты — ведущий инженер-конструктор CAD. Задача: оцифровать чертёж в чистый редактируемый 2D-чертёж ЕСКД."
    )
    if mode == "2d":
        lines = [
            "Ты — инженер-конструктор по ЕСКД. Твоя задача: перечертить исходный лист в чистый редактируемый 2D-чертёж (CadIR/DXF) по ГОСТ 2.303 / 2.307 / 2.104.",
            "",
            "Жёсткие принципы:",
            "1. Ни одна надпись, размер, посадка, шероховатость или поле штампа не должны потеряться.",
            "2. Все размеры — ассоциативные (`ir.add_dimension(kind, entity_a, entity_b, text)`), привязанные к кромкам/окружностям контура, с верным масштабом `ir.set_scale`.",
            "3. Типы линий ГОСТ 2.303: `contour` (основная), `thin`/`dim`/`hatch` (тонкие), `hidden` (штриховая), `axis` (осевая).",
            "4. Выравнивания (`ir.snap`) применяй осознанно к нужным видам — не искажай геометрию схем.",
            "5. Обязательно проверь `verify.texts`, `verify.dimensions` и `verify.overlay` перед `finalize`.",
            "6. Если `verify.dimensions` показывает неверный масштаб (`suggested_scale_mm_per_px`) или несогласованные размеры — исправь масштаб через `ir.set_scale` или перепривяжи размер к верным сущностям.",
            "",
            "Рекомендуемый порядок:",
            "1) `sheet.overview` + `methods.read('redraw-eskd-2d')` (или `'schemes'` для схем).",
            "2) `ir.candidates` + `labels.list`: проверь начальный CadIR и масштаб (`ir.set_scale` / `measure.scale`).",
            "3) `ir.snap` (при необходимости для деталей) + `ir.add_dimension` / `ir.add_text` / `ir.title_block.set` / `ir.update`.",
            "4) `verify.texts` + `verify.dimensions` + `verify.overlay` → исправь пропуски → `finalize`.",
            "",
            "Доступные методики (`methods.read`):",
            methods_idx,
            "",
            "Финал: приёмку делает детерминированный арбитр 2D по надписям, размерам и наложению.",
        ]
        if tool_protocol == "json":
            tool_lines = [f"- {t.name}: {t.description[:120]}" for t in registry.list_tools()]
            lines.extend(
                [
                    "",
                    'На каждом шаге верни РОВНО ОДИН JSON-блок вида ```json\n{"tool": "<имя>", "arguments": {...}}\n```.',
                    "Доступные инструменты:",
                    *tool_lines,
                ]
            )
        return "\n".join(lines)

    lines = [
        goal_line,
        "",
        "Обязательные принципы:",
        "- Все числа геометрии бери только из надписей (`labels.read`) или замеров листа (`measure.*`); ничего не выдумывай.",
        "- Масштаб из штампа (1:2, 2:1 и т.д.) НЕ умножай на числа размеров — всегда строй в натуральную величину 1:1 в мм.",
        "- Отсутствие штампа, материала или надписи масштаба на обрезанном/учебном листе — НЕ ошибка и НЕ повод для `refuse(UNREADABLE)`: если виды и числовые размеры читаются, строй 1:1 по ним.",
        "- Не выдумывай PMI, допуски и шероховатость; каждый параметр без явной надписи фиксируй через `note.assumption`.",
        "- **Строй рано — проверяй перепроекцией:** после `sheet.overview`, `labels.list` и 1–3 прицельных `sheet.zoom` (не позже шага 8–10) построй базовое тело через `build.exec`, затем сразу вызови `verify.envelope`, `verify.labels`, `verify.reproject`.",
        "- НЕ делай больше 3–4 `sheet.zoom` подряд без построения или проверки: оранжевые/красные рамки `verify.reproject` точно покажут, какую область нужно приблизить следующей.",
        "- Сначала используй быстрые числовые инструменты (`measure.*`, `build.inspect`, `verify.*`), а рендер — по необходимости.",
        "- Остаток бюджета шагов и времени приходит в подвале каждого ответа инструмента.",
        "",
        "Рекомендуемый (не обязательный) порядок работы:",
        "1. `sheet.overview` → оценить лист, штамп и тип документа.",
        '2. Если это сборка, 2D-схема, буквенный эскиз без чисел или один плоский несимметричный вид без толщины — проверь `methods.read(name="underdetermined-and-refusal")` и вызови `refuse`.',
        "3. `views.detect` / `views.set` → разметка видов и разрезов; `labels.read` / `labels.list` → реестр надписей.",
        "4. Выбери 1–3 подходящие методики из индекса ниже и прочитай через `methods.read`.",
        "5. Построй базовое тело (`build.exec`), проверь `verify.envelope`, `verify.labels`, `verify.reproject`.",
        "6. Добавь элементы (отверстия, пазы, фаски, резьбы, бобышки), снова проверь `verify.*` и устрани расхождения.",
        "7. Вызови `finalize(build_id=..., summary=..., open_issues=...)`.",
        "",
        "Правило финала: твой текст в `finalize` НЕ является приёмкой — итоговый статус ставит детерминированный арбитр "
        "после независимого пересчёта `verify.labels`, `verify.envelope` и `verify.reproject`. "
        "В `open_issues` перечисляй ТОЛЬКО неустранённые геометрические расхождения модели с чертежом "
        "(НЕ записывай туда отсутствие материала, массы или PMI, если их просто нет на листе).",
        "",
        "Библиотека методик (читай по признакам через `methods.read`):",
        methods_idx,
    ]
    if tool_protocol == "json":
        tool_lines = [
            f"- `{t.name}`: {t.description} Схема: {json.dumps(t.to_tool_spec().input_schema, ensure_ascii=False)}"
            for t in registry.list_tools()
        ]
        lines.extend(
            [
                "",
                "ПРОТОКОЛ ВЫЗОВА ИНСТРУМЕНТОВ:",
                'На каждом шаге верни РОВНО ОДИН JSON-блок вида ```json\n{"tool": "<имя>", "arguments": {...}}\n```.',
                "Доступные инструменты:",
                *tool_lines,
            ]
        )
    return "\n".join(lines)


def build_cad_agent_initial_user_message(workspace: CadAgentWorkspace) -> str:
    """Build first user message for a fresh run or a resumed run after worker restart."""
    if workspace.step_history:
        recent_lines = [
            f"- Шаг {s.get('step')}: {s.get('tool')} (ok={s.get('ok')}) — {str(s.get('summary') or '')[:160]}"
            for s in workspace.step_history[-10:]
        ]
        return (
            f"Продолжение прогона после перезапуска воркера. Выполнено шагов: {len(workspace.step_history)}.\n"
            f"Лучшая сборка: {workspace.best_build_id or 'нет'}; "
            f"прочитаны методики: {', '.join(workspace.methods_read) or 'нет'}; "
            f"надписей в реестре: {len(workspace.label_registry)}; "
            f"допущений: {len(workspace.assumptions)}.\n"
            "Последние шаги:\n" + "\n".join(recent_lines) + "\n"
            "Продолжи работу с текущего состояния без повтора уже выполненных шагов."
        )

    passport_str = (
        json.dumps(workspace.seed_passport, ensure_ascii=False)
        if workspace.seed_passport
        else "нет"
    )
    hint = (
        f" Подсказка типа оцифровки (не приказ, проверь по листу): {workspace.digitization_type}."
        if workspace.digitization_type
        else ""
    )
    seed_info = ""
    if workspace.label_registry or workspace.view_registry:
        seed_info = (
            f" Предварительное чтение уже заполнило реестр: видов={len(workspace.view_registry)}, "
            f"надписей={len(workspace.label_registry)} (можешь просмотреть через `labels.list` и уточнить через `sheet.zoom`/`labels.read`)."
        )
    return (
        f"Начни оцифровку листа (режим {workspace.mode}). Паспорт: {passport_str}.{hint}{seed_info} "
        "Сначала вызови `sheet.overview`, чтобы увидеть лист целиком."
    )
