# Динамический каталог моделей Strata

Каталог семейств и вариантов больше не задаётся статическими `FAMILIES`/`QUANTS`
в коде. Источник — официальный MCP `strata_models` **установленного** образа
Strata. Список перечитывается после установки/обновления образа, при смене image
на старте backend и вручную кнопкой «Перечитать каталог». Кнопка не проверяет и
не устанавливает новый релиз.

## Хранение и обновление

- `strata_catalog_snapshots` хранит неизменяемые versioned JSON snapshots с
  source/image revision и SHA-256. Redis — только hot cache; после его очистки
  каталог восстанавливается из Postgres.
- `strata_official_catalog.v1.json` — offline snapshot для первого запуска и для
  просмотра каталога до установки сервера. Снимок `official-v0.2.20` содержит
  10 семейств и 50 вариантов: 9 актуальных семейств с 44 вариантами плюс
  исторический DeepSeek с 6 вариантами.

| Семейство | Вариантов в 0.2.20 | Профиль приложения |
|---|---:|---|
| Qwen3.8-Flash-Next | 4 | `flash_next_pack` |
| Qwen3.8-Flash-Next Swift 1.5 | 3 | `flash_next_pack` |
| Qwen3.8-Coder-Next | 1 | `flash_next_pack` |
| Unsloth Qwen3.8-Flash-Next | 12 | `unsloth_budget` |
| Qwen3.6-35B-A3B | 3 | `qwen36_own` |
| Qwen3.8-Flash-Next Gyro | 2 | `gyro_gguf` |
| Qwen3.8-Flash-Next NVFP4 | 3 | `nvfp4_pack` |
| Hy4-Flash | 3 | `hy4_shape` |
| Inkling-2-Mini | 13 | `inkling_shape` |
| DeepSeek V4.1 Flash | 6 | исторический, read-only |

DeepSeek отсутствует в downloadable-каталоге актуального релиза. Подписанный feed
0.2.20 содержит только его engine packages, а не скачиваемые варианты модели,
поэтому записи сохранены как `origin=retired`, `upstream_present=false`,
`available=false`. Кнопка скачивания для них отключена; неподтверждённый DeepSeek
Coder в каталог не добавляется. При обновлении backend bundled snapshot также
добавляет в существующий durable-каталог отсутствующие curated/retired записи и
переводит ранее обнаруженные unknown-семейства на подтверждённые профили;
записи, которых нет в bundled file, при этом не помечаются снятыми с публикации. Состав bundled
snapshot не означает, что более старая установленная Strata уже умеет скачивать
все новые варианты: `min_version` и preflight выполняются установленной версией.

- Refresh выполняется под process-local и Redis lock, сохраняет snapshot и
  family-level `ModelCatalogRuntimeEntry` в одной транзакции. После commit
  обновляются cache и runtime overlays. При ошибке остаётся last-known-good.
- Исчезнувшие из upstream записи получают `origin=retired` и
  `upstream_present=false`; история, установленные файлы, selected model, slots,
  revisions и GPU owner не меняются.

MCP выполняется в одноразовом контейнере того же image без GPU и сети, с
read-only root и `/data`. Upstream не передаёт приложению shell args, env,
произвольные paths, image refs или download URLs.

## Поддерживаемые и read-only записи

Прежние variant IDs, `setup_id`, `catalog_key`, `served_name`, env и пути не
меняются. Новые варианты известных runtime profiles доступны к полному
lifecycle; перед первым скачиванием выполняется официальный
`strata launch --plan ... --output json`, который ничего не запускает.

Новое семейство отображается как `candidate/discovered` с
`capabilities_unknown=true`, но остаётся read-only, пока приложению не добавлен
подтверждённый runtime profile. Vision/tools не наследуются от Qwen, а перенос
слотов и действия download/load/delete блокируются fail-closed.

Для семейств, которые прежний backend сохранил как unknown, разрешён только
явно закодированный переход `unknown → curated supported`: подтверждённый bundled
profile восстанавливает стабильные identity и включает lifecycle. Для уже
поддерживаемых семейств identity и runtime/disk profiles остаются immutable.

Правила ресурсов зависят от семейства:

- Gyro использует официальный `mem_total`: проверяется сумма ОЗУ и VRAM.
- NVFP4/NVFP4-NVIDIA — готовые packs; NVFP4-QAD дополнительно резервирует 110 GB
  на prepare. Размер expert arena повторно к download size не прибавляется.
- Hy4 и Inkling используют собственный shape engine: generic low-RAM,
  resident-budget и conversation-cache flags в их run config не записываются.
  Контекст side-download приводится к ближайшему меньшему значению из списка
  целевого семейства: например, запрос с 256K от Swift для Hy4 становится 128K,
  а не отклоняется после official preflight. У Inkling допустимы только
  официальные значения parallel `1/4/8/32/64`. Hy4 обслуживает один запрос,
  поэтому его `parallel` удаляется из run config. Для обоих shape engines
  entrypoint выставляет официальный `STRATA_NO_AUTO_CONVERSATION_CACHE=1`:
  serve 0.2 иначе сам добавляет generic cache-флаги уже после очистки run config,
  и Hy4 завершается с `unknown arg --conversation-cache-mib`. Очистка применяется
  и к install-config, и к `/data/state/strata/launch/docker.json`: старые значения
  удаляются как из `args`, так и из `user_args`, который official launcher заново
  объединяет при каждом старте. Активные значения managed-флагов записываются
  только в `args`, чтобы это объединение не создавало дубликаты; посторонние
  ручные параметры `user_args` сохраняются.
  Прогресс скачивания для shape
  variants считается по файлам с идентификатором варианта в общем каталоге
  семейства; соседние variants и общие Engram-файлы в размер не включаются.
- `min_version` описывает требуемую версию сервера Strata, а `engine_min` —
  версию engine; эти требования не смешиваются.

Unknown `aiw.env` больше не заменяется молча на `IQ2_XS`: status возвращает
`known=false`, `served_catalog_key=null`, `ram_plan=null`. Неизвестные локальные
run configs видны как `legacy__…`/`origin=orphan`; приложение их не загружает и
не удаляет.

## Lifecycle

Скачивание по-прежнему идёт в отдельном installer container и не меняет выбранную
модель или GPU owner. Остановка допускает resume. Retired not installed нельзя
скачать заново; retired installed можно загрузить при совместимой версии.
Кнопка «Загрузить» у скачанной модели выполняет переключение сразу, без отдельного
экрана подтверждения; связанные назначения переходят на её семейство одной ревизией.

Удаление на Strata 0.2 использует официальный `strata_remove`: сначала
`confirm=false`, затем `confirm=true` после подтверждения оператора. В Docker MCP
получает явные `root=/data/install` (run configs) и `src=/opt/strata/terminal`;
его default root указывал бы на исходники и не находил установленные модели.
Backend не интерпретирует и не исполняет paths из removal plan. Для legacy 0.1
сохранён filesystem fallback только для curated layout с containment/symlink checks.
Selected/downloading/orphan/unsupported записи удалять нельзя: для удаления selected
модели сначала загрузите другую скачанную.

API: `POST /api/local-models/strata/catalog/refresh` (admin); 409 — параллельный
refresh, 422 — невалидный каталог, 502 — локальный source недоступен.

## Поддержка v0.2.26+, Qwen4, Ling-3.2, Project Maya и сборка из исходников

- **Сборка Strata без готового образа (из исходников или из signed feed)**:
  - Если релиз (например `v0.2.26`) опубликован с подписанным `strata-feed.json` + `strata-feed.json.sig` без готового GHCR-образа, `strata_lifecycle` автоматически собирает runtime-образ из проверенных feed-пакетов (включая все shape-движки: `hy4`, `inkling2`, `ling32`, `q4_lite`).
  - По желанию пользователя в UI («Движки → Собрать из исходников (без готового образа)» + поле `CUDA arch`, например `86`) либо через `POST /api/local-models/strata/server` / `POST /api/local-models/strata/update` с `{"from_source": true, "archs": "86"}` Strata компилируется целиком из исходников GitHub (`tools/docker/Dockerfile.src` с `BUILD_LING32=1` + компиляция `q4_lite` — `strata` и `strata-q4-lite`).
- **Обновление Project Maya**:
  - Сборочный контейнер подключается одновременно к `{project}_app` (доступ в интернет/DNS для `apk`/`git`/`pip`) и `{project}_docker_control` (`docker-socket-proxy:2375`).
  - `docker-socket-proxy` разрешает `POST /session` и `POST /grpc*` для Docker BuildKit (ccache cache mounts) при сохранении блокировки админ-эндпоинтов (`/swarm`, `/nodes`, `/secrets`, `/configs`, `/plugins`, `/distribution`, `/auth`).
  - Пересоздание контейнера Maya выполняется атомарно через временное переименование `-retired-` с откатом при ошибке; старые образы `ai-workspace/project-maya:*` очищаются после успешного обновления; в образ дополнительно компилируются опциональные CUDA-движки (`maya-hy4`, `maya-ik2`, `maya-ling`); в хуке освобождения VRAM ComfyUI (`before_load`) для Maya используется `/opt/maya/.venv/bin/python`.
- **Автоматическая очистка мусора после сборок Strata и Project Maya**:
  - Внутри сборочных контейнеров стоит `trap 'rm -rf /src ...' EXIT` (даже при ошибке временные исходники и пакеты не занимают слой контейнера), а в stage-слоях `Dockerfile.aiw-src` и Maya удаляются промежуточные каталоги `/build` после упаковки бинарей.
  - Для исходных сборок Strata добавлен BuildKit `ccache` cache mount (`id=strata-src-ccache`), ускоряющий повторную компиляцию.
  - После `_finish()`, `prepare`, `dismiss_job()`, `uninstall()` и при старте backend (`resume()`) автоматически удаляются старые теги `ai-workspace/strata:*` и `ai-workspace/project-maya:*` (с защитой активного образа и `:current`), висячие `<none>` образы (`dangling=true`), одноразовые BuildKit-контексты (`source.local`), промежуточные слои (`regular`) и кэш старше 168 ч (при сохранении свежего `exec.cachemount` `ccache` и всех образов/контейнеров остановленных сервисов стека).
- **Динамический каталог (Strata + Project Maya)**:
  - В bundled-каталог (`strata_official_catalog.v1.json`) добавлены `qwen4-35b-a3b` (`Compact`, `Balanced`, `Ultra`, `UD-IQ3_XXS`, `UD-IQ4_XS`, `UD-Q4_K_XL`), `ling-3.2-air` (`SQ-96`), новые GGUF-варианты `hy4-flash` / `inkling-2-mini` и расширенные кванты Project Maya (`glm-maya-m-derisked`, `glm-maya-l`, `deepseek-v4.1-flash-maya-m`, `maya_hy4`, `maya_ik2`).
  - Новые официальные семейства Strata из `strata_models()` с валидными размерами динамически получают рабочий профиль (`generic_shape` / `qwen36_own` / `gyro_gguf`) вместо блокировки в `unknown`; семейства без валидных метаданных остаются fail-closed (`unknown`, read-only).
  - При обновлении каталога и после обновления Project Maya дополнительно выполняется read-only инспекция `/opt/maya/tools/maya_quants.py` в установленном образе Maya.
- **Оптимальные настройки моделей и кэширование популярных агентов**:
  - Strata (основной движок и Qwen4 GGUF): по умолчанию включены `--prompt-cache-spread` (геометрические чекпоинты промпта при сжатии/откате истории, 0 доп. ОЗУ), 8 слотов кэша разговоров с порогом `--conversation-cache-min-tokens 2048`, а также `env_to_user: true`, `effort_position: "end"` и `anthropic_thinking: "on_request"` для стабильных KV-префиксов в Claude Code, OpenCode и AI Docs («Света»).
  - Qwen4-35B-A3B: контекст по умолчанию `131072` (до `512K` на `.strata`, до `1M` на Unsloth GGUF), `--kv int8`, `effort: "high"` (`off|low|high|xhigh`), MTP-драфтер `auto`, опциональный 2-step `Loop` (`qwen4_loop` + `loop_direct_t1`).
  - Project Maya: в entrypoint по умолчанию выставляются `MAYA_GLM_SLOTS=4`, `MAYA_GLM_PREFIX_CUT=1`, `MAYA_GLM_ROLE_STOP=1`, `MAYA_DS4_SLOT_KEEP=1`, `IK2_CHECKPOINTS=2048`, `IK2_SESSION_CACHE_GB=4`, `--kv-streaming on` для GLM, а хук `before_load` (ComfyUI) использует `/opt/maya/.venv/bin/python`.
- **Движок Seppia (`sfumato-ai/seppia`)**:
  - Bare-metal C++20/CUDA движок (0 Python в рантайме) добавлен третьим GPU-движком (`engine = "seppia"`) наравне со Strata и Project Maya в «Модели → Провайдеры».
  - Установка с вкладки «Движки»: по умолчанию скачивается официальный prebuilt-бинарник (`cu134` для CUDA 13 / `cu128` для CUDA 12) с обязательной проверкой `SHA256SUMS.txt`; при включении чекбокса «Собрать из исходников» компилируется из GitHub-тега с BuildKit `ccache` (`id=seppia-src-ccache`) под заданный `CUDA arch` (`86` для RTX 3090).
  - Разделяет со Strata и Project Maya том `strata_data` (`/data/Strata-data/models/`), дополнительный NVMe (`/mnt/scratch-nvme`) и LAN-порт `8090` (взаимоисключающе на GPU 0). Стандартные совместимые GGUF/mmproj веса (`Qwen4-35B-A3B`, `NemoChonk-Nano-95B-A7B` Unsloth GGUF, `Inkling-2-Mini`, `Qwen3.6-35B-A3B`) проверяются по заголовку GGUF (стандартные имена тензоров `token_embd.weight`/`blk.*` и совместимый с `llama-jinja` шаблон чата), автоматически определяются как установленные без повторного скачивания и защищены от случайного удаления. Проприетарные пакеты `mw00/*-Maya-GGUF` (нестандартные имена тензоров / шаблоны) остаются в Project Maya.
  - Выгрузка VRAM перед ComfyUI/LoRA и по простою (`idle_unload_s`) выполняется через `POST /admin/models/unload` (контейнер остаётся в памяти и автоматически подгружает модель при следующем запросе через `ModelRouter::acquire`).
  - На RTX 3090 entrypoint принудительно передаёт `--vision` + `--vision-path`, когда включён Vision (профиль `3090` по умолчанию отключает vision), а для `Inkling-2-Mini` GGUF без внешнего `DFlash2` выставляет `--drafter none`.

## Проверки

```bash
python3 -m pytest \
  backend/tests/test_strata_catalog.py \
  backend/tests/test_strata_catalog_source.py \
  backend/tests/test_strata_provider.py \
  backend/tests/test_strata_lifecycle.py \
  backend/tests/test_model_runtime_durability.py \
  backend/tests/ai/test_model_registry.py -q

cd frontend
npm run typecheck
PLAYWRIGHT_MOCK_API=1 npx playwright test \
  tests/e2e/strata-gpu-switch.spec.ts --project=chromium
```

Живые скачивания, обновление Strata и удаление тестового variant выполняются
только после отдельного подтверждения объёма и цели. Production-модели для
проверки не удаляются.
