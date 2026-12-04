---
name: llamacpp-thinking-fix
description: Qwopus thinking model causes WS idle timeout — keepalive pings fix (commit a3eaadf)
metadata: 
  node_type: memory
  type: project
  originSessionId: 11732714-ee73-495c-b20b-c0a91baf3c7a
---

## Проблема (2026-05-27)

Агент показывал «Света офлайн» из-за двух причин:

1. **WS idle timeout**: Qwopus 27B — thinking model. Генерирует `reasoning_content` 200-300с
   перед ответом. В это время в WebSocket нет трафика → Traefik (default idle 180s) разрывал соединение.
   UI: `isConnected = false` → "офлайн".

2. **llamacpp 500 на 2-м ходу**: При replay tool-call истории отсутствовало поле `type: "function"`.
   Llamacpp требует `{"type":"function","id":...,"function":{...}}`.

3. **llamacpp_url в Redis**: Сохранённый конфиг имел `http://localhost:11436` (не работает
   внутри Docker). Исправлен в `_env_overrides()` через `LLAMACPP_URL` env var.

## Решение

- `_call_openai_streaming()` читает `reasoning_content` чанки → вызывает `on_thinking(chunk)`
- `AgentSession._run()` передаёт `_on_thinking` = посылает `{type:status}` каждые 15с
- Traefik: `idleTimeout=900s`, `readTimeout=0`, `writeTimeout=0`
- Tool calls: добавлен `"type":"function"` в normalized_tool_calls

## Результат

Агент отвечает с keepalive-пингами каждые 15с, WS не разрывается.
Время ответа: ~66с (простой), ~177с (с tool use). Коммит a3eaadf.

**Why:** thinking model при наличии 15 tools-capabilities думает 150-300с.
**How to apply:** Если агент снова "офлайн" — проверить llamacpp slots и логи;
если reasoning_content идёт без content — это нормально для thinking model.

[[llamacpp-integration]]
