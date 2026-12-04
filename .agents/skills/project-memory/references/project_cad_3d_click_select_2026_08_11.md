---
name: project_cad_3d_click_select_2026_08_11
description: Фаза 3.2 (клик по 3D-модели выбирает грань) закрыта — первая фронтенд-работа во всей роадмап-сессии; hotfix живого прод-бага по пути
metadata: 
  node_type: memory
  type: project
  originSessionId: 92da0735-e087-45a9-9a0b-c03f574524e1
  modified: 2026-08-11T13:47:18.697Z
---

Продолжение [[project_cad_topology_export_2026_08_11.md]]. Фаза 3.2 роадмапа [[project_cad_universal_geometry_roadmap_2026_08_10]] закрыта 2026-08-11, коммиты ce02f3f (hotfix) + db7900e (feature) → main, весь стек (backend+celery+cad-kernel+frontend) пересобран/передеплоен.

**КРИТИЧНО — hotfix живого прод-бага**: деплой Ф3.1 (кернел начал класть `topology.json` в zip) сломал ВСЕ 3D-компиляции в проде, т.к. `backend/app/services/cad_kernel.py::_decode_artifacts` имел строгий allowlist файлов в zip и отклонял пакет целиком ("неполный пакет артефактов"). Поймано НЕ live-тестами кернела (те бьют по кернелу напрямую, не через этот декодер) — а тем, что я наконец прогнал `tests/services/test_cad_kernel.py` после Ф3.1. **Урок**: любое изменение содержимого zip-ответа кернела ОБЯЗАНО прогонять этот файл тестов, не только live-смоук кернела отдельно.

**Ф3.2 сделано**: `CadModelViewer.tsx` (frontend/components/studio/) — первая фронтенд-работа за ВСЮ сессию (все Фазы 1-3.1 были backend/kernel). Новый опциональный `topologyUrl` prop — при успешной загрузке модель рендерится как N `THREE.Mesh` (по одной на грань, из per-face vertex/triangle данных), а не один merged STL-mesh; клик → `THREE.Raycaster` → `face_key` (никогда сырой индекс меша) → `onFaceSelect` callback; `selectedFaceKey` — controlled prop для подсветки. Без topologyUrl или при ошибке загрузки — честный fallback на старое поведение (единый STL mesh), никогда не hard error. `Cad3dPanel.tsx` показывает панель выбранной грани (поверхность/площадь).

**Backend-плюмбинг**: `topology.json` теперь грузится по ОБОИМ путям сборки — accept-vectorize финальный (`image_generation.py`) и draft/preview (`cad_trace.py`). Новый `ArtifactKind="topology"`, `/artifact?kind=topology` + `/solid-preview?kind=topology`.

**2 бага НАЙДЕНЫ И ПОЧИНЕНЫ ещё до коммита**: (1) `paths["topology.json"]` вместо `paths["topology"]` (несогласовано с остальными kind-ключами) — поймано до пуша. (2) **e2e-тест паттерн**: `page.mouse.click(absoluteX, absoluteY)` НЕ доставлял click-событие до canvas-слушателя Three.js (подтверждено temp console.log — хендлер вообще не срабатывал); Playwright locator-based `canvas.click()` работает надёжно (делает scrollIntoView + actionability checks). **Запомнить для любых будущих canvas-interaction e2e тестов в этом кодбейзе — НЕ использовать raw page.mouse.click с вычисленными координатами.**

**Verified**: `tsc --noEmit`+eslint чисто; Playwright (реальный браузер, реальный WebGL canvas) — 5/5 включая новый клик-тест; backend 46+706 passed, 1 pre-existing failure, 0 новых ruff violations.

Дальше — 3.3 (GraphPatch-контракт для 3D-правок: клик → добавить fillet/chamfer прямо на выбранную грань, GraphPatch с producer="human"), затем Фаза 4 (сборки).
