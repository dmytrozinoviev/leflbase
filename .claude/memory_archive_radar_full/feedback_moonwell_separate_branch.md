---
name: feedback-moonwell-separate-branch
description: "Moonwell и всё по le-base — в общем дереве Radar/ (liquidation_engine_base, liquidation_engine_base_v2), без отдельных worktree; 14.10 base/mw-moonwell влита fast-forward, Radar-wt-mw удалён"
metadata:
  type: feedback
  modified: 2026-10-14
---

14.10 владелец: «Radar-wt-mw — лишнее, всё должно лежать в /Users/tehnoezh/Documents/Radar/liquidation_engine_base
и liquidation_engine_base_v2». `base/br15-cascade-0810` перемотана fast-forward на `base/mw-moonwell` (389f133e, 45
коммитов, конфликтов не было), worktree `Radar-wt-mw` удалён, ветка `base/mw-moonwell` оставлена (тот же коммит). Там же 14.10 удалены worktree `Radar-wt-e3b`, `Radar-wt-morpho`, `Radar-wt-s21a` (их ветки уже целиком в br15) — worktree у проекта больше нет.
Прежнее правило 13.10 («MW только в base/mw-moonwell, при занятом дереве — worktree») отменено.

**Why:** владелец хочет один источник правды: документы и код, открытые в общем дереве, должны быть актуальными;
в worktree сегодняшние правки были не видны в его IDE.
**How to apply:** работу по Moonwell/le-base коммитить в текущую ветку общего дерева `Radar/`; новые worktree не
создавать. Если в дереве параллельно работает другая сессия — спросить владельца, а не уводить работу в worktree.
См. [[feedback-research-commits-to-research-branch]], [[project-moonwell-mw0-plan-2026-10-12]].
