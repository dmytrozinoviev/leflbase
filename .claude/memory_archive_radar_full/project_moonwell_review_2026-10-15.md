---
name: project-moonwell-review-2026-10-15
description: "Полное ревью Moonwell 15.10 после 30 ч live — рынок ≈$2.6k/мес на всех; R1–R10 закрыты в коде MW-FIX 15.10 выкачен на le-base 15.10 13:03 UTC; R5 ставка — пополнение после первых взятий"
metadata:
  node_type: memory
  type: project
  originSessionId: 348d8751-cb80-49a6-a8fb-67d03e7e44db
  modified: 2026-10-15T12:36:58.709Z
---

Ревью 15.10.2026 (`liquidation_engine_base/docs/2026-10_MOONWELL/2026-10-15_MW_REVIEW.md`):
прод = HEAD (sha 6/6), байткод `0xCA37…CC11` = forge build, операторы 4/4, тесты MW 80/80, посадка в N* idx 9.
За 30 ч live доступных схеме пропусков 0; $514 (14.10 22:28) — взятие на своём капитале без redeem (флешем недоступно).
Доступный рынок при текущем кэше (USDC/EURC/cbETH/MORPHO = 0) ≈ 37% R1 ≈ $2.6k/мес на всех ликвидаторов.

Открыто (на 15.10): 🔴 R1 — при MOONWELL_SERIES=1 все кандидаты раунда на lanes[0], ставка каждой урезана до 95% баланса → overdraft на 2-й/3-й tx; 🟡 R2 — выстрелы Moonwell вне резерва полос BR15a; R3 — pick_pair без учёта маршрута; R4 — нет пулов AERO в v5; R5 — балансы 0.0013–0.0036 ETH → maxFee ≤ 1.3 gwei.

✅ 15.10 MW-FIX (§5 документа): R1–R4, R6–R10 в коде, тесты 1360 passed, у каждой правки флаг отката
(MOONWELL_LANE_BY_CANDIDATE / LANE_RESERVE / PAIR_FALLBACK / V5_POOLS / EARLY_UNLOCK, MAX_SHOTS 3→6);
R4 = 26 пулов V5_POOLS_MOONWELL (AERO/VVV/MORPHO/VIRTUAL/MAMO/rETH), адреса config.V5_EXTRA_TOKENS.
R5 — только механизм MOONWELL_TIP_PROFIT_PCT (дефолт пустой); ставку держит баланс полос. ✅ Выкачено 15.10 13:03:39 UTC (бэкап backups/pre_MW_FIX_20261015_130247/), прод здоров; приёмка по событию.

**Why:** MG (газ 819k) нашли только по событию — ревью искало такие же тихие дефекты на пути выстрела.
**How to apply:** приёмка MW-FIX по первому раунду с ≥2 кандидатами (разные полосы, overdraft 0); проверять статус в MW0 §8. Связано с [[project-moonwell-mw0-plan-2026-10-12]].
