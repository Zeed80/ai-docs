# Repository Guidelines

## Project Structure & Module Organization
This repository is the production AI Manufacturing Workspace (AI Docs). The sources of truth are [`CLAUDE.md`](./CLAUDE.md), [`GEMINI.md`](./GEMINI.md), [`docs/audit-2026-12/00-executive-summary-and-roadmap.md`](./docs/audit-2026-12/00-executive-summary-and-roadmap.md), and [`CAD_DIGITIZATION_AUDIT.md`](./CAD_DIGITIZATION_AUDIT.md). Contributors should keep product, architecture, and delivery changes aligned across those files.

The target implementation structure is:
- `backend/app/` for FastAPI code (`api/`, `domain/`, `tasks/`, `ai/`, `db/`)
- `frontend/app/` for Next.js routes and pages
- `frontend/components/` for shared React UI
- `aiagent/` for prompts, skills, and scenarios
- `infra/` for `docker-compose`, Traefik, and deployment scripts

## Build, Test, and Development Commands

### Делегирование разработки и экономия квот

По прямому поручению пользователя выполнять разработку и закрытие аудита в режиме
оркестрации «сеньор + модель-исполнитель»: главный агент — сеньор/оркестратор, ограниченную реализацию
поручать более лёгкой модели через штатных подагентов с явным параметром модели (НЕ `inherit` на тяжёлой модели), затем независимо проверять `git diff`, инварианты и тесты:
- **В среде Antigravity (`invoke_subagent` — прямое разрешение владельца на выбор `Model`):**
  - `Model: "flash_lite"` (`TypeName: "research"`) — только простые read-only задачи: поиск файлов/символов/номеров строк, сбор ссылок и кратких сводок (максимум 2 параллельно; не поручать `flash_lite` код, тесты или ревью).
  - `Model: "flash"` (уровень Neon, один пишущий подагент с `EnableWriteTools=true, EnableSubagentTools=false`) — исполнитель по умолчанию для кодинга, миграций, UI-правок и запуска целевых тестов по готовому ТЗ.
  - `Model: "pro"` (уровень Carbon) — только сам главный оркестратор либо точечная одиночная эскалация сложной транзакционной/CAD/security-логики после разбора причины. **Запрещено** запускать пачку параллельных подагентов с `Model: "inherit"` или `"pro"`.
- **В среде Codex:** для кодинга по умолчанию исполнитель `gpt-5.6-terra`, для сложной реализации и эскалации — `gpt-5.6-sol` (`fork_turns=none`), `gpt-5.6-luna` — только для простых read-only задач (не поручать Luna код, тесты, исправления или review; при недоступности Sol/Terra не заменять их Luna и не наследовать дорогую модель молча).

Только главный агент делегирует, принимает изменения, выполняет deploy и commit. Подагенты не создают
новых подагентов. Один пишущий исполнитель по умолчанию, максимум два цикла правок
до разбора причины/эскалации. Этот режим не расширяет доступ и не отменяет запрет push.

### Проверки

SQL-table HTTP recipient budget handoff (E21.2b8): `python3 -m pytest backend/tests/test_work_budget_http_recipient.py backend/tests/test_work_budget_tools.py backend/tests/test_chat_checkpoints.py backend/tests/test_work_budget_work_orders.py -q` в изолированной testcontainers БД. Пилот поддерживает только direct catalog POST SQL-table и Ollama; generic capability SQL-table пока fail-closed. Подпись/service key/actor проверяются даже при AUTH_ENABLED=false.

Direct durable Ollama text helpers (E21.2b7): `python3 -m pytest backend/tests/test_work_budget_direct_text.py backend/tests/test_work_budget_airouter.py backend/tests/test_work_budget_provider.py backend/tests/test_durable_chat.py -q` в изолированной testcontainers БД. Planner/verifier профили ниже запускать отдельно. HTTP recipient и standalone callers этим не мигрированы; finite token/cost caps без bounds остаются fail-closed.

AIRouter durable Ollama attempts (E21.2b6): `python3 -m pytest backend/tests/test_work_budget_airouter.py backend/tests/test_work_budget_provider.py backend/tests/test_durable_chat.py -q` в изолированной testcontainers БД. Другие bound provider/task/image paths пока fail-closed; token/cost и полная E21 не завершены.

Headless retirement и AgentTask atomic intake (E21.2b5): `python3 -m pytest backend/tests/test_work_budget_headless.py backend/tests/test_agent_control_plane.py backend/tests/test_agent_cron_dispatch.py -q` в изолированной testcontainers БД. Non-durable `agent_turn` намеренно недоступен.

Актуальный план доработок и аудита: `docs/audit-2026-12/00-executive-summary-and-roadmap.md` (поставка E00–E52 завершена 2026-10-16; исторические планы и покарточные отчёты вынесены из репозитория в локальный архив).
Проверять DAG, неизменяемые ограничения и Definition of Done;
security gates не отменяются. Не считать существующий WIP проверенным.
Начальный employee corpus/изоляция (R0): `python3 -m pytest backend/tests/test_employee_eval_harness.py backend/tests/test_work_budget_ledger.py backend/tests/test_work_order_lease.py -q`.
Расширенная R0-приёмка: тот же профиль плюс `backend/tests/test_action_receipts.py backend/tests/test_work_budget_tools.py backend/tests/test_chat_checkpoints.py` (отдельная test DB, не production).
Атомарная квитанция получателя (пилот task_propose): `python3 -m pytest backend/tests/test_action_receipts.py -q`.
Read-only сверка AgentTask по квитанции (E00): тот же набор и `backend/tests/test_chat_action_journal.py`.
Проверки границ и разрешений: `python3 -m pytest backend/tests/test_agent_execution_boundary.py backend/tests/test_agent_delegations.py -q`.
Общий бюджет и physical streaming provider attempts (E21.1/E21.2a): `python3 -m pytest backend/tests/test_work_budget_ledger.py backend/tests/test_work_budget_provider.py backend/tests/test_durable_chat.py -q`.
Вложенные physical HTTP attempts, shared last-slot и сохранение результата при settlement failure (E21.2b1): `python3 -m pytest backend/tests/test_work_budget_tools.py backend/tests/test_chat_checkpoints.py backend/tests/test_durable_chat.py -q`.
Generic capability HTTP attempts и durable recipient evidence (E21.2b2): `python3 -m pytest backend/tests/test_work_budget_work_orders.py -q`. Запускать этот профиль отдельным процессом: старые ledger/lease тесты используют общие session fixtures и глобальные выборки.
Semantic verifier direct Ollama, detached snapshot/fence и stale/cancel gates (E21.2b3): `python3 -m pytest backend/tests/test_work_budget_verifier.py -q` отдельным процессом с чистой БД. Прочие providers для этого verifier пока fail-closed.
Detached planner direct Ollama, API fresh ledger и scheduler fence (E21.2b4): `python3 -m pytest backend/tests/test_work_budget_planner.py -q` отдельным процессом с чистой БД. Budget stop не создаёт fallback и не запускает `run_now` executor.
Пилот долговечного чата: `python3 -m pytest backend/tests/test_durable_chat.py backend/tests/test_work_order_checkpoint.py -q`.
Снимки исполнения и одноразовое продолжение после подтверждения владельца: `python3 -m pytest backend/tests/test_chat_checkpoints.py -q`.
Журнал логических действий, наблюдения владельца и миграция: `python3 -m pytest backend/tests/test_chat_action_journal.py -q`.
Безопасность транспортных повторов: `python3 -m pytest backend/tests/test_tool_transport.py backend/tests/test_chat_checkpoints.py -q`.
UI долговечного чата: `npm test`; браузерная проверка с подставным API — `PLAYWRIGHT_MOCK_API=1 npx playwright test tests/e2e/durable-chat.spec.ts --project=chromium` в `frontend/`.
UI журнала и наблюдений: `npx vitest run tests/unit/action-journal.test.tsx`; `PLAYWRIGHT_MOCK_API=1 npx playwright test tests/e2e/chat-action-journal.spec.ts --project=chromium` в `frontend/`.
CAD API / Native FreeCAD / Agent (`cad_agent`, `cad_agent_2d`) юнит-тесты и корпусной харнесс: `backend/.venv/bin/python -m pytest backend/tests/ai/test_cad_api_constructor.py backend/tests/ai/test_cad_native.py backend/tests/ai/test_feature_kind_boundary.py backend/tests/ai/test_cad_body_placement.py backend/tests/ai/test_cad_digitization_type.py backend/tests/ai/test_cad_agent_loop.py backend/tests/ai/test_cad_agent_resume.py backend/tests/ai/test_cad_agent_perception.py backend/tests/ai/test_cad_agent_build_verify.py backend/tests/ai/test_cad_methods_library.py backend/tests/ai/test_cad_agent_product.py backend/tests/ai/test_cad_agent_2d.py backend/tests/test_cad_digitize_bench.py infra/cad-freecad-runner/test_runner.py -q`, `make cad-kernel-smoke`, `make cad-runner-smoke`, `make emg-regression`, UI-спеки `PLAYWRIGHT_MOCK_API=1 npx playwright test tests/e2e/cad-native-engine.spec.ts tests/e2e/cad-agent-engine.spec.ts tests/e2e/cad-agent-2d.spec.ts --project=chromium` в `frontend/`; единый корпусной бенчмарк — `backend/scripts/cad_digitize_bench.py --method cad_api|cad_native|cad_agent|flat_svg|cad_agent_2d --split dev|holdout --tag <name>` (артефакты в `data/cad-bench/<tag>/`).
Проверка frontend: `npm run typecheck` в `frontend/`. Перед выдачей изменений:
`make prod-build`, затем `curl -k https://localhost/health` из корня проекта.
Planned local workflow:
- `make dev` starts the full stack
- `make test` runs unit, API, and integration tests
- `make e2e` runs Playwright end-to-end coverage
- `make regression` checks extraction quality
- `make agent-test` validates AiAgent scenarios against mock skills

If you add real code, keep command examples in this file and the planning docs synchronized.

## Coding Style & Naming Conventions
Write documentation and contributor discussion in Russian. Keep code, identifiers, and code comments in English. Use clear module boundaries: AiAgent for planning/orchestration, FastAPI for data and async work, Next.js for UI.

Prefer:
- `snake_case` for Python modules and functions
- `PascalCase` for React components and Pydantic models
- feature-focused filenames such as `style_matching.py` or `supplier_profile.tsx`

Formatters and linters (`ruff`, `ruff-format`, `ESLint`, `TypeScript`, `Vitest`) are enforced via `.pre-commit-config.yaml`.

## Testing Guidelines
The planned stack is `pytest` for backend logic and API tests, plus Playwright for keyboard-first UI flows. Place backend tests under `backend/tests/` and frontend E2E specs under `frontend/tests/e2e/`.

Name tests after the behavior under test, for example `test_invoice_duplicate_detection.py` or `inbox-review-streak.spec.ts`.

## Commit & Pull Request Guidelines
Use short imperative English commit subjects such as `Add invoice anomaly schema` or `Humanize agent tool progress labels`.

Pull requests should include:
- a concise problem/solution summary
- links to the relevant plan section or issue
- screenshots or terminal output for UI, API, or workflow changes
- notes on new commands, env vars, or approval gates

## Security & Configuration Tips
Follow the documented rule: confidential OCR and extraction stay local. Do not commit secrets, production credentials, or real customer documents. Treat approval gates and auditability as non-optional design constraints.
