---
name: project-q2-only-layer-a-2026-12-03
description: "03.12 05:34 UTC — только слой A (R-plain и A-PP ВЫКЛ владельцем), пол чаевых Q1 откатан; проба Q2: обычная tx +2 блока, условные — очередь по чаевым, не быстрее обычной"
metadata:
  node_type: memory
  type: project
  originSessionId: f30faacb-f0bb-48cc-a1e7-053fc92fa3d0
  modified: 2026-12-03T05:56:18.786Z
---

03.12 после ночи без эффекта от Q1 (4 сделки / $1.14 при рынке $273 — как прошлые ночи) владелец: «выключи r-plain, pp,
оставим только слой A, снизить нагрузку». Сделано 05:34 UTC (`2747b8bf`): rplain.enabled false, .env PP_ENABLED=0,
таймер arb-pp-apply выкл, ab_war.floor_k 99 / auto_floor false везде; arb-vfloor — наблюдение (сетка 0.05/0.3/1.0/2.0).

Проба Q2 (`arb_engine_base/docs/sessions/Q2_2026-12-03.md`): обычная tx — блок голова+2…3 (≈400 мс), mainnet-sequencer =
mainnet.base.org (один Cloudflare, сеть ≈10 мс); условные — очередь ПО ЧАЕВЫМ (2.0 5/5, 1.0 2/5, ≤0.3 0/5 в 05:50 UTC),
встают за +2…+26 блоков. Мой утренний вывод «включение случайно, от чаевых не зависит» был ошибкой (одиночные замеры
на плавающем пороге). Спорные разрывы соперники берут tx, отправленной ДО свопа (тот же блок) — реакцией не взять.

**Why:** владелец недоволен откатами туда-обратно — выводы только на пачке проб, не на одиночных.
**How to apply:** вкл R-plain/PP — только по слову владельца (enabled true / PP_ENABLED=1 + таймер arb-pp-apply + рестарт).
Связано: [[reference-base-validity-pool-maxfee]], [[project-wallet-revision-todo-2026-12-04]].
