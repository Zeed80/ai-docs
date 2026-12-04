---
name: project_cad_assembly_bom_wired_2026_08_11
description: "Фаза 4.1 роадмапа — assembly_extractor.extract_assembly_bom() подключён к Celery-таску + API-роуту, DrawingAssemblyBOM теперь пишется, не только читается"
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T14:20:21.939Z
---

Роадмап [[project_cad_universal_geometry_roadmap_2026_08_10]], Фаза 4.1, коммит 24234ce → main, backend+celery-worker+celery-worker-gpu+celery-beat пересобраны и передеплоены 2026-08-11.

**Находка подтвердилась ровно как в плане**: `extract_assembly_bom()` (OpenCV поиск таблицы BOM + VLM-разбор + OCR выносок-баллонов) был рабочим, протестированным ридером, но нигде не вызывался — только `GET /{id}/assembly-bom` уже существовал (читает `DrawingAssemblyBOM`), путь ЗАПИСИ отсутствовал полностью.

**Сделано**: новый Celery-таск `extract_assembly_bom_task` (сосед `analyze_drawing` в том же `drawing_analysis.py`, не отдельный файл — там уже есть все нужные хелперы `_load_drawing_file`/`_parse_dxf`/`_svg_to_png_bytes` и т.п.) + `POST /{drawing_id}/assembly-bom/extract` (сосед `reanalyze_drawing` в `drawings.py`). Намеренно СТОИТ ОТДЕЛЬНО от `analyze_drawing` — не трогает его status-machine, ноль риска регресса основного pipeline детали.

**Ключевое архитектурное решение**: новый хелпер `_render_drawing_sheet_png` НЕ переиспользует `analyze_drawing`'s view-сегментацию — BOM-таблица (верхний правый угол по ГОСТ) и баллоны-выноски разбросаны по ВСЕМУ листу, а не по одному сегментированному виду. Рендерит один PNG всего листа per формат (dxf/dwg/svg/pdf/raster), STEP/IGES не поддержан (fail-closed `None` — у 3D-файлов нет печатной BOM-таблицы на этой стадии).

**Идемпотентность**: повторный запуск ЗАМЕНЯЕТ старые строки `DrawingAssemblyBOM` для чертежа (`DELETE WHERE drawing_id=...` перед вставкой), не копит дубли.

**Тестовая методика, воспроизведённая из [[project_cad_phase3_complete_2026_08_11]]/более ранних сессий**: тесты уровня таска монкипатчат `app.db.session._get_session_factory` на фабрику, привязанную к `db_session.bind` (паттерн из `tests/ai/test_cad_trace_task.py`) — иначе таск открывает СВОЁ соединение к БД и не видит незакоммиченные (rollback-per-test) строки фикстуры. Без этого патча тесты падали бы молча (drawing not found) либо реально били по локальной Postgres с неправильным паролем (поймано живьём при первом прогоне вне контейнера).

**Ruff-гигиена**: сравнение baseline/after делать IN-PLACE (временно откатить файлы на месте, прогнать ruff, восстановить), НЕ копированием в `/tmp` — copy в другую директорию теряет контекст `pyproject.toml`-конфига ruff и даёт полностью другой (гораздо более строгий) набор правил, ложно показывая сотни "новых" нарушений. Записать как урок наравне с уже существующей "ruff diff vs baseline" дисциплиной.

Следующий шаг роадмапа — Фаза 4.2 Уровень A (BOM → геометрия компонентов через `component_revision_id`, уже существующий FK).
