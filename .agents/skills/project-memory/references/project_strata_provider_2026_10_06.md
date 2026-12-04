---
name: project-strata-provider-2026-10-06
description: Strata (Qwen3.8-Flash-Next 125B MoE) добавлен как kind strata; GPU переключается Ollama⇄Strata; IQ3_S установлен; найден дефект сохранения слота ocr_large
metadata:
  node_type: memory
  type: project
  originSessionId: 10dca046-eedb-427e-a166-65838105b6f1
  modified: 2026-10-06T09:13:37.333Z
---

2026-10-06: провайдер Strata (github.com/Niko1221/Strata, коммит 1735d647) — сервис compose `strata` (profile strata, образ `ai-workspace/strata:1735d64`, sm_86), том `strata_data` (IQ3_S: 79 ГБ модель + 49 ГБ пак экспертов + 6,5 ГБ MTP — пак в download-цифрах Strata НЕ учтён). На 59 ГБ ОЗУ + 3090 setup сам включает low-RAM: GPU держит ~36% экспертов, ~32 ГБ в ОЗУ; под нагрузкой занято 43 ГБ ОЗУ и 23,7 ГБ VRAM. Загрузка с тёплого кэша ~30 с.

Живой замер: текст 1,6 с, счёт с картинки 3,4 с (номер/дата верны), вызов инструмента агентом 1,8 с. Имя модели сервера `qwen3.8-flash-next-iq3_s`, но принимается любое — каталог держит общее `qwen3.8-flash-next`.

Владелец переключил GPU на Strata (2026-10-06). Добавлено: выгрузка по простою 300 с (`idle_unload_s`+`before_load` → ComfyUI /free, повторная загрузка ~39 с), порт 8090 в LAN с ключом, бюджетные пути E21 приняли `strata`.

Живые находки второго захода: (1) durable-ход блокировался `airouter_provider_path_unsupported` — бюджет знал только ollama; (2) верификатор читает `engineering_reasoning`, у которого нет слота, и шёл НАПРЯМУЮ в GPU-Ollama рядом со Strata — переключение теперь переносит и задачи без слота; (3) celery-воркеры — отдельные образы: пересобирать вместе с backend, иначе смоук проверяет старый код; (4) тесты OCR с хоста ходят в живой localhost:11434 и грузят модели в Ollama — не путать с утечкой из приложения (смотреть адрес в `journalctl -u ollama`).

**Why:** Strata занимает GPU целиком, рядом с GPU-Ollama Ollama молча уходит в ОЗУ, где живут эксперты Strata.
**How to apply:** любой новый путь вызова Ollama/Strata должен звать `gpu_runtime.check_call`; прямые помощники `ollama_client` (generate/chat/chat_with_images/generate_json) и OCR в extraction.py теперь проверяют замок; вне него остались lora_dataset (под замком LoRA) и прогрев model_lifecycle (пропускается при owner=strata). Слоты, делящие хранилище (ocr_fast/ocr_large = одна цепочка invoice_ocr), требуют двухпроходного возврата. Дефект: `_persist_slot_durable` не сохранял ocr_large («invoice_ocr (запасная)» не AITask) → hydrate откатывал назначение молча и на обычном экране — исправлено. См. [[feedback-silent-losses-are-the-expensive-bugs]].

**2026-10-16, замер памяти (0.1.43.1, IQ3_XXS):** обычно 43–44 ГБ RSS, ~52 ток/с. `--mmap-experts`
(флаг в args конфига /data/config/strata-iq3_xxs.json) → 27 ГБ, ~28 ток/с (вдвое медленнее) — владелец
отказался. Кэш разговоров 2 ГиБ почти ничего не даёт сразу. RESIDENT_BUDGET_GIB к IQ3_XXS не относится.
