---
name: project_eskd_annotations_release_c4_c5_2026_07_13
description: C4 (структурные аннотации ЕСКД) + C5 (воспроизводимый release package) плана DXF CAD — раздел C закрыт полностью
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

Выполнены C4 и C5 из DXF_CAD_DEVELOPMENT_PLAN.md (коммиты 7034bf4 C4, 2ffeff1 C5, 1803812 план; 2026-07-13). Раздел C (ЕСКД/нормоконтроль/выпуск) закрыт: C1✅ C2✅ C3✅ C4✅ C5✅.

**C4 — структурные аннотации:**
- Единый `AnnotationEntity` (type="annotation", discriminator `kind`: roughness/thread/tolerance/datum/weld) в schema.py вместо 5 классов — одна ветка рендера. Поля: position, value, symbol, datum_refs, leader, height.
- `backend/app/ai/cad_ir/annotations.py`: `annotation_text(kind,...)` строит каноничный текст (Ra-префикс, глифы ГОСТ 2.308 `TOLERANCE_SYMBOLS`, база-буква); `validate_annotation(entity)` → (ok, msg) по стандарту (Ra ГОСТ 2789 via nearest_ra, резьба ГОСТ 8724 via parse_thread, символ допуска ∈ TOLERANCE_SYMBOLS, база — одна буква).
- Рендер во ВСЕХ трёх целях: png_render пропускает (как text, не stroke-геометрия для coverage); svg_render/dxf_render рисуют текст + выноску + рамку (для tolerance/datum). EntityShape.tsx рендерит на канвасе (geometry.ts `annotationText` + `TOLERANCE_GLYPHS` зеркалят backend).
- Правило профиля `ESKD.2.308.annotation` (код ESKD_ANNOTATION_INVALID) + чек `_check_annotations`. Frontend AnnotationsPanel добавляет через существующий add-op (в центр вьюпорта), экспорт в DXF как editable текст.

**C5 — release package:**
- `backend/app/services/cad_release.py`: `build_release_manifest(...)` → манифест связывает CAD IR revision + ir_sha256, artifact hashes (png/svg/dxf) с ДЕТЕРМИНИРОВАННЫМ re-render чеком (stored == rerender), validation report (+eskd_profile_version, blocking), approval trail; всё под одним `manifest_sha256` (hash над canonical JSON self-исключая это поле). `raise ReleaseBlocked` если не принят на текущей ревизии ИЛИ есть blocking. `fully_reproducible` = ir + все артефакты совпали.
- Endpoints (image_generation.py): `GET /{id}/release-manifest` (409 ReleaseBlocked→HTTPException), `GET /{id}/release-package` (zip: manifest.json + drawing.dxf/svg + cad_ir.json).
- Frontend: кнопка «Выпуск (zip)» + сводка (воспроизводимость/manifest hash/кто принял) когда gen.accepted; `getReleaseManifest`/`releasePackageUrl`.

**КРИТИЧНО — DXF детерминизм (иначе C5 воспроизводимость фейковая):** ezdxf НЕ байт-детерминирован — рандомит `$FINGERPRINTGUID`, регенерит `$VERSIONGUID` на КАЖДЫЙ write (даже если задать в header), плюс stamp «<version> @ <ISO-timestamp>». Фикс в `dxf_render._normalize_dxf`: regex-замена обоих GUID (по контексту `$..GUID\n  2\n{...}`) + timestamp-маркера на фикс-значения после `doc.write()`. SVG/PNG уже детерминированы. Проверено: 3 рендера → 1 hash.

**Тесты:** test_cad_annotations (15), test_cad_release (7, вкл. DXF-детерминизм регресс), API-тесты (add annotation→DXF, release-manifest 409→200→zip). Полный CAD-сьют 132 passed. ГОЧА: release API-тест ФЛЕЙКАЕТ в кросс-файловом прогоне (как [[project_cad_section_i1_i3_2026_07_12]] test_to_drawing) — в изоляции и своём файле стабилен; пре-существующая проблема изоляции async-DB, не баг C5. Full-check в тесте моч. через monkeypatch run_llm_review_levels→[].

**Осталось по плану:** D (многовидовая реконструкция/3D), E3-E5 (change mgmt/BOM/сборки), F (расчёты/технологичность), G (агент/безопасность), H (тесты/rollout). Связь: [[project_title_block_editor_c3_2026_07_13]] [[project_eskd_profile_c2_2026_07_13]]
