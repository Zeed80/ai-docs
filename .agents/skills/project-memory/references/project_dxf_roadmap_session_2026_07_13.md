---
name: project_dxf_roadmap_session_2026_07_13
description: "Итог большой сессии по DXF CAD roadmap (17 пунктов B/I/C/E2/D) + СМЕНА ПРИОРИТЕТА — оцифровка и UI редактора на деле НЕ работают, метрики 0.96 «с потолка»"
metadata: 
  node_type: memory
  type: project
  originSessionId: 6ab5f694-f59e-4d6c-b8eb-f8e64aa72062
---

**Сделано за сессию 2026-07-13** (всё задеплоено на прод ptsai.ru, ~30 коммитов, сотни тестов):
- B0+B1+B3 (topology-консолидация, устранение отказов) [[project_vectorize_topology_b0b1b3_2026_07_12]]
- I1-I3 (раздел /cad) [[project_cad_section_i1_i3_2026_07_12]]
- B2+B6 (семантика линий/размеров + review UX) [[project_vectorize_semantics_b2_b6_2026_07_13]]
- E2 (UI проекций) [[project_engineering_projections_ui_e2_2026_07_13]]
- C2-C5 (профиль ЕСКД, штамп, аннотации, release package) [[project_eskd_profile_c2_2026_07_13]] [[project_title_block_editor_c3_2026_07_13]] [[project_eskd_annotations_release_c4_c5_2026_07_13]]
- D1+D2+D4 (correspondence graph, provenance 3D, B-Rep/mass/IGES) [[project_cad_3d_d1_d2_d4_2026_07_13]]

**Осталось по плану (вернёмся позже):** D3 (revolve/sweep/loft/shell/threads — новые kind в Feature3D + FreeCAD-операции), D4-хвост (self-intersection отдельно, ассоциативные проекции/сечения), E3 (change management), E4 (EBOM/MBOM), E5-хвост (exact B-Rep interference, exploded view), F1-F4 (изгиб/кручение/устойчивость, solver jobs, FEA, DFM), G1-G4 (agent scenarios, роли/доступ, конфиденциальность, observability/DR), H1-H4 (golden regression, Playwright E2E, visual regression, performance/pilot).

**КРИТИЧЕСКАЯ СМЕНА ПРИОРИТЕТА (запрос пользователя, конец сессии):** оцифровка (векторизация) и UI редактора НА ДЕЛЕ НЕ ВЫПОЛНЯЮТ свои функции — «пользоваться нельзя, смысл разработки теряется». Метрики покрытия (recall 0.96 и т.п.) — «с потолка», НЕ отражают реальность. Требование: доработать векторизацию + редактор так, чтобы РЕАЛЬНО работали; проверять НЕ по coverage-метрикам, а собственным взглядом на векторизованный чертёж vs исходник (визуальное сравнение). Смотреть живые примеры. Это новый фокус — важнее марша по roadmap.

**Ключевые артефакты для этой работы:** test_vector_files/ (5 файлов), cleanup_test_files/ (19 фото + 10 DWG ground truth), backend/scripts/eval_vectorize.py --report-dir (side-by-side src/vec/diff PNG + index.html — но diff строится по тем же coverage-метрикам, которым нельзя верить; нужен именно ГЛАЗ на vec vs src). Пайплайн: cad_trace._run → arbitrate_recognition(technical_vectorizer neural + cv) → topology.consolidate. Прод тестовый аккаунт claude@test.com [[project_smoke_test_account_2026_07_10]].
