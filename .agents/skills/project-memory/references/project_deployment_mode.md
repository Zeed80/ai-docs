---
name: project-deployment-mode
description: Prod overlay всегда используется — дев не используется; правильная команда запуска стэка
metadata: 
  node_type: memory
  type: project
  originSessionId: 8331203c-f672-4306-afec-ad291b8e8a1d
---

Стэк работает в **production-режиме** на домене `ptsai.ru`. Dev-режим не используется.

**Правильная команда запуска:**
```bash
docker compose -f infra/docker-compose.yml -f infra/docker-compose.prod.yml --env-file infra/.env up -d
```

**Why:** Данные живут в prod-базе. При запуске только с `docker-compose.yml` (dev) Traefik поднимается без HTTPS/TLS, WebSocket на wss:// не работает, и данные из prod-тестирования становятся недоступны.

**How to apply:** Всегда использовать prod-оверлей при пересборке и перезапуске стэка. Никогда не запускать только `docker-compose.yml` без prod-оверлея.

**Traefik конфиг prod:**
- `infra/traefik/traefik.prod.yml` — HTTPS, Let's Encrypt, HTTP→HTTPS redirect
- `infra/traefik/prod/routes.yml` — роуты с `[web, websecure]` entrypoints + TLS
- `infra/.env` содержит `TRAEFIK_DOMAIN=ptsai.ru` и `TRAEFIK_ACME_EMAIL=zeed@yandex.ru`
