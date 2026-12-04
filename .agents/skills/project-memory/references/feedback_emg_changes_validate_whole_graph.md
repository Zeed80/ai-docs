---
name: feedback-emg-changes-validate-whole-graph
description: "Правку графа EMG (новые рёбра/узлы/поля) проверять сборкой ЦЕЛОГО EngineeringModelGraph в тесте — куски проходят, граф падает и роняет весь прогон"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 96416e7f-3db4-4f07-904a-02e0e1ecfe09
  modified: 2026-09-16T19:49:14.714Z
---

Ребро `same_object_across_views` с `extension={...}` (e5e6bd8c) прошло тест на
`native_feature_graph_additions` (он возвращает сырые узлы/рёбра), а целый
`EngineeringModelGraph` отверг его: «unregistered extension namespace» — и живой
прогон втулки упал целиком после пересборки (fac0e881). Исправлено ff3aebfc.

**Why:** модель графа валидирует инварианты (пространства имён, типы рёбер по
профилю, хэш) только при сборке целого графа; частичные функции их не видят,
а падение графа — это падение всего `cad_trace`, не одной проверки.

**How to apply:** любой тест правки узлов/рёбер/утверждений графа доводить до
`spec_feature_tree_as_graph(...)` / `legacy_spec_as_low_assurance(...)` +
`verify_graph`; `extension` у рёбер/узлов не использовать без регистрации
пространства имён. После пересборки с правкой графа — живой прогон ДО следующих
изменений. См. [[project-verify-roadmap-2026-09-10]].
