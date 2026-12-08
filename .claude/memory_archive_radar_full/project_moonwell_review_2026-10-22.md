---
name: project-moonwell-review-2026-10-22
description: "Ревью Moonwell 22.10 — пролив 20–22.10 был на Morpho (cbZEC/cbADA, Atlas), Moonwell 72 ч = $14 премии; 95% денег с 14.10 — залог USDC (кэш 0); PE не доходит до роутера (газ в plan_split)"
metadata:
  node_type: memory
  type: project
  originSessionId: 070e646c-ab10-40a5-b19d-f5a28188a1ed
  modified: 2026-10-22T20:33:46.962Z
---

22.10.2026 ревью Moonwell (цепь, скан LiquidateBorrow на Hetzner `~/research/ms/mw/review_2210_scan.py`):
- 72 ч (20–22.10): 27 ликвидаций, repay $143, премия $14, платных 0 — книга воркера = цепь. ETH −5% (2513→2380), не крах.
- Пролив 22.10 16:48–17:37 был на Morpho (cbZEC/cbADA ≈$2.4k + WETH 08:10 $301) — всё Atlas в tx разлока.
- С 14.10 (8.5 сут): 156 ликв., премия $16.5k, из них $15.7k USDC→AERO + $0.6k USDC→USDC (залог USDC, кэш 0 → только своим капиталом; 0x0d9d7517/0xddcd62f4/0x605560b8). Флешем доступно ≈ $200 за 8.5 сут.
- Кэш 0 / util 100%: USDC $7.8M, cbETH $1.9M, EURC, MORPHO, USDS, MAMO.
- Наших боевых выстрелов с 14.10 — 3, все MoonwellSkipped(1); побед 0. Прод = HEAD (8/8 sha), тесты MW 179/179, V3 операторы 4/4, балансы 0.001–0.0018 ETH.
- Дыра PE: PROFIT_GATE_EXCL_GAS обнуляет газ в гейте, но plan_split получает gas_cost_per_unit → пыль = no_profit_route (Moonwell и Morpho); MOONWELL_STANDING_MIN_USD=5 тоже режет пыль.
- 0x689584e4 (долг WETH ≈$39k, залог cbETH+EURC с кэшем 0) под водой с 14.10 — флешем не взять, с 22.10 15:18 zero_size.
**Why:** владелец спрашивал «есть ли жизнь на Moonwell» после пролива.
**How to apply:** Moonwell = страховка краха (Dual) + класс залог-USDC, требующий капитала (владелец отказывал). Связано: [[project-moonwell-no-cash-collateral-2026-10-16]], [[project-le-base-perimeter-extra-2026-10-22]], [[project-moonwell-review-2026-10-15]].

**Ночь 22.10 (деплои):** aae38e21 (газ 0 в роутере MW+Morpho, STANDING_MIN 0.001) LIVE 20:59 → ОТКАТ 21:02: 15 пылевых стоящих позиций каждые 30 с → 429 в protocol pool, проход 40 с, пачка под N начала прохода → 14× MoonwellSkipped(4) deadline → soft-pause kill switch ВСЕГО движка. Владелец ответил KS-MW (add7fd54, свой KS у Moonwell) и KS-RACE (01dd37f0). 21:09 LIVE только п.3 (logs_ahead, 869a6157). MWRV2 5f2548cb (LIVE 22.10 21:26, 10 мин чисто; приёмка по первому пылевому выстрелу): дрейф цели реактивного прохода (TARGET_DRIFT), STALE_GUARD, газ 0 в роутере только Moonwell + 1 пыль за проход (DUST_USD=1). Стресс 22.10 21:05: −5% → $0, −20% majors $2.2k, −30% $12.9k (85–90% Dual).
**✅ Приёмка MWRV2 22.10 22:20:36:** первое наше взятие Moonwell — пылевой reactive 0x1ac09a63 WETH/USDC HF 0.9995, tx 0x1cfc3a1c… блок N+1 #15, конкурентов 0. Флеш Morpho USDC $0.019 → seize mWETH → WETH→EURC→USDC, профит $0.0013 (на 0x567e…), газ 1.45M×0.007 gwei ≈ $0.024 → нетто −$0.023 (ожидаемо: газ 0 в гейте). До 06:25 23.10: 1 выстрел, KS 0, tick_err 0, NRestarts 0.
**🔴 23.10 найдено (разбор задержек взятия):** с FT 15.10 Moonwell-хук не видит ~90% Dual-раундов WETH/cbBTC/cbXRP (WETH 16–22.10: 9–22 из 113–186 в сутки). Stream-лог `_doorbell_transmit` без `data` → `moonwell_feeds.decode_answer_updated` = None (нет updatedAt), а опросная копия режется `_is_duplicate(("oracle_tx", txh))` ДО `_mw.on_preconf_answer` (`services/flashblocks_feed.py:518-531`). MW-D и MW-PAID-D (страховка краха) фактически слепы. Взятие 22:20 — reactive в N*+2 (N*=52959144 ликвидируем, мы 52959146 #15; конкурентов 0), т.к. раунд 9533 до MW не дошёл. Фикс 5e69c3a8 LIVE 23.10 07:31 → [[project-mw-stream-ankr-2026-10-23]]: MW-STREAM — stream-лог несёт data=GENESIS+2·блок (363/363 раунда 22.10 сверены), дедуп MW по (agg, updatedAt) (поток угадывает roundId с ошибкой: 9533 при 9532); MW-ANKR — `_check_liquidatable` сначала через `morpho_gate.take_reserved_w3()` (Ankr, общий потолок 20k/сут), «да»→выстрел, иначе бесплатный пул; флаг MOONWELL_PREFLIGHT_RESERVED=1. Тесты 1528 ✅, дым Ankr на le-base 11–20 мс тёплый.
**Урок:** STANDING_MIN_USD не снижать; любое «берём пыль» — с лимитом на проход и до деплоя прогнать счёт кандидатов книги.
