---
name: project-model-apex-2026-06
description: "Основная модель с 2026-06-12 — Qwen3.6-35B-A3B APEX:Compact (worker/orchestrator/builder), fast и auditor пустые"
metadata: 
  node_type: memory
  type: project
  originSessionId: 942c3b12-adbf-46eb-981f-217db10d589a
---

С 2026-06-12 основная модель отдела ИИ — `fredrezones55/Qwen3.6-35B-A3B-APEX:Compact` (MoE 35B/3B-active, квант APEX 17GB, с vision mmproj). Назначена через PATCH /api/ai/agent-config как worker/orchestrator/builder/model; в реестре — `qwen3_6_35b_apex_ollama`, первая в chain orchestrator_planning. Связано: [[project-agent-refactor-2026-06]], [[project-live-verification-2026-06-12]].

Бенч на проде (RTX 3090): 135 tok/s decode — БЫСТРЕЕ qwen3.5:9b (106) при качестве 30B+; на тесте «счёт с НДС» 9B ошиблась в сложении, APEX и gemma4:31b (32 tok/s) — верно.

**Why:** «один мозг без свопов» — у хоста OLLAMA_MAX_LOADED_MODELS=1, OLLAMA_MAX_QUEUE=64 (поднят с 8, drop-in override): отдельная fast_model/auditor_model вызывала бы 17GB-свопы. fast_model=null, auditor_model=null (semantic-аудит = диагностика worker'ом только при провале механического). ИЗВЛЕЧЕНИЕ ТОЖЕ НА APEX (model_ocr/model_vlm/model_reasoning в ai_config, PATCH /api/ai/config): регресс на 38 реальных счетах — APEX и БЫСТРЕЕ 9B (7:21 vs 8:00), и точнее: OCR 0.988 vs 0.877, micro 0.987 vs 0.948, идеальных 34/38 vs 21/38 → доля ручных проверок 45%→10.5%. Боевой документ: ingest→auto-approved за 6с, conf 0.97. Система полностью на одной модели — свопов нет вообще. Qwen-Image-Edit-2511 (ComfyUI, GGUF ~12GB на Ampere) совместим: KEEP_ALIVE=10m выгружает LLM, перезагрузка APEX ~9–30с.

**How to apply:** при смене моделей помнить: worker/builder принимают ollama-теги напрямую, а планировщик матчит только КЛЮЧИ реестра (`_registry_model_name`) — новую модель добавлять в model_registry.yaml (файл запечён в образ → пересборка backend+воркеров). T-pro-it-2.0 (32B, №1 на MERA) — альтернатива для чисто текстового русского, но dense и в 4 раза медленнее.
