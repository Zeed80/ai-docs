---
name: feedback_browser_verify_iframe_csp
description: "Для iframe-embedding/CSP-чувствительных фич — httpx-тесты дают ложную уверенность, нужен реальный браузер (Playwright)"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 1894f979-fd1a-4337-bf23-7f3e40e6d7fa
---

При встраивании стороннего UI в iframe (или любой фиче, где важны CSP/
X-Frame-Options/rate-limit на уровне браузера) — httpx-based backend-тесты
и curl-проверки НЕ ловят целый класс реальных блокировок: CSP (inline-script,
eval, wasm, blob-workers, frame-src), X-Frame-Options, browser-side rate
limiting поведение. Все они инфорсятся ТОЛЬКО реальным браузером.

**Why**: в сессии [[project_studio_workflow_tab_comfyui_embed_2026_07_01]]
backend-прокси для встраивания ComfyUI прошёл ВСЕ httpx/curl тесты (200 OK,
корректный HTML, WS-мост работает) — но в реальном браузере не работал
вообще: iframe даже не пытался грузиться (Next.js `frame-src 'none'`),
inline-скрипт моста молча блокировался CSP, ComfyUI's собственный JS падал
на eval/wasm/blob-worker ограничениях, Traefik rate-limit резал десятки
статических запросов. Ни одна из этих 5 проблем не появилась бы без
реального Chromium.

**How to apply**: когда фича трогает iframe/CSP/фреймирование — ставить
Playwright (`pip install playwright && playwright install --with-deps
chromium`, ~300MB, работает в этой sandbox-среде) и гонять РЕАЛЬНЫЙ
браузерный тест против живого прода (с cookie через `mint_local_session`,
не через логин-флоу) ДО того, как считать фичу готовой. httpx-тесты всё
равно нужны (быстрая regression-защита), но не заменяют один живой
браузерный прогон при первой реализации подобной фичи.
