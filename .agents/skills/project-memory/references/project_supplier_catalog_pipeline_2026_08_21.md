---
name: project-supplier-catalog-pipeline-2026-08-21
description: "Каталоги поставщиков — конвейер с прогрессом, архивы, краул сайта; 3 дефекта нашлись только на живом стенде"
metadata: 
  node_type: memory
  type: project
  originSessionId: da73ac04-a04d-4bed-964e-7db8b8c0c437
  modified: 2026-08-21T18:29:01.517Z
---

Загрузка каталога с карточки поставщика не работала вообще: `${API}/tool-catalog/...`
без префикса `/api` (frontend/app/suppliers/[id]/page.tsx:271,300) уходила в Next.js.
Соседние строки того же файла префикс имели.

Сделано (коммиты d53079e, c8f8a1b, a46deec, ветка main):
каталог = `Document` (doc_type `supplier_catalog`) + два `DocumentLink` + `DocumentProcessingJob`
со стадиями store→unpack→parse→normalize→entries→canonical→embedding→graph; своя очередь
Celery `catalog` (раньше стоял за OCR в single-slot `gpu`); архивы zip/7z/rar → дочерние
документы; краул сайта `catalog.crawl_site`; сверка счёта с каталогом с нормализацией НДС и
упаковки; `cleanup_tool_suppliers` (23 поставщика → 12).

**Три дефекта, которых не было видно в тестах — только на живом стенде:**
1. CSV с разделителем `;` (стандарт русского Excel) ронял парсер — `csv.DictReader` restkey
   `None` → `.lower()`; спасал LLM-фолбэк и возвращал 2 строки из 3, задача «успешна».
2. `_safe_float("1 200,00")` → None: цена каждой четырёхзначной позиции терялась молча, строка
   при этом импортировалась.
3. Повторная доставка задачи двум воркерам задваивала каталог: оба деактивировали старые строки
   в своих незакоммиченных транзакциях. Лечится `pg_advisory_xact_lock` на документ.

**Why:** первые два — это ровно класс [[feedback-silent-losses-are-the-expensive-bugs]]: результат
выглядит успешным, потеря видна только при сверке с исходником. Третий — почему для любой
«перезаписи набора» нужна блокировка, а не «сначала деактивируем, потом вставим».

**How to apply:** после изменения парсера прогонять реальный файл через живой конвейер и сверять
число строк с исходником, а не только unit-тесты; для задач с acks_late — блокировка по ключу
сущности. Корень плейсхолдеров `${steps.…}` в именах сущностей закрыт в
`domain/work_planning.py` (inline-ссылки + падение при остатке). См. [[project-agent-supplier-catalog-autonomy-2026-08-21]].

Регрессия на этой машине: базовая линия 31 failed / 3632 passed → после работы 30 failed /
3692 passed, новых падений нет. Два теста исключаются из прогона как зависающие на живых
сервисах: `test_all_scenarios_yaml.py::test_scenario_runner_completes_all_yaml_files` и
`tests/test_e2e_drawing_to_tp.py` (проверено на чистом дереве — не связаны с этой работой).
