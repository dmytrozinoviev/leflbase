---
name: project-le-base-feed-mismatch-cbeth-2026-10-13
description: "le-base 13.10 (+BR20 09:56: выстрел по разлоку Atlas и по transmit cbETH без confirm) — разбор ночного пролива: не-Atlas промахи = (1) cbETH/USDC 0x0ca10126 читает CBETH/USD (OCR2, без SVR), движок слушает Aave-адаптер; (2) разлок Atlas во флешблоке невидим (лента без SecondaryRoundIdUpdated)"
metadata:
  node_type: memory
  type: project
  originSessionId: fde34a1b-ee4e-40a3-80c7-2be42f17f717
  modified: 2026-10-13T12:21:25.814Z
---

Ночь 12→13.10: Base 176 ликвидаций Morpho ($47k, Atlas $46.9k), не-Atlas ADDRESSABLE ≈ $98; Arbitrum 8 (Atlas + WETH/LUSD ≈ $5, LUSD>$500 = swap_oog_skip by design). Сверка с цепью 1:1.

Причины (по коду прода /opt/le-base):
1. **cbETH**: `CHAINLINK_FEEDS["cbETH"]` = Capped cbETH/ETH/USD 0xB6E9 (Aave), а рынок cbETH/USDC 0x0ca10126 ($14.3M) читает CBETH/USD 0xd7818272 (agg 0x71E021bc, `AccessControlledOCR2Aggregator` — НЕ SVR, Atlas не участвует). Переподписка 28.08 (resolve_perimeter_feeds.py) покрыла только P2+WETH/cbBTC/tBTC, LST остались на Aave-адаптерах. Конкуренты бэкранят transmit в том же блоке (idx+2…+100). 30 дн: cbETH не-Atlas ADDRESSABLE $24.6k (в основном 08.10).
2. **cbXRP (досрочный разлок)**: `services/flashblocks_feed.py` фильтрует AnswerUpdated + Liquidate, но НЕ SecondaryRoundIdUpdated → разлок Atlas в preconf невидим; scheduler узнал через 2.4 с по запечатанному блоку, бэкранер `0xb0E7` (tip 1.25 gwei) взял остатки через 365 мс после флешблока Atlas.

Сверка всех рынков vs CHAINLINK_FEEDS — скрипт в scratchpad сессии (feeds.py: blue-api `marketId` + BASE_FEED_1/2). Остальные расхождения — exchange-rate фиды LST/WETH (мало движутся), LBTC (Moonwell/RedStone), cbZEC/USDe нет фида.

**Фикс BR19 (13.10 06:51 UTC, ea25fff6, ветка base/br15-cascade-0810):** cbETH → 0xd7818272; лента ловит SecondaryRoundIdUpdated(uint32) → `svr_apply_scheduler.on_preconf_unlock` (окно закрыто, множитель раунда/applied, wake); F1-b по безопасным ногам (`MORPHO_RATIO_SAFE_LEGS`, состояние confirm старше блока разлока; не-SVR фид); `_tip_mode` → race. Откат FLASHBLOCKS_SVR_UNLOCK=0 / MORPHO_RATIO_SAFE_LEGS=0. Приёмка: 07:03:15 UNLOCK(preconf) AAVE на 2.1–2.5 с раньше sealed; 07:04:12 oracle_preconf cbETH. Ждёт: первое не-Atlas взятие остатка после разлока / бэкран cbETH.
**BR20 (13.10 09:56, f80d4402, флаги SVR_SHOT_ON_UNLOCK=1, SVR_TRANSMIT_SHOT=1):** замер BR20-1 — реактивный путь достаёт $0.5k из $137k/30д, деньги в 0–1 флешблоке после триггера. BR20a: заранее подписанный выстрел раунда SVR уходит по разлоку Atlas из ленты (цели Atlas — откат; без разлока — откат no_unlock). BR20b: cbETH — прогрев ончейн-состояния HF<1.02 раз в 6 с, на transmit подпись без confirm. Ждёт приёмки по событию (`unlock FIRE` / `transmit FIRE` + квитанции). Проверка 12:13 UTC: Traceback 0, 87 раундов / 6 разлоков дошли до `on_unlock`, 19 transmit cbETH (`warm=0 fire=0`), ликвидируемых 0 → отправок 0 (рынок тихий, не дефект). Журнал — BR0 §6.2/§9 (`liquidation_engine_base_v2/docs/2026-10_BASE_PROGRAM/`).
**BR20x (13.10 12:35, без кода):** расширять `SVR_TRANSMIT_ASSETS` НЕЧЕГО — из 78 рынков Morpho Base (долг > $50k) transmit-деньги за 30 д только у 0x0ca10126 cbETH/USDC (CBETH/USD, $24.3k, уже BR20b); прочие OCR2 — курсы LST (X/WETH, 0), сторона долга USDC/EUR/CHF/SGD (0), AERO/USD (вне периметра, $14). Отчёт `runs/br20x_nonsvr_feed_scan_20261013.txt`, скрипт `liquidation_engine_base/scripts/br20/br20x_nonsvr_feed_scan.py`.
**RSS-1 (13.10 13:20, без кода):** RSS/USDC $222.7k от 09.10 — НЕ наш и не рыночный: рынок 0x1293c4e7 с ручным оракулом 0x22e2f66a (owner+setPrice); владелец передаёт оракул ликвидатору, тот в одной tx ставит цену $14.5/$0, ликвидирует, возвращает $50k. «$222.7k» = формула morpho_discovery repaid×(LIF−1) от $3.0M. Отчёт `runs/rss1_rss_usdc_oracle_set_in_tx_20261013.txt`. Предложено (без кода): fr=oracle_set_in_tx. «Тот же флешблок» — отложен; ждём боевое событие BR20.
Деплой при параллельной сессии в том же дереве — из `git archive <commit>` + rsync -c (рабочее дерево может содержать чужие новые файлы).

**Why:** владелец: «мы должны брать все, что не atlas».
**How to apply:** при разборе промахов le-base сначала сверять фид оракула рынка с CHAINLINK_FEEDS; фикс — cbETH → 0xd7818272 (или per-market feeds) + SecondaryRoundIdUpdated в ленту флешблоков. Связано: [[project-le-base-cascade-0810-first-live-fires]], [[project-le-base-br0-review-2026-10-04]].
