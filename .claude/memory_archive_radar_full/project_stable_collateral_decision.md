---
name: project_stable_collateral_decision
description: "ИЗМЕНЕНО 2026-06-15 — стейбл-коллатераль ДОБАВЛЕН в COLLATERAL_WHITELIST (coverage, не профит); валидировано live, pending deploy"
metadata: 
  node_type: memory
  type: project
  originSessionId: 4fb4dbc8-9f2a-4a7a-b75d-e4d6f14ec8a8
---

**Вопрос (2026-06-14):** стоит ли движку отслеживать позиции со стейбл-коллатералью
(USDC/USDT/DAI как залог)? Конкуренты их берут — проверили эмпирически по нашему
индексу market_liquidations (Aave Arbitrum, 1391 ликвидация за 29 дней
2026-05-14→06-12).

**Данные по стейбл-коллатералю:** 63 ликвидации (4.5% рынка), 24 ликвидатора,
суммарный debt_to_cover $58k, **суммарный gross на ВЕСЬ рынок $2,434 (~$84/день),
средний $39/ликв, наших 0.** 50 из 63 — пыль <$1000. 87% профита — в **same-asset**
стейбл (USDC→USDC $744, USDT→USDT $1376), который движок и так относит к классу
`same_asset` (sweeper-путь, не обычный watchlist). Cross-asset стейбл (что открыло
бы добавление стейблов в whitelist) ≈ **$300 за 29 дней** на весь рынок. Бакет
$10k–100k — 1 ликвидация/мес; >$100k — ноль.

**РЕШЕНИЕ: НЕ добавляем стейбл-коллатераль в `COLLATERAL_WHITELIST`.** Адресуемый
рынок ~$84/день делится на 24 конкурента; включение раздувает watchlist тысячами
стейбл-позиций, меняет формулу liq_price, риск регрессий — не окупается. Движок
корректно их игнорирует (dust-guard в фетчере → «untracked pair»). Это шум, не
упущенные деньги. См. [[project_coverage_gap_borrowers]] (out_of_scope класс).

**Why:** проверка гипотезы «конкуренты берут стейбл-коллатераль» — берут, но это
центы. Не отвлекаться на это от ядра WETH/WBTC.

**How to apply:** если рынок изменится (крупные стейбл-позиции, депег) —
переоценить по тем же запросам market_liquidations (coll_symbol IN стейблы).

**ОБНОВЛЕНИЕ 2026-06-15 — РЕШЕНИЕ ПЕРЕСМОТРЕНО, реализовано (pending deploy).**
Оператор: «движок править можем, хочу убедиться что пайплайн отрабатывает, профит не важен».
Контракт менять НЕ нужно (`_executeLiquidation` generic, swapPath off-chain, reverse-lookup
в get_swap_path_info резолвит стейбл→волатильный). Правки ТОЛЬКО в config.py:
+USDC/USDC.e/USDT/DAI в COLLATERAL_WHITELIST (LT/bonus с чейна: LT=0.78/0.78/0.78/0.77,
bonus=0.05); +USDC.e/DAI в SAME_ASSET_SYMBOLS; round-trip MULTI_HOP USDC.e/DAI;
intermediate map. `_N_PER_BORROWER` 25→29. Валидация `scripts/validate_stable_collateral.py`
(read-only, live) подтвердила: fetcher собирает позицию (раньше `[]`), debt-side liq_price
считается. Нашли живой $326k WBTC-долг под USDC (открытый интерес ≠ только пыль). Тесты:
0 новых падений (2 пред-существующих TestHappyPath DRY_RUN). Деплой отдельным шагом.
Доки: docs/fixesfromdashboard/2026-06-15_COLLATERAL_NOT_WHITELISTED_*.md §5b.
См. [[project-missed-liq-investigation-jun15]].

**COVERAGE-режим (тот же раунд, §5c дока) — берём ВСЁ включая пыль, профит не цель.**
Парные правки (⚠️ ВЕРНУТЬ для profit-режима): config `DUST_FILTER_ENABLED False` (было True);
`MAX_CONSECUTIVE_REVERTS 50`/`MAX_DAILY_LOSS_USD 500`/`MIN_AVG_PGR 0.0` (было 10/50/3.0 —
MIN_AVG_PGR=0 отключает kill-switch триггер #3, иначе пыль с PGR~1 → пауза 45мин);
`position_breakdown_worker.py:445` mp_floor привязан к DUST_FILTER_ENABLED (0 в coverage,
иначе $0.5). Структурный пол profit≥0 (MIN_PROFIT_USD) сохранён — FL нельзя погасить в минус.
Факт по revert'ам (execution_attempts): 90% = not_liquidatable (oracle-гонка/конкурент,
~$0.02-0.05 газа, УЖЕ исключены из kill-switch триггеров #1/#2 по FIX-2.5), НЕ от пыли;
FL:profit_insufficient = 0. Точностные гейты (oracle/HF_EXECUTION_THRESHOLD/sweeper) НЕ трогали.
Рычаг «реверты≈0» (не применён): пыль только sweeper-путём. Деплой обоих фиксов pending.

**SAME-ASSET слой проверен (2026-06-14): тоже низкий приоритет.** Весь same-asset
(coll==debt, все активы) = 46 ликв, $171k dtc, **$7,541 gross/29д, 0 наших.**
Доминирует **WETH→WETH $5,415** (72%), из них **$4,567 — одна ликвидация 06-05**
(день пролива, ушла конкуренту в Δ≥6 блоков). Вне краха ~$3k/29д на 18 конкурентов.
Engine: same-asset/sweeper-путь ВКЛЮЧЁН (SWEEPER_ENABLED, SAME_ASSET_PAIRS_ENABLED,
SAME_ASSET_SYMBOLS={WETH,USDT,USDC}), НО **execution_attempts по same-asset = 0** —
ни разу не стрелял в проде, даже в краху. Позиции в watchlist попадают (breakdown
принимает same-asset пару, liq_price=P/hf), но до sweeper-fire (подтв. on-chain HF<1)
ни одна our-tracked не дошла. Вывод: чинить sweeper под same-asset смысл только в
связке с общим «добиванием» в крахах (FIX-2.1), не отдельной фичей. Engine-задача,
не дашборд. Дашборд уже показывает класс `same_asset` отдельным бакетом.
См. пролив [[project_audit_proliv_2026-06-05]].
