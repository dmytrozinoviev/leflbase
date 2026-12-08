---
name: feedback-research-commits-to-research-branch
description: Исследования (market_scan, new_directions, liquidator_market_analysis) — в основной папке Radar, коммит в текущую ветку; отдельной research-ветки и worktree НЕТ (решение 11.10)
metadata:
  type: feedback
---

Документы и пробы исследований (`liquidator_market_analysis/`, `new_directions/`) живут в основной папке `Radar` и коммитятся **в текущую рабочую ветку**, отдельными коммитами (только файлы исследований, без кода движков). Отдельной ветки `research/new-directions` и worktree для неё больше нет.

**Why:** 11.10.2026 владелец: «зачем нам плодить? это же все один проект» — документы в отдельной ветке не были видны в папке Radar, владелец не нашёл итоговый документ. Ветка `research/new-directions` влита в `base/br15-cascade-0810` (merge 3aae9064) и удалена. Прежнее правило 09.10 («только в ветку ресерча через временный worktree») отменено.
**How to apply:** не создавать worktree/ветки под исследования; коммит исследования — только пути `liquidator_market_analysis/`, `new_directions/` (не смешивать с кодом движков в одном коммите). Деплой движков (rsync своих каталогов) эти папки не затрагивает. Связано: [[project-market-scan-new-engine-2026-10-08]].
