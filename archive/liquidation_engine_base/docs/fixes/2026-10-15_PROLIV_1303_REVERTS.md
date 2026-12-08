# Пролив 15.10 13:03–13:58 UTC (le-base): «реверты» и потери — разбор и фиксы

Код до: `206749f7` (MW-FIX, прод с 13:03:39). Окно: журнал с рестарта 13:03:39 до 13:58.

## 1. Что было

| # | Событие | Деньги | Причина |
|---|---|---|---|
| SF | Moonwell 0x2d7a6b61 USDC→AERO, HF 0.771 с 13:05; 13:22–13:23 три ликвидации конкурента 0xddcd62f4 | **$1 326** премии ($836 + $418 + $72) | `_reactive` армит только переход `previous ≤ 0 < sf`; позиция под водой с первого наблюдения (рестарт / пулы AERO с MW-FIX) не переходит никогда → «в книге, HF=0.767 — не кандидат» 17 мин |
| FT | Morpho transmit cbETH 52641031 / 52641556: 8 наших tx — MorphoSkipped | $82 / $525 призов | Ончейн: transmit idx 295 / 1323 → конкуренты idx 297–298 / 1324–1325 (следующий флешблок) → мы idx 385 / следующий блок idx 18–26. Transmit и чужие ликвидации видны **одним** опросом: звонок потока → опрос 40–513 мс, ~25% звонков протухают (429). Сам выстрел после обнаружения — 3–85 мс |
| BD | Выстрел $509.56 (0x8e88adeA, op 0x1C137093) — `insufficient funds` на всех путях | (проигран бы и так — конкурент idx 1324) | Кэш баланса перечитывается раз в час; свои tx 13:36 и 13:53 съели 0.00023 ETH: кэш 0.0036, реально 0.003365. Подрезка ставки посчитала от старого. cbXRP $5 554 (2.158M газа × 1.565 gwei = 0.00338 ETH) упал бы так же, не перехвати его Atlas |
| RL | Все `RACE_LOSS cost=n/a gas=…@0.0000gwei` | — | web3 отдаёт `l1Fee` hex-строкой (`'0x38f01bedb'`) → `int()` падал → весь расчёт в except; потолок `MAX_DAILY_RACE_LOSS_USD` был слеп |
| RC | 5 tx 52641557 — `cat=not_liquidatable` | — | Конкурент одной tx 0x8dfcb766 частично ликвидировал 5 заёмщиков сразу за transmit, остаток HF≥1 → MorphoSkipped(1). Это гонка; как not_liquidatable копит тормоз заёмщика, а все skip — глобальный 10/60 с → весь Morpho на 5 мин (сегодня не сработал) |

Ohio за то же время: 1 выстрел, реверт $0.22 — системного нет.

## 2. Фиксы

- **SF** `workers/moonwell_worker.py::_reactive` — стоящая позиция (sf>0 без перехода) повторяется раз в `MOONWELL_STANDING_RETRY_SEC=30` через ту же предпроверку контракта; пыль `< MOONWELL_STANDING_MIN_USD=5` не трогается. Строка `[MW] reactive crosses=N standing=K`.
- **FT** `services/flashblocks_feed.py` — кадр потока: сырая tx → RLP → `forward(address,bytes)` / OCR2 `transmit` → медиана наблюдений (декодер G7) → синтетический `AnswerUpdated` (round = последний из цепи + 1, хэш = keccak сырой tx) → тот же `_handle_answer_updated`. Опрос по-прежнему будится; его лог того же tx отсекается дедупом `("oracle_tx", hash)`, раунд учится из настоящего лога. Дубль двух трансмиттеров (та же цена того же агрегатора за 4 с) — отсекается (живой кадр: вторая tx status=0). Неверный раунд безопасен: `on_transmit` стреляет только при `round == warm.round + 1`. Сверка на 5 живых transmit: агрегатор и цена до wei 5/5. В `doorbell 60s` — `transmit из потока: direct= no_round= err=`.
- **BD** `cache/operator_pool.debit_balance_wei` + `receipt_collector` — расход каждой своей квитанции (gasUsed × effectiveGasPrice + l1Fee) списывается с кэша сразу (пол 1 wei — пустой остаётся «известным»).
- **RL** `receipt_collector._wei` — hex/int поля квитанции.
- **RC** `receipt_collector.reclassify_skip` — MorphoSkipped(1) при чужой ликвидации заёмщика во флешблоке → `competitor`; `circuit_breaker` — `competitor` не идёт в глобальный тормоз протокола.

Тесты: `tests/test_proliv_fixes_2026_10_15.py` (16), фикстура `tests/fixtures/ft_transmits_2026_10_15.json` — три настоящих transmit блока 52642038. Весь набор 1376 passed.

## 3. Откат (флаги `.env` + restart)

| Фикс | Флаг |
|---|---|
| SF | `MOONWELL_STANDING_RETRY_SEC=0` |
| FT | `FLASHBLOCKS_STREAM_TRANSMIT=0` |
| RC | `CB_GLOBAL_COUNT_COMPETITOR=1` (классификация — файлы из бэкапа) |
| BD / RL | файлы из бэкапа |

## 4. Приёмка — по событию

- FT: первый transmit с целями → `oracle_preconf … src=stream` раньше опроса; наши tx в том же блоке, что transmit, idx рядом с конкурентами. `direct>0` в `doorbell 60s`.
- SF: стоящая позиция с призом ≥ $5 → `[MW] reactive … standing=1` и выстрел / `no` предпроверки.
- BD/RL: `RACE_LOSS cost=$…` с ненулевой ставкой.
