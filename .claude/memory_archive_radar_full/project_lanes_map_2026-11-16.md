---
name: project-lanes-map-2026-11-16
description: "Карта полос le-base на 16.11 20:52 UTC (LANES3) — KEY_6 доп. полоса VT6, балансы по кривой «баланс → раунды», VT2G на паузе стоп-файлом, SWEEP-ступени"
metadata:
  node_type: memory
  type: project
  originSessionId: 758c0d87-b9ad-419c-8ebd-bdd82e2a6945
  modified: 2026-11-16T20:54:50.725Z
---

Состояние 16.11 20:52 UTC после LANES3 (по разбору [[project-lane-balance-curve-2026-11-16]]; прежняя LANES2 12:40 раскладывала по $/ETH — владелец счёл неверной):

| Полоса | Адрес | ETH | Путь |
|---|---|---|---|
| KEY_1 | 0x1C137093 | 0.010 | Moonwell свои выстрелы (неделя −$52) |
| KEY_2 | 0x3F41272b | 0.070 | MVT — стоящие validity tx Moonwell (+$349) |
| KEY_3 | 0xEdbd00e5 | 0.201 | LEFT/LS1 (V6_VT_LEFT_LANE) + подпись солвера (+$471) |
| KEY_4 | 0x1cD78507 | 0.150 | V6/VT6 главная (раунды ≥ $5k) + подпись солвера |
| KEY_5 | 0x16a8bF8c | 0.0001 | VT2G — **пауза** `data/vt2g_stop.json`; снять `rm` при KEY_5 ≥ 0.2 |
| **KEY_6** | **0xa328cc63** | 0.050 | **доп. полоса VT6 (`V6_VT_EXTRA_LANES`), раунды < $5k первыми** — setOperator V7 tx 0x5876dd26 |
| owner | 0x567E0065 | ≈0.0045 | запас газа; профит → SWEEP |

KEY_3 нельзя сделать доп. полосой V6: `_left_lane()` выключает LEFT, если адрес в EXTRA (общая nonce-цепочка), и LEFT занят в те же пиковые раунды.

SWEEP_TARGETS: KEY_6:0.05 → KEY_4:0.15 → KEY_2:0.07 → KEY_1:0.01 → KEY_3:0.2 → KEY_5:0.2 → KEY_4:0.3 → KEY_3:0.5 → KEY_5:0.3 → KEY_4:0.5 → KEY_3:1.0, излишек → KEY_3. Бэкап `.env.bak.20261116_205124_pre_KEY6`, `backups/pre_KEY6_20261116_205124/`. Коммит `93f77177`.

**Why:** раскладка по предельной отдаче (раунды, проигранные по чаевым/занятости), не по $/ETH; новые деньги ожидаются.
**How to apply:** приёмка KEY_6 — `[V6] vt placed … lane=0xa328cc63`; после пролива пересчитать скриптами `liquidator_market_analysis/base/pour_2026-11-09_16/scripts/`. 🔔 KEY_5 ≥ 0.2 — напомнить снять стоп VT2G и сначала [[project-vt2g-gas-limit-todo-2026-11-16]]. Связано: [[project-vt2g-live-2026-11-16]], [[project-lane-pnl-fact-2026-11-16]].

**16.11 22:18 UTC — KEY_7 (MCV):** `0xb0a907Ab3d98675a4A1eAdF72774EC58C7024745` — полоса MCV (Moonwell путь 9, [[project-mcv-cash-validity-2026-11-16]]), 0.0055 ETH ($10) с KEY_3 (KEY_3 0.2011 → 0.1956), operator на Moonwell `0xFB5149a7`, в OP_POOL_EXCLUDE, в SWEEP_TARGETS НЕ добавлен (пополнять вручную `lane_transfer.py` при остановленном le-base).

**17.11 09:34 LITE:** все полосы KEY_1–KEY_6 — операторы и лайт-контракта `0x855DBd30` (одиночки идут с той же полосы, что цепочка); новых кошельков нет — [[project-lite-live-2026-11-17]].

**18.11 ≈21:20 UTC:** KEY_7/8/9 (MCV) опустошены → KEY_4 (0.1497 → 0.1661), MCV выкл — [[project-mcv-off-return-later-2026-11-18]].
