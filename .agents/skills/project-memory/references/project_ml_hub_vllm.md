---
name: project-ml-hub-vllm
description: "ML-Hub: итоги интеграции vLLM — найденные проблемы, фиксы, тест-результаты"
metadata: 
  node_type: memory
  type: project
  originSessionId: 979fd899-0640-4cfe-bd5b-396a86077e84
---

ML-Hub (backend/app/api/local_models_api.py) поддерживает Ollama, llama.cpp, vLLM.

**vLLM запуск**: `docker compose --profile embedded-vllm up -d vllm-server`
- Порт: 11437 (host) → 8000 (container)
- Рабочая модель: `Qwen/Qwen2.5-1.5B-Instruct` (HF ID, загружается автоматически)
- GGUF (qwen35 архитектура) — НЕ поддерживается текущей версией transformers в vLLM
- `runtime: nvidia` + `deploy.resources.reservations` конфликтуют в новых Docker — нужно только одно (используем только deploy)
- `NVIDIA_DRIVER_CAPABILITIES: compute,utility` и `NVIDIA_VISIBLE_DEVICES: all` обязательны

**Критический баг и фикс — max_tokens**: vLLM возвращает HTTP 400 если `prompt_tokens + max_tokens > max_model_len`. Фикс в `_generate_json_openai_compatible()` в ollama_client.py: перед запросом получаем `max_model_len` из `/v1/models`, вычисляем `prompt_tokens_est = chars / 3.0` (3 chars/token для кириллицы), оставляем 512 токенов буфера.

**Ключевые находки тестирования**:
- vLLM 10× быстрее Ollama gemma4:e4b на CPU-bound задачах (0.6s vs 6.9s)
- 1.5B модель путает supplier/buyer INN в счетах — нужна 7B+ для корректного разграничения
- Commercial offer (Xoffmann ПРЗ2434132) правильно классифицируется как `commercial_offer`, extraction не запускается
- JPG invoice OCR через vLLM невозможно — 1.5B text-only, нужна Ollama gemma4:e4b для vision
- GPU stats доступны через Docker exec nvidia-smi в GPU-enabled контейнере (не через backend subprocess)

**Тест-файл**: `backend/tests/test_real_invoice_pipeline.py` — 39 тестов (20 unit, 11 live Ollama, 2 llamacpp, 8 vLLM, 2 GPU budget).
Запуск: `pytest -m vllm -e VLLM_URL=http://vllm-server:8000`

**Why:** Документирует реальные ограничения vLLM в production и их обходные пути.
**How to apply:** При запуске vLLM всегда проверять max_model_len и корректировать max_tokens в запросе.
