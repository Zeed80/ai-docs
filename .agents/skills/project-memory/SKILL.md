---
name: project-memory
description: >-
  Project memory archive migrated from Claude Code. Use this skill when investigating
  regressions, debugging CAD digitization / EMG / ComfyUI / LoRA / Strata / GPU VRAM /
  durable runtime / email / supplier catalogs / test isolation, or checking past
  architectural decisions and user feedback rules for AI Docs.
---

# Project Memory (перенесено из Claude)

Этот скилл содержит накопленную базу проектных заметок, разборов инцидентов, чекпоинтов и правил пользователя, перенесённую из Claude Code.

## Как пользоваться

1. Начни с индекса [references/MEMORY.md](./references/MEMORY.md) — в нём сгруппированы все темы и даны краткие резюме по каждой заметке.
2. Открывай только нужные файлы из `references/`, чтобы не перегружать контекст.

## Основные категории в `references/`

- **Правила пользователя (`feedback_*.md`)** — ключевые ограничения и уроки (пересборка образов, очистка Docker, изоляция тестов, проверка на корпусе, `ToolResult v1`, `Ollama` JSON-схемы, EMG, git stash и др.). Краткая выжимка всегда загружена в корневом `GEMINI.md`.
- **Оцифровка чертежей и CAD (`project_digitization_*`, `project_views_*`, `project_cad_*`, `index_cad_roadmap_2026_07_08.md`)** — активное направление «от видов листа», профилирование, IoU/STEP, ориентация листов, FLUX/SeedVR2, EMG.
- **AI-сотрудник «Света», веб-поиск и durable runtime (`project_agent_*`, `project_web_search_employee_plan_2026_10_28.md`, `project_hermes_takeaways_2026_10_18.md`, `project_heuristics_removed_table_set_2026_10_16.md`)** — чекпоинт плана сотрудника, E52, рецепты, spec-таблицы, память/реранкер, каталоги поставщиков.
- **Инфраструктура, модели и хост (`project_strata_*`, `project_deployment_mode.md`, `project_foreign_postgres_on_5432.md`, `project_full_test_run_host.md`, `references/host/`)**:
  - [host/gpu-vram-arbitration-ollama-comfyui.md](./references/host/gpu-vram-arbitration-ollama-comfyui.md) — арбитраж RTX 3090 между Strata, Ollama и ComfyUI.
  - [host/comfyui-ollama-vram-sharing.md](./references/host/comfyui-ollama-vram-sharing.md) — разделение VRAM между ComfyUI и Ollama.
  - [host/ollama-qwen3.8-tuning.md](./references/host/ollama-qwen3.8-tuning.md) — тюнинг Ollama (контекст, KV-кэш, anti-loop).
  - [host/root-lvm-two-nvme-storage.md](./references/host/root-lvm-two-nvme-storage.md) — устройство корневого LVM на двух NVMe.
- **Тематические архивы**:
  - [references/index_cad_roadmap_2026_07_08.md](./references/index_cad_roadmap_2026_07_08.md)
  - [references/index_studio_lora_2026_06_07.md](./references/index_studio_lora_2026_06_07.md)
  - [references/index_agent_docs_2026_05_06.md](./references/index_agent_docs_2026_05_06.md)
