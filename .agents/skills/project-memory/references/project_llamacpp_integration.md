---
name: llamacpp-integration
description: "llama.cpp как дополнительный локальный AI-бэкенд — полная интеграция, UI управления моделями, поиск HF/ModelScope"
metadata: 
  node_type: memory
  type: project
  originSessionId: 11732714-ee73-495c-b20b-c0a91baf3c7a
---

# llama.cpp интеграция (2026-05-26..27)

Реализована полная интеграция llama.cpp server как второго локального AI-провайдера наряду с Ollama.

**Коммиты:** `6fbe3bf`, `3595a95`, `0e0541b`, `9cc12d5`, `fa3ab95`

## Ключевые файлы

| Файл | Назначение |
|------|-----------|
| `infra/docker-compose.yml` | llama-server сервис (profile: embedded-llamacpp), volume llamacpp_models |
| `backend/app/api/llamacpp_api.py` | ~580 строк — полный API (status, config, tokens, search, download, models) |
| `backend/app/config.py` | llamacpp_url, llamacpp_model, llamacpp_ctx_size, llamacpp_kv_cache_type, llamacpp_n_gpu_layers, llamacpp_parallel, llamacpp_flash_attn |
| `backend/app/ai/schemas.py` | ProviderKind.LLAMACPP добавлен |
| `backend/app/ai/router.py` | llamacpp → OpenAICompatibleProvider |
| `frontend/app/settings/llamacpp/page.tsx` | 4 вкладки: Поиск/Локальные/Настройки/Токены |
| `frontend/app/settings/layout.tsx` | ссылка "llama.cpp" в навигации настроек |
| `frontend/app/settings/page.tsx` | карточка llama.cpp в секции моделей |
| `frontend/components/ui/command-palette.tsx` | команда llamacpp в палитре |

## Технические детали

- **Volume**: `llamacpp_models` монтируется в `llama-server:/models` и `backend:/llamacpp-models`
- **API-only mode**: server стартует без `--model` если GGUF нет (healthcheck = `{"status":"ok"}`)
- **Split GGUF**: файлы из нескольких частей группируются — только часть 1 отображается с суммарным размером
- **Flash-attn**: в новом llama.cpp требует значение `--flash-attn on` (не просто флаг)
- **ModelScope search**: требует токен авторизации — без токена возвращает 401 с подсказкой
- **HuggingFace search**: работает без токена (но токен нужен для приватных/gated моделей)
- **KV-cache flags**: `--cache-type-k` и `--cache-type-v` (заменили старый `--kv-cache-type`)

## Модели

- Gemma 2 2B-IT Q8_0 (2GB) — скачана и загружена в llama-server
- Путь в volume: `/llamacpp-models/gemma-2-2b-it-Q8_0.gguf`
- Генерирует на русском, 4 параллельных слота, ctx=2048/slot (8192 total)

## Известные особенности

- Три конкурентных pytest процесса замедляют регрессионные тесты (~7c/тест)
- `test_bulk_ingest_all_invoices_no_server_errors` — самый долгий тест (153 файла, ~18 мин)
- `test_ingest_batch_sequential_50_files` и `test_ingest_source_channel_preserved` — падали при параллельном запуске тестов (backend restart), в изоляции должны проходить

**Why:** Пользователь хотел дополнительный AI-бэкенд без Ollama, с возможностью загрузки произвольных GGUF-моделей прямо из интерфейса.

**How to apply:** При работе с AI-роутингом — проверять что ProviderKind.LLAMACPP есть в перечислении. При настройке llama-server — помнить что `--flash-attn on` (не флаг), `--cache-type-k/v` (не `--kv-cache-type`).
