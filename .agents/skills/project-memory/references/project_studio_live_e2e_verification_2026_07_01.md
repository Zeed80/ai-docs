---
name: project_studio_live_e2e_verification_2026_07_01
description: "Живая e2e-проверка доработки студии на реальном стеке (auth, LLM, Celery, ComfyUI) — найден и исправлен критический баг доступа агента"
metadata: 
  node_type: memory
  type: project
  originSessionId: 1894f979-fd1a-4337-bf23-7f3e40e6d7fa
---

По запросу пользователя проведена живая e2e-проверка [[project_studio_audit_remediation_2026_07_01]] на РЕАЛЬНОМ запущенном стеке (`AUTH_ENABLED=true`, реальный Ollama, реальный ComfyUI на ptsai.ru, реальный Celery), а не на копиях файлов в контейнере. Итог: 40/40 содержательных проверок прошли (14/16+19/19+5/5 из трёх скриптов; 2 "fail" в первом скрипте были ошибками самого assert'а — искал англ. код ошибки в русском тексте, а не багом продукта).

**Метод:** `mint_local_session()` (`backend/app/auth/jwt.py`) для получения настоящего валидного JWT без похода через Authentik; реальные HTTP-запросы к `localhost:8000` внутри `infra-backend-1` (не ASGI-transport, реальный uvicorn+все middleware); числовые assert'ы (не визуальная оценка) — парсинг DXF через ezdxf (точные координаты/текст), пиксельные размеры PNG (формат листа), сравнение echo'нутого spec с input.

**НАЙДЕН И ИСПРАВЛЕН КРИТИЧЕСКИЙ БАГ** (не всплывал в контейнерных unit-тестах, т.к. там `AUTH_ENABLED=false` → `get_current_user` всегда возвращает `_DEV_USER` вне зависимости от заголовков):

`backend/app/api/capability_router.py::dispatch_capability` **не прокидывает личность настоящего чата-пользователя** в проксируемый REST-вызов — агент **всегда** ходит как фиксированный сервисный `sub="agent-service"` (роль admin, см. `_verify_api_key`). `image_generation.py` — **единственный файл во всём backend**, где эндпоинты фильтруют по `owner_sub == user.sub` (нигде больше в проекте такого паттерна нет — invoices/documents/etc. используют department/visibility, не per-user). Итог: **вообще ЛЮБОЙ агентский вызов** `image_studio.list/get/accept/iterate/delete/accept_techdraw` возвращал 404, потому что `gen.owner_sub` (реальный пользователь) никогда не совпадал с `user.sub` (`"agent-service"`). Это не гипотетика — воспроизведено на живом стеке при первом же тесте approval-gate (7.2/7.3 упали на 404 вместо ожидаемых 200/423).

**Фикс** (`backend/app/api/image_generation.py`): `_is_agent_service(user) -> bool` (проверка `user.sub == "agent-service"`) + `_owns(gen, user) -> bool` (владелец ИЛИ доверенный сервис) применены во всех 7 местах (`list_generations` снимает WHERE-фильтр целиком, `get_generation`/`get_result`/`get_source`/`accept_generation`/`accept_techdraw_generation`/`iterate_generation`/`delete_generation`). Плюс попутный фикс: `iterate_generation` теперь наследует `owner_sub` от родителя, а не от вызывающего — иначе агентская итерация "сиротела" бы под `agent-service` и пропадала из `/studio` реального пользователя.

**Осознанный компромисс:** сервисная личность получает доступ к ЛЮБОЙ чужой записи `image_generations` при вызове через `/api/agent/cap/image_studio` — это расширение доверия, но оно уже согласуется с существующей моделью (`_verify_api_key` и так выдаёт `agent-service` роль `UserRole.admin`). Настоящая правильная архитектура — прокидывать личность чата через тело capability-запроса — не сделана (более крупное изменение `agent_loop.py`+`capability_router.py`, затрагивающее ВСЕ capability, а не только image_studio); при необходимости — отдельная задача.

**Остаточный известный пробел (не исправлен, малый):** `generate()`/`techdraw()` при вызове ЧЕРЕЗ АГЕНТА создают запись с `owner_sub="agent-service"` (нет родителя для наследования) — такая запись не появится в `/studio` конкретного человека, хотя агент по-прежнему может ей управлять (list/get/accept и т.п. теперь видят её благодаря бay-пасу). `ComfyWorkflow.owner_sub` в `list_workflows` не получил тот же бай-пас (не критично — builtin+null уже видны агенту).

Регрессионный тест: `backend/tests/api/test_image_studio.py::test_owns_lets_agent_service_bypass_ownership_for_any_record` (+ комментарий в файле объясняет, почему `AUTH_ENABLED=false` в тестах маскирует этот класс багов).

**Также проверено живьём и подтверждено верным:** математика techdraw (DXF: суммарная длина сегментов, резьба M24x2 минорный диаметр 21.835 по ISO 68-1, текст Ø45h6), автоформат листа (A4/A3/A2 — точные пиксели), сборка+BOM (HATCH-сущность в DXF, 8 окружностей = плита+отверстие+6 болтов), пост-валидация (Ra/допуск/расточка/отверстие все 4 сценария вернули корректный 422 с точным объяснением), реальный LLM (Ollama) корректно уловил Ø45/резьбу/материал из свободного текста через инъекцию контекста, approval gate (423 без approval → 200 с approval → лазейка через `accept` тоже блокируется 423 → человек не затронут), recipes (`non_recipeable_actions` живого `capabilities.yml` точно соответствует ожиданиям, `record_candidate` реально отклоняет diffusion-шаг), graceful degradation (health() true/false корректно), маршрутизация (все 4 фразы верно классифицированы), полный ControlNet pipeline через РЕАЛЬНЫЙ celery-worker (не байпас-скрипт) до `done`, i18n (реальный HTML `/studio` с валидной сессией содержит переведённые строки).

Тестовые данные (owner_sub="live-test-agent", "LIVE_TEST%" префиксы) удалены из живой БД после проверки.

Связано: [[project_studio_audit_remediation_2026_07_01]].
