---
name: project-test-vector-files-2026-07-11
description: "Тестовые файлы для оцифровки/векторизации ЕСКД в test_vector_files/ — разного качества, включая ужасное"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1abae998-8261-499d-a6b8-2fedec501819
---

Пользователь положил в `/home/project/document-invoices-ai_codex/test_vector_files/` реальные тестовые файлы для проверки режима «Оцифровка в DXF» (vectorize) студии — часть хорошего качества, часть ужасного (для честной проверки устойчивости конвейера, не только happy path).

Файлы на 2026-07-11: `IMG20250602111842.jpg`, `IMG20250602114212.jpg`, `IMG_8339.JPG`, `detal_126.png`, `План на отм. 0.000.png`.

**Why**: пользователь хочет добиться близкого к 100% качества векторизации на живом стеке — это отдельная задача от `test-drawings/`/`cleanup_test_files/` (см. [[project_cleanup_test_files_2026_07_02]]), с реальными файлами именно для vectorize-пайплайна (Ф1-Ф4 «Цифрового КБ», [[project_eskd_cad_ir_refactor_2026_07_10]]).

**How to apply**: при доработке/отладке `cad_trace.py`/`cad_recognize/` — использовать эти файлы как живой регрессионный набор, не выдумывать синтетику.
