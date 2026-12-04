---
name: index-cad-roadmap-2026-07-08
description: "Архивный индекс заметок DXF CAD roadmap, CAD-редактора, EMG и оцифровки 2026-07..08 (план starry-mapping-hippo)"
metadata: 
  node_type: memory
  type: reference
  originSessionId: 96416e7f-3db4-4f07-904a-02e0e1ecfe09
  modified: 2026-09-15T11:35:47.398Z
---

# DXF CAD roadmap, CAD-редактор, EMG, оцифровка (2026-07/08) — план: /root/.claude/plans/starry-mapping-hippo.md

- [Ф10 (последняя): UX-полировка закрыта — вся «Часть 2» (Ф6-Ф10) завершена (2026-08-13)](project_cad_editor_phase10_ux_polish_2026_08_13.md) — оба «готовых к переиспользованию» компонента плана (resizable-layout, StatusBar) оказались непригодны напрямую, переиспользована техника, не сами компоненты; lucide-react первая иконочная библиотека в проекте
- [Ф9: инструмент «дуга» в эскизе закрыт (2026-08-13)](project_cad_editor_phase9_arc_tool_2026_08_13.md) — _build_system's circle() helper был type-agnostic, Arc заработал для radius/diameter/concentric/equal без отдельных фиксов; DOF-баг чинится тем же 1 изменением
- [Ф8: линейный/круговой массив закрыт, булевы — отдельный план (2026-08-13)](project_cad_editor_phase8_patterns_2026_08_13.md) — ноль изменений в ядре (backend pre-expansion); авто-откат Ф6 переиспользован 3-й раз
- [Ф7: клик-выбор ребра на 3D-модели закрыт (2026-08-13)](project_cad_editor_phase7_edge_click_2026_08_13.md) — ГОЧА: порог рейкаста в мм = единицы пикселей на экране, нужен грид-скан; попутно чинен 500 в /api/tasks/{id}; 3D-вьюпорт НЕ обновляется живьём после rebuild (нет cache-busting)
- [Ф6: удаление операций в графе + авто-откат (2026-08-13)](project_cad_editor_phase6_delete_rollback_2026_08_13.md) — механизм удаления уже был внутри feature_tree_revision_patch; ГОЧА в своём фиксе — rollback не синхронизировал gen.params
- [Ф4: настоящий эскиз-редактор (Sketcher) закрыт (2026-08-12)](project_cad_editor2_sketcher_phase4_2026_08_12.md) — кернел walk'ает _sketch_wire от локального (0,0), контур нужно ре-базировать
- [Ленточный CAD-редактор (editor2) Ф0-3, Cad3dPanel удалён (2026-08-12)](project_cad_editor2_ribbon_phases0_3_2026_08_12.md) — граф-first add-feature; клик-по-ребру отложен до Ф7
- [Ф5.2+Ф5.3: ридеры строений/P&ID — задеплоены, НЕ проверены живьём (2026-08-12)](project_cad_construction_system_readers_5_2_5_3_2026_08_12.md) — нет тестовых чертежей в репо
- [B2/B3 клик-на-модели + подсветка assumed (2026-08-12)](project_cad_editor_b2_b3_bounds_click_2026_08_12.md) — bounds уже считались _operation_localization
- [B1: solid_3d.assumptions видны в UI (2026-08-12)](project_cad_ux_b1_assumptions_visible_2026_08_12.md) — SpecEditorPanel уже был готов
- [A1-A4: provisional-сборка, 5 находок на реальном вале (2026-08-12)](project_cad_ux_provisional_build_2026_08_12.md)
- [Ф2.6c: edge BuildOperation--realizes-->Feature (2026-08-12)](project_cad_realizes_edge_2026_08_12.md)
- [Ф2.6b: правка Feature-графа доходит до геометрии (2026-08-12)](project_cad_feature_graph_geometry_bridge_2026_08_12.md) — нашёл 2 параллельных 3D-редактора
- [Фаза 2.6 при аудите уже реализована (2026-08-11)](project_cad_phase26_already_done_2026_08_11.md) — ГОЧА docker cp в bind-mount пишет на хост
- [Корневая причина Ø70-галлюцинации найдена (2026-08-11)](project_cad_known_diameters_grounding_2026_08_11.md) — whole-sheet проход не видит evidence/dimensions
- [Полный прогон 7 example-drawings/: 5/7 точны (2026-08-11)](project_cad_example_drawings_full_sweep_2026_08_11.md)
- [shaft_detail.png: перекрёстная проверка outer/bore vs dimensions (2026-08-11)](project_cad_shaft_detail_reader_gaps_2026_08_11.md)
- [Пользователь: Фаза 5 (строения) отложена (2026-08-11)](project_cad_assembly_bom_real_drawing_fixes_2026_08_11.md) — 3 бага в extract_assembly_bom
- [Фаза 5.1: IFC-ридер сервисом (2026-08-11)](project_cad_ifc_reader_service_2026_08_11.md) — 2 бага (IfcSpace, unit_scale×1000)
- [Фаза 4.2+4.3: kernel solve + backend preview (2026-08-11)](project_cad_assembly_solver_spike_2026_08_11.md) — AssemblyApp.so, 9 joint-типов
- [Фаза 4.2 A: BOM → component_revision_id (2026-08-11)](project_cad_assembly_bom_to_components_2026_08_11.md)
- [Фаза 4.1: assembly BOM подключён (2026-08-11)](project_cad_assembly_bom_wired_2026_08_11.md)
- [Фаза 3 закрыта — оба приоритета выполнены (2026-08-11)](project_cad_phase3_complete_2026_08_11.md) — Cad3dPanel и EMG РАЗНЫЕ пайплайны; commit 7c145be
- [Фаза 3.2: клик по 3D выбирает грань + hotfix (2026-08-11)](project_cad_3d_click_select_2026_08_11.md) — e2e: нужен locator .click()
- [Фаза 3.1: content-stable face topology (2026-08-11)](project_cad_topology_export_2026_08_11.md) — glTF недоступен, topology.json сайдкар
- [Фаза 2.5 закрыта, 2.6/2.7 отложены (2026-08-11)](project_cad_patterns_draft_rib_2026_08_11.md)
- [Фаза 2.4: sweep + loft, 2 OCC-бага (2026-08-11)](project_cad_kernel_sweep_loft_2026_08_11.md)
- [Фаза 2.1+2.2: multi-body + sketch profile (2026-08-11)](project_cad_kernel_multibody_sketch_2026_08_11.md)
- [Фаза 1: native EMG graph live-verified (2026-08-10)](project_emg_native_graph_phase1_2026_08_10.md)
- [Утверждён 5-фазный план «100% геометрии» (2026-08-10)](project_cad_universal_geometry_roadmap_2026_08_10.md) — 22 задачи
- [EMG-ветка слита в main (2026-08-10)](project_emg_merge_regressions_fixed_2026_08_10.md)
- [3D-first перечерчивание: спек→тело→TechDraw (2026-07-28)](project_cad_3d_first_redraw_2026_07_28.md)
- [cad-kernel FreeCAD 0.19→1.1.1 (2026-07-26)](project_cad_kernel_freecad_11_2026_07_26.md)
- [Метрика воспроизведения листа 0.52→0.99 (2026-07-26)](project_cad_reproduction_metric_2026_07_26.md)
- [3D-first 5 этапов (2026-07-25)](project_cad_3d_first_2026_07_25.md)
- [Аудит оцифровки: один контур spec (2026-07-25)](project_digitize_consolidation_2026_07_25.md) — −7731 строк
- [Оцифровка: entity-контракт + fail-closed (2026-07-20)](project_digitize_accuracy_contract_2026_07_20.md)
- [B7 fine-tune векторизатора отклонён (2026-07-17)](project_vectorizer_finetune_b7_2026_07_17.md)
- [E3+E4+E5+F1 roadmap закрыт (2026-07-16/17)](project_engineering_e3_change_mgmt_2026_07_16.md)
- [I4+I5+A1 слои/печать/constraint editor (2026-07-13)](project_cad_editor_i4_i5_a1_2026_07_13.md)
- [Оцифровка пригодна, review 216→30 (2026-07-13)](project_vectorize_real_usability_2026_07_13.md) — эталон detal_126.png
- [D1+D2+D4 correspondence/provenance/B-Rep (2026-07-13)](project_cad_3d_d1_d2_d4_2026_07_13.md)
- [C4+C5 ЕСКД-аннотации + release package (2026-07-13)](project_eskd_annotations_release_c4_c5_2026_07_13.md)
- [C3 редактор штампа ГОСТ 2.104 (2026-07-13)](project_title_block_editor_c3_2026_07_13.md)
- [C2 машиночитаемый профиль ЕСКД (2026-07-13)](project_eskd_profile_c2_2026_07_13.md)
- [E2 UI проекций current/stale (2026-07-13)](project_engineering_projections_ui_e2_2026_07_13.md)
- [B2+B6 семантика чертежа + review UX (2026-07-13)](project_vectorize_semantics_b2_b6_2026_07_13.md)
- [I1-I3 standalone /cad + импорт DXF (2026-07-12)](project_cad_section_i1_i3_2026_07_12.md)
- [B0+B1+B3 topology-консолидация (2026-07-12)](project_vectorize_topology_b0b1b3_2026_07_12.md) — recall 0.72→0.95
- [Пивот нейровекторизатора (2026-07-11)](project_neural_vectorizer_pivot_2026_07_11.md)
- [3 бага vectorize-пайплайна (2026-07-11)](project_vectorize_quality_fixes_2026_07_11.md)
- [test_vector_files/ (2026-07-11)](project_test_vector_files_2026_07_11.md) — 5 файлов
- [cleanup_test_files/ (2026-07-02)](project_cleanup_test_files_2026_07_02.md) — 19 фото + 10 DWG
- [«Цифровое КБ» все 10 фаз завершены (2026-07-10)](project_eskd_cad_ir_refactor_2026_07_10.md) — 730 passed
- [Аудит «Цифрового КБ» 20/20 фиксов (2026-07-11)](project_eskd_audit_fixes_2026_07_11.md)
