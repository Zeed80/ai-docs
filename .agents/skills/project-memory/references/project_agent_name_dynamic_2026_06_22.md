---
name: project-agent-name-dynamic-2026-06-22
description: "Имя агента — динамическое из настроек (default «Света»), откат брендинга AI-DOCS для персоны (2026-06-22)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1f15ec20-9e94-415c-b0a9-4a752dc41ec0
---

Имя ассистента снова берётся из настроек агента (`BuiltinAgentConfig.agent_name`, default «Света») и обновляется в UI при изменении. Это частичный откат коммита eebc27f, который зашил «AI-DOCS» в персону.

**Why:** Пользователь: имя агента должно идти из настроек (там «Света» по умолчанию) и меняться вместе с настройкой.

## Бэкенд (default → «Света», persona-промпты динамические)
- `agent_config.py` BuiltinAgentConfig.agent_name default → «Света»; `gateway_config.py` fallback → «Света»; `aiagent/config/gateway.yml` agent.name → Света; `aiagent/prompts/base.md` → Света.
- `orchestrator.py` `_ORCHESTRATOR_SYSTEM_BASE` → шаблон `{agent_name}`, формат в `_orchestrator_system()` через `get_builtin_agent_config().agent_name`.
- `turn_router.py` `build_router_system` и `router.py` `_EMAIL_SYSTEM` — имя подставляется из `get_builtin_agent_config()` (lazy import, без циклов).

## Фронтенд (динамический хук)
- `frontend/lib/agent-name.tsx` — `AgentNameProvider` + `useAgentName()` (+`broadcastAgentName`, `DEFAULT_AGENT_NAME="Света"`). Фетчит `GET /api/ai/agent-config` (cookie auth), кэш в localStorage `agent.name`, слушает событие `agent-name:changed`. Провайдер подключён в `components/ui/client-layout.tsx`.
- Динамически (useAgentName): assistant-panel (заголовок/приветствие/плейсхолдеры), invoices «Спросить …», sidebar подпись «… · рабочее место», BottomNav таб /assistant, workspace-blocks, dashboard page.tsx, technology/new, settings (title/subtitle/footer). Settings вызывает `broadcastAgentName()` после save/reset.
- Статически вернул «Света» (вне shell / неиспользуемые): Shell.tsx (legacy), CommandPalette.tsx (не используется), ui/command-palette.tsx label.

**ВАЖНО — НЕ трогал** (это продуктовое имя приложения/APK, не персона): sidebar логотип-«AI-DOCS» (строка 550, был AI-DOCS и до брендинга), «приложение «AI-DOCS»» в settings/notifications, admin/users, qr-login, mobile/share, BiometricGate, native-bridge, PWA title в layout.tsx, ярлык APK `AI-DOCS_<версия>`.

`agent_name` — protected setting (меняется через proposal), поэтому в UI обновится после применения предложения; хук перечитывает серверную правду.
