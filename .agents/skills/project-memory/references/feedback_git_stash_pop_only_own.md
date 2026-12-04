---
name: feedback-git-stash-pop-only-own
description: "Никогда не делать безусловный `git stash pop` после цепочки, которая может упасть; в репо лежит чужой стэш почтовой подсистемы"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 96416e7f-3db4-4f07-904a-02e0e1ecfe09
  modified: 2026-09-15T11:34:46.198Z
---

`git stash pop` — только своего стэша, по имени, и только если `git stash push` точно
прошёл. Для сравнения со старым кодом — `git show HEAD:path > временный модуль`
(importlib), без стэша вовсе.

**Why:** 2026-09-15 цепочка `python3 dump.py && git stash push … ; git stash pop`
упала на Python, push не выполнился, а pop после `;` достал ЧУЖОЙ `stash@{0}`
(«WIP on feature/email-subsystem-remediation», 43 файла) — конфликты по всей почте.
Восстановлено: копии своих файлов → `git reset --hard HEAD` → вернуть копии; чужой
стэш при конфликтном pop остаётся в списке. В репо параллельно работает другой агент
(почта/агентская система) — его стэши и ветки трогать нельзя.

**How to apply:** проверка «новый тест падает на старом коде» — через `git show` в
временный файл или `git stash push -m <метка> -- <файл> && … ; git stash pop` строго
в одном `&&`-блоке, без `;`. Перед любым pop — `git stash list`.
