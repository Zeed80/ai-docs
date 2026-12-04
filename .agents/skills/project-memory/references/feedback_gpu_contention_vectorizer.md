---
name: feedback-gpu-contention-vectorizer
description: "Регресс векторизации после прогонов модели — сначала выгрузить модель Ollama, иначе technical-vectorizer падает 500 и прогон идёт деградированным"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 96416e7f-3db4-4f07-904a-02e0e1ecfe09
  modified: 2026-09-19T11:39:15.883Z
---

2026-09-19: после живых прогонов E10 модель чтения (qwen3.8:27b, 21 ГБ из 24) осталась
в видеопамяти RTX 3090; `technical-vectorizer` на каждый запрос отвечал 500
«CUDA error: all CUDA-capable devices are busy or unavailable», а `make cad-regression`
молча продолжал без него (только warning в логе) — цифры такого прогона не сравнимы с базой.

**Why:** одна карта на всё; сервис не падает, а деградирует — это молчаливая потеря
([[feedback-silent-losses-are-the-expensive-bugs]]).
**How to apply:** перед `make cad-regression` (и любым замером с векторизатором) —
`nvidia-smi`; если Ollama держит модель — выгрузить через `/api/generate` с
`keep_alive: 0` (из backend-контейнера, база `http://host-gateway:11434`); после прогона
проверить в логе `technical_vectorizer_unavailable` = 0.
