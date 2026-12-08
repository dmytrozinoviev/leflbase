# liquidation_engine_base — ревью пайплайна по фактическому коду + план фиксов

**Дата ревью:** 2026-08-14
**Базовый документ:** `docs/2026-08-14_PIPELINE_ACTUAL.md` (описание пайплайна)
**Метод:** прямое чтение hot-path кода (`workers/morpho_gate.py` → `core/adapters/morpho_adapter.build_liquidation` → `analysis/calldata_encoder` → `contracts/src/FlashLiquidatorProtocol.sol`), фидера/дискавери, broadcast/receipt; сверка с реальными данными рынка Base (blue-api) и метриками инстанса (CloudWatch).
**Коммит на момент ревью:** `fbf475b8`

---

## Вердикт

🔴 **Движок к бою не готов.** Есть блокер (B1), при котором **каждый** файр по Morpho гарантированно ревертит — на обоих рынках, где лежат деньги (cbBTC/USDC $1.28B, USDe/USDC $318M).

Пока B1 не исправлен — `SNIPER_DRY_RUN` должен оставаться `true`.

> 📍 **Актуальный вердикт готовности — в самом конце документа**, блок «🎯 ГОТОВНОСТЬ К БОЮ» (повторный проход по коду после всех фиксов, 2026-08-14 вечер). Там же 5 открытых блокеров и 5 пунктов «мешает побеждать» с порядком работ. Всё, что выше, — история ревью и закрытые пункты.

> **Читать вместе со статусами ниже (обновление 2026-08-14).** Вердикт выше — состояние на момент ревью. В коде **локально** закрыто всё, кроме инфраструктуры: B1–B4, C1–C2, D1–D4. Открыты C3 (инстанс t3.micro throttled) и C4 (прямой замер после деплоя). 🔴 Но на **сервере** вердикт по-прежнему в силе буквально: там код от 11–12 августа с живым B1 и `SNIPER_DRY_RUN=false` (см. C3).

---

## ✅ Статус 2026-08-14 (сессия фиксов B1–B4)

**Блокеры файра закрыты: B1 ✅, B2 ✅, B3а+B3б ✅, B4 ✅.** Тесты: 417 passed (было 415), 4 падения — доналоговый baseline, не связан с Morpho (`test_morpho_discovery` ×2, `test_sniper_gates::TestHappyPath` ×2 — падали и до правок).

Что сделано:
- `core/adapters/morpho_adapter.inv_lif_wad()` — целочисленная копия Morpho's LIF; `plan_liquidation()` — единый источник размера (кап по глубине → кламп §3.7 → буфер), им же пользуется экономический гейт;
- `confirm_liquidatable()` вернул третий элемент — свежее on-chain состояние; гейт стреляет calldata, собранной на нём;
- буфер flash 1% → 0.3% (`MORPHO_FLASH_BUFFER_BPS`), deadline разведён с TTL (`MORPHO_TX_DEADLINE_SEC=120`);
- `config.route_liquidity_usd()` + `UNISWAP_POOL_LIQUIDITY_USD` — проверенная глубина маршрутов, кап `MORPHO_MAX_POOL_IMPACT_PCT=0.5%` TVL;
- тесты `test_morpho_calldata` / `test_morpho_hardening` секция D переписаны: ожидание repaid берётся из НЕЗАВИСИМОГО `_bonus_from_lltv`, а не пересчитывается той же формулой, что и код.

**`SNIPER_DRY_RUN` остаётся `true`:** B1 закрыт, но живыми остаются C1 (газ-стратегия — без неё мы технически стреляем, но проигрываем гонки), C2 (confirm на бесплатной ноде + блокировка event loop) и C3 (инстанс throttled). Первый боевой файр — после этапа 3.

---

## ✅ Статус 2026-08-14 (сессия фиксов C1–C4)

**Код закрыт: C1 ✅, C2 ✅. Инфраструктура: C3 ⬜ отложена решением, C4 🟠 телеметрия готова, прямой замер после деплоя.** Тесты: **429 passed** (было 417), те же 4 падения — доналоговый baseline, не связан с Morpho (`test_morpho_discovery` ×2, `test_sniper_gates::TestHappyPath` ×2).

- **C1** — файр Morpho подписывается как EIP-1559 type-2, priority fee привязан к оценке прибыли (15%, кап 50 gwei/газ), headroom над baseFee ×3 бесплатен. Откат одной env-переменной `GAS_TX_TYPE_2=0`.
- **C2** — confirm ушёл на платный Alchemy с явной fallback-цепочкой (фолбэк только по НЕразрешимому ответу, fail-CLOSED сохранён) и снят с event loop через `asyncio.to_thread`.
- **C4** — heartbeat `[MORPHO_REFRESH]` теперь печатает время цикла с разбивкой по фазам и `throttle_wait` пула; `PROTOCOL_POOL_RPS` вынесен в env. Косвенный замер по живым логам сервера: **цикл ≈16–20s вместо заявленных 5s**, `refreshed` упирается в кап 400 почти каждый цикл → тир near-liq (5s) де-факто не работает.

**🔴 Главное, что нашлось попутно (не в списке ревью):** на сервере `SNIPER_DRY_RUN=false` при коде от 11–12 августа, где баг B1 ещё живой (подробности в C3). Пользователь решил сервер не трогать — риск зафиксирован, не устранён.

---

## ✅ Статус 2026-08-14 (сессия фиксов D1–D4)

**Код закрыт: D1 ✅, D2 ✅ (ранее), D3 ✅ (ранее), D4 ✅.** Тесты: **463 passed** (было 429), те же 4 падения — доналоговый baseline, не связан с Morpho (`test_morpho_discovery` ×2, `test_sniper_gates::TestHappyPath` ×2).

- **D1** — классификатор ревертов и форензика конкурента научены Morpho. Главное: `"position is healthy"` (обычная проигранная гонка) больше не идёт в generic `revert` → не кормит kill switch и `MAX_DAILY_LOSS_USD`. Заодно: строки `FLP:`, Panic(0x11) как over-repay, газовые эвристики по `MORPHO_GAS_LIMIT`, Morpho-`Liquidate` в `_detect_competitor`, и Morpho-версия post-revert re-verify (без неё вся защита FIX-2.3 на Base была мертва).
- **D4** — четыре мелочи закрыты: `pool_exhausted` Aave больше не глушит Morpho, стейл-комментарии убраны, стейблы получили $1-фолбэк в `get_price`, OOG-порог следует за `MORPHO_GAS_LIMIT`.

D2 и D3 в этой сессии перепроверены по коду — оба действительно закрыты ранее (докстринг `_bonus_from_lltv` содержит верные 4.38%/1.68%; `_estimate_profit_usd` делегирует в `estimate_net_profit_usd`).

**`SNIPER_DRY_RUN` локально остаётся `true`.** Из списка ревью открытыми остались только инфраструктурные C3 (инстанс) и C4 (прямой замер после деплоя) — оба требуют трогать сервер, что пользователь решил не делать 2026-08-14.

---

## Как пользоваться этим документом

Идём сверху вниз по разделу «Порядок работ». Каждый пункт закрываем и ставим отметку в чек-листе внизу. Каждый пункт содержит: где, что не так, чем доказано, как чинить.

---

# 🔴 БЛОКЕРЫ

## B1. Формула `repaid` неверна → revert на каждом файре

**Где:** `core/adapters/morpho_adapter.py:227` (и зеркально в клампе `:230`)

```python
repaid = (seized * oracle_price * lltv_wad) // (ORACLE_PRICE_SCALE * _LLTV_SCALE)
```

**Что не так.** Morpho Blue считает возврат так:

```
seizedAssetsQuoted = seized × price / 1e36
repaidAssets       = seizedAssetsQuoted / LIF
1/LIF              = 1 − 0.3·(1 − lltv) = 0.7 + 0.3·lltv      (LIF капается на 1.15)
```

Код умножает на `lltv`, а надо — на `0.7 + 0.3·lltv`.

**Доказательство (внутреннее противоречие в репозитории).** Правильная формула LIF **уже есть** в `services/morpho_positions_fetcher.py:134` `_bonus_from_lltv()` — она считает ровно `LIF = min(1.15, 1/(0.3·lltv + 0.7))`. Два места одного репозитория противоречат друг другу, и в calldata попадает неверное. Косвенно: если бы `repaid = Q × lltv` было верно, incentive при lltv=0.86 составлял бы `1/0.86 − 1 = 16.3%` — выше хардкапа Morpho (`MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18`).

**Последствие.** `flash_amount = repaid × 1.01`, контракт делает `approve(MORPHO, amount)` (`FlashLiquidatorProtocol.sol:596`) — Morpho тянет больше, чем заапрувлено и чем есть на балансе:

| рынок Base (blue-api, 2026-08-14) | lltv | flash даём | Morpho тянет | итог |
|---|---|---|---|---|
| cbBTC/USDC — **$1.28B долга / $2.27B колл.** | 0.86 | 0.869·Q | 0.958·Q | **revert** |
| USDe/USDC — **$318M долга** | 0.915 | 0.924·Q | 0.9745·Q | **revert** |
| WETH/USDC — $73M долга | 0.86 | 0.869·Q | 0.958·Q | **revert** |

Буфер 1% спасает только при `lltv ≥ 0.986`. Таких рынков на Base нет (кроме HERMES-фейков с wash-долгом, они и так отфильтрованы whitelist'ом).

**Второй слой поломки — кламп «§3.7» не срабатывает.** При HF≈1 код получает `repaid == borrow_raw` ровно → условие `repaid > borrow_raw` False → клампа нет. Реально `repaid ≈ (0.7+0.3·lltv)/lltv × borrow_raw ≈ 1.11 × borrow_raw` → underflow на `position.borrowShares -= repaidShares` внутри Morpho → тоже revert.

**Тесты закрепляют баг.** `tests/test_morpho_calldata.py:95` и `:110` воспроизводят ту же неверную формулу — тесты зелёные и бесполезные. Их надо переписать вместе с фиксом.

**Фикс:**

```python
_WAD = 10**18
_CURSOR = 3 * 10**17          # Morpho LIQUIDATION_CURSOR = 0.3e18
_MAX_LIF_WAD = 115 * 10**16   # MAX_LIQUIDATION_INCENTIVE_FACTOR = 1.15e18

inv_lif_wad = _WAD - (_CURSOR * (_WAD - lltv_wad)) // _WAD
inv_lif_wad = max(inv_lif_wad, (_WAD * _WAD) // _MAX_LIF_WAD)   # учесть cap LIF=1.15

# прямая:
repaid = (seized * oracle_price * inv_lif_wad) // (ORACLE_PRICE_SCALE * _WAD)

# обратная (в клампе), вместо текущей строки :230:
seized = (target_repaid * ORACLE_PRICE_SCALE * _WAD) // (oracle_price * inv_lif_wad)
```

**Критерий приёмки:** unit-тест, где для lltv ∈ {0.625, 0.86, 0.915, 0.945, 0.98} `repaid` совпадает с `seized_quoted / LIF` в пределах округления, а `flash_amount ≥ repaid` при любом lltv; тест на HF чуть ниже 1 — кламп обязан сработать и дать `repaid ≤ borrow_raw`.

**✅ ЗАКРЫТО 2026-08-14.** `inv_lif_wad()` в `core/adapters/morpho_adapter.py` — целочисленная копия Morpho's `liquidationIncentiveFactor` (включая floor 1/1.15 от кэпа LIF); прямая формула округляет **вверх** (Morpho считает `wDivUp`/`toSharesUp` — флеш не должен быть коротким ни на вей), обратная — вниз. Кламп §3.7 теперь срабатывает и на HF≈1 (тест `test_clamp_engages_just_below_hf_one`). Тесты `tests/test_morpho_calldata.py` + секция D `tests/test_morpho_hardening.py` переписаны: ожидание repaid берётся из независимого `_bonus_from_lltv`, свип по lltv ∈ {0.625, 0.86, 0.915, 0.945, 0.98}, инвариант `flash ≥ repaid` проверяется на каждом.


---

## B2. Буфер flash 1% съедает incentive на high-lltv рынках

**Где:** `core/adapters/morpho_adapter.py:235` (`flash_amount = repaid * 101 // 100`) в связке с `FlashLiquidatorProtocol.sol:610`.

**Что не так.** Контракт требует

```solidity
require(finalBalance >= repayAmount + minProfitWei);   // repayAmount = flashAmount + premium
```

— то есть требование привязано к **flashAmount**, а не к фактическому `repaid`. Остаток `flash − repaid` лежит на контракте, но в требование не засчитан. Значит буфер вычитается из маржи напрямую:

нужно `LIF·(1 − swap_fee) − 1 − buffer ≥ (premium + minProfit)/repaid`

| lltv | бонус (LIF−1) | после буфера 1% + swap fee | вердикт |
|---|---|---|---|
| 0.86 | 4.38% | ≈3.3% | ок |
| 0.915 | 2.61% | ≈1.5% | тонко |
| 0.945 | 1.68% | ≈0.6% | на грани |
| 0.965 | 1.06% | ≈0.01% | **revert** |
| 0.98 | 0.60% | <0 | **всегда revert** |

**Фикс (Python-only, редеплой не нужен):**
1. Уменьшить буфер до 0.2–0.3%.
2. Пересобирать calldata на **свежем** `oracle_price`: `confirm_liquidatable()` уже возвращает его (`morpho_gate.py:178`), сейчас он используется только для обновления `morpho_oracle_cache` — а calldata остаётся собранным на снапшоте до 30s давности. Собирать calldata из данных confirm'а → буфер можно держать минимальным безопасно.

**Критерий приёмки:** при lltv=0.945 и репрезентативном размере расчётный `swapOut_min` проходит; тест на то, что calldata пересобирается по цене из confirm, а не из record.

**✅ ЗАКРЫТО 2026-08-14.** Буфер → `MORPHO_FLASH_BUFFER_BPS = 30` (0.30%). `confirm_liquidatable()` теперь возвращает `(verdict, oracle_price, state)` со свежими `collateral_raw/borrow_raw/oracle_price` из того же multicall (без лишнего RPC); confirm перенесён **до** сборки calldata, гейт пересобирает её на подтверждённом состоянии и **повторно** проверяет прибыльность на нём (тесты `test_calldata_rebuilt_on_confirmed_state`, `test_unprofitable_on_confirmed_state_skips`). Предрасчитанная `pre_calldata` осталась только фолбэком (confirm выключен / не отдал state).

---

## B3. Нет гейта глубины пула / слиппаджа на живом Morpho-пути

**Где:** `core/adapters/morpho_adapter.has_swap_route()` + `workers/morpho_gate.py:146`.

**Что не так.** `has_swap_route()` проверяет только *наличие* записи в `UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS`, но не глубину. У Aave-пути были GATE2 `pool_pre_fire` + GATE_BAL (проверка депта); у Morpho-пути — ничего.

**Цифры.** Главный рынок Base — cbBTC/USDC, $1.28B долга. Наш маршрут cbBTC→USDC fee=500 = **$8.37M** ликвидности (`config.py:1233`). Ликвидация на $500k = 6% TVL пула → слиппадж съедает весь бонус 4.38% → либо `amountOutMinimum` revert (сжигаем газ, кормим circuit breaker), либо убыток. LST-маршруты ещё тоньше: wstETH/WETH $97k, cbETH/WETH $35k, weETH/WETH $28k → потолок ~$5–10k на ликвидацию.

**Фикс:**
- **(а)** кап `seized` по глубине пула — Morpho разрешает **частичную** ликвидацию, это наш инструмент, а не ограничение. Большую позицию режем на исполнимый кусок вместо того, чтобы не стрелять/реверить.
- **(б)** `_estimate_profit_usd` должен вычитать swap fee + оценку слиппаджа + газ (см. D3).
- **(в)** *(отдельный этап, требует редеплоя)* интеграция Aerodrome для Morpho-пути.

**✅ (а)+(б) ЗАКРЫТО 2026-08-14.** `config.route_liquidity_usd()` — глубина **тончайшей ноги** маршрута по таблице `UNISWAP_POOL_LIQUIDITY_USD` (те же проверенные dexpaprika-числа, что стояли комментариями в `UNISWAP_FEE_TIERS`; WETH/USDC и WETH/cbBTC перепроверены 14.08: $9.98M и $10.5M). `plan_liquidation` режет `seized` до `MORPHO_MAX_POOL_IMPACT_PCT = 0.5%` TVL → частичная ликвидация вместо промаха. `estimate_net_profit_usd` считает net по этому же размеру: `seized_usd×(1−swap_fee)×(1−slippage) − flash − premium − gas` (это ровно то, что связывает `amountOutMinimum` контракта). Таблица СТАТИЧНАЯ намеренно: живой `get_pool_tvl()` покрывает только Aave-пары и завышает при неудачном token0-порядке, а завышение здесь = снятие капа.

**Что это значит для стратегии (в):** потолок одного файра теперь измерим — cbBTC/USDC $41.8k, WETH/USDC $49.5k, USDe/USDC $5k, но wstETH/WETH $486 и cbETH/WETH $174. LST-хвост на UniV3 практически неберущийся; это цена отсутствия Aerodrome, и она посчитана.

**✅ (в) ЗАКРЫТО 2026-08-14 — контракт v4 задеплоен.** `liquidateMorphoAerodrome` (OP=11): плечо Aerodrome SlipStream (пул по `tickSpacing`) + опциональный UniV3-хвост mid→loan. Venue выбирается по деньгам (`config.swap_route_candidates` + скоринг в `plan_liquidation`), не по глубине: `profit ≈ notional × [(1−fee)(1−slippage) − 1/LIF]`, при расхождении <2% выигрывает более дешёвый/короткий маршрут (глубина — снимок, а комиссии SlipStream динамические).

Что изменилось в потолках (0.5% глубины выбранного маршрута):

| маршрут | было (UniV3) | стало | ×  |
|---|---|---|---|
| cbETH→USDC | $174 | **$19,560** | 112 |
| wstETH→WETH | $486 | **$13,288** | 27 |
| LBTC→USDC | **нет маршрута** | **$16,973** | ∞ |
| AAVE→USDC | $112 | **$6,435** | 57 |
| weETH→WETH | $140 | **$2,864** | 20 |
| tBTC→USDC | $123 | **$1,012** | 8 |
| WETH→USDC | $49,500 | $56,857 | 1.15 |
| cbBTC→USDC | $41,850 | $49,500 | 1.18 |
| USDe/cbXRP/SOL | — | без изменений | Aerodrome-пула нет или он мёртв |

Заодно в v4 исправлен корень B2 на уровне контракта: `amountOutMinimum` привязан к `repaidAssets + premium + minProfit`, а не к `flashAmount + …` — неизрасходованная часть флеша не покидает контракт, и брать её с свопа было чистым налогом на весь буфер.

**Про (в) — поправка к §10.2 документа `2026-08-14_PIPELINE_ACTUAL.md`.** Там вопрос Aerodrome закрыт как «менять нечего». Формально верно: Camelot в Morpho-контракте никогда не было, замену делать не над чем. Но по сути упущен вывод самого research'а (`project_le_base_phase6_dex_venue_research_2026-08-11`): на Base ликвидность живёт на Aerodrome, а единственный **живой** путь стоит на тонком UniV3. `liquidateAerodrome` в контракте есть — но только для Aave-стороны, которая выключена. Это не «расхождение доки и кода», это стратегический пробел.

---

## B4. `deadline` = build_time + 30s при TTL calldata = 30s → нулевой запас

**Где:** `core/adapters/morpho_adapter.py:251` — `deadline = int(time.time()) + TX_DEADLINE_SEC` (=30, `config.py:846`), при `MORPHO_PRECALLDATA_MAX_AGE_SEC = 30` (`config.py:364`).

**Что не так.** Calldata (вместе с зашитым в неё deadline) переиспользуется до 30 секунд. Файр на 29-й секунде + 2–4s до инклюзии → `require(deadline == 0 || block.timestamp <= deadline)` (`FlashLiquidatorProtocol.sol:231`) → `"FLP: EXPIRED"`.

**Фикс:** `TX_DEADLINE_SEC = 90..120`, либо TTL precalldata ≤ 10s. (Если делаем B2 с пересборкой calldata по confirm — проблема снимается автоматически, но константу всё равно стоит развести с TTL.)

**✅ ЗАКРЫТО 2026-08-14.** Свой `MORPHO_TX_DEADLINE_SEC = 120` (общий `TX_DEADLINE_SEC=30` остался за Aave-путём) — запас ≥90s поверх TTL переиспользования. Инвариант закреплён тестом `test_deadline_outlives_precalldata_ttl`, который упадёт, если кто-то поднимет TTL к дедлайну.

---

# 🟠 КОНКУРЕНТОСПОСОБНОСТЬ

## C1. Газ-стратегия построена на неверной модели Base

**Где:** `config.py:809-810`, `cache/gas_cache.get_fire_gas_price_wei`, `workers/morpho_gate.py:200-204`.

**Что не так.** Комментарий `config.py:809`: *«Base FIFO-подобный mempool через sequencer: gas не даёт приоритета, важна latency»* — это перенос арбитрумовской модели. Base — op-geth: блок собирается стандартным `TransactionsByPriceAndNonce`, то есть **внутри блока/flashblock порядок по priority fee**. Latency решает попадание в 200ms-окно; при равном попадании выигрывает тот, кто платит больше.

**Сейчас:** legacy type-0 tx, `GAS_MULTIPLIER_ATTACK = 1.02`, `GAS_FIRE_FLOOR_WEI = 0.125 gwei`, `GAS_FIRE_MAX_WEI = 0.75 gwei`. При `MORPHO_GAS_LIMIT = 800k` потолок нашей ставки = 0.0006 ETH ≈ **$2.5**. На ликвидации cbBTC с прибылью $10k мы отдаём максимум $2.5 и проигрываем любому, кто ставит 5–50 gwei ($20–160).

**Фикс (Python-only):**
- **(а)** перейти на **type-2** tx (`maxFeePerGas` / `maxPriorityFeePerGas`) — тогда переплаты нет: платим `baseFee + tip`, потолок `maxFee` можно поднимать безопасно (это же снимает всю оговорку про «на Base legacy-tx платит gasPrice целиком» из `gas_cache.py`).
- **(б)** profit-пропорциональный tip: газ ≤ 10–20% от `est_profit`, с абсолютным капом.

**Это единственный пункт, который отделяет «движок технически работает» от «движок реально берёт ликвидации».**

**✅ ЗАКРЫТО 2026-08-14.** Файр Morpho подписывается как **type-2** (`workers/morpho_gate.py`: `type: 2` + `maxFeePerGas`/`maxPriorityFeePerGas` из новой `cache.gas_cache.get_fire_fee_params_wei`). Модель ставки:

```
maxPriorityFeePerGas = clamp(GAS_TIP_PROFIT_PCT × est_profit_usd / eth_usd × 1e18 / gas_limit,
                             GAS_TIP_FLOOR_WEI, GAS_TIP_MAX_WEI)
maxFeePerGas         = baseFee × GAS_BASEFEE_HEADROOM + tip
```

- `GAS_TIP_PROFIT_PCT = 0.15` — tip это прямой вычет из прибыли (`estimate_net_profit_usd` считает газ по baseFee, tip'а не знает), поэтому на руках всегда ≥85% оценки;
- `GAS_TIP_MAX_WEI = 50 gwei` — абсолютный потолок на единицу газа: при `MORPHO_GAS_LIMIT=1.4M` это ≤0.07 ETH (~$280) за tx, перекрывает наблюдаемый диапазон конкурентов (5–50 gwei) и защищает от кривой оценки прибыли/цены ETH;
- `GAS_BASEFEE_HEADROOM = 3.0` — под type-2 незанятый headroom не оплачивается, поэтому спайк baseFee между подписью и включением переживается бесплатно (на Arbitrum это же лечили задранным floor'ом, FIX-S5c);
- fail-safe = **пол, а не отказ**: нет цены ETH / нет оценки прибыли → tip падает к `GAS_TIP_FLOOR_WEI`, но tx всё равно уходит (пропустить ликвидацию хуже, чем недоплатить tip);
- `GAS_TX_TYPE_2=0` в env — мгновенный откат на прежний legacy-путь без правки кода.

Добавлен `cache.gas_cache.update_base_fee_wei/get_base_fee_wei` — RAW `baseFeePerGas` пишется отдельно от `_gas_price_gwei` (там лежит baseFee×1.15), иначе headroom множился бы на headroom. Пишут оба места, где читается блок: bootstrap и `_maintenance_loop` в `workers/sniper_loop.py`.

Тесты: `test_fire_is_type2_with_basefee_headroom` (подписанная tx реально type-2, maxFee > tip), `test_tip_scales_with_profit_and_is_capped` (пыль ≠ $10k приз; потолок; фолбэк к полу без цены ETH), `test_legacy_fallback_when_type2_disabled`.

⚠️ Оставлено осознанно: Aave/Compound-гейты (`sniper_gates.py`, `compound_gate.py`, пресайн в `decision_worker`) остались на legacy type-0 — оба протокола на Base выключены, а их путь строит tx заранее (пресайн), т.е. перевод требует отдельной работы с пере-подписью, а не замены полей.

---

## C2. Авторитетный pre-fire confirm — на бесплатной ноде и блокирует event loop

**Где:** `workers/morpho_gate.py:61-69` (`_get_confirm_fetcher`).

**Что не так.**
1. Использует `config.RPC_NATIVE` = `https://mainnet.base.org` — тот самый публичный эндпоинт, который уже отдавал 429 (VIRGINIA.md, п.3 рисков). Timeout 250ms, поведение **fail-CLOSED**: 429/таймаут = мы не стреляем, конкурент стреляет.
2. `confirm_liquidatable` → `w3.eth.call` — **синхронный**, а вызывается из `async try_execute_morpho` внутри asyncio-цикла. На каскаде из N кандидатов блокируем весь event loop на N × 250ms.

**Фикс:** платный Alchemy (`RPC_RECEIPT`) как primary для confirm + явная fallback-цепочка; вынести вызов в `run_in_executor`/`asyncio.to_thread` либо перевести на async-HTTP.

**✅ ЗАКРЫТО 2026-08-14.**

1. `_get_confirm_fetcher()` (один эндпоинт) → `_get_confirm_fetchers()`: упорядоченная цепочка **Alchemy (`RPC_RECEIPT`, платный) → base.org → publicnode → Lava**, дедуп по URL, пустые пропускаются. Пробуется первые `MORPHO_CONFIRM_MAX_ENDPOINTS = 2` — дальше идти дороже, чем стоит сам шанс.
2. Фолбэк движется **только по НЕРАЗРЕШИМОМУ ответу** (`verdict is None` = RPC error/timeout). Решённый вердикт авторитетен и обрывает цепочку сразу: «позиция здорова» нельзя перепроверять на следующей ноде, пока какая-то не скажет обратное — иначе мы бы сами себе выдавали разрешение стрелять по здоровой позиции. Fail-CLOSED сохранён: все ноды промолчали → `None` → скип.
3. Вызов ушёл с event loop — `await asyncio.to_thread(_confirm_sync, …)`. Раньше блокирующий `w3.eth.call` из `async try_execute_morpho` замораживал ВСЕ корутины на N × 250ms при каскаде из N кандидатов.

Тесты: `test_confirm_falls_back_to_second_endpoint` (таймаут платной ноды не стоит нам файра), `test_confirm_healthy_verdict_stops_the_chain` (решённый вердикт не переспрашивается), `test_confirm_does_not_block_the_event_loop` (параллельный тикер продолжает тикать, пока confirm спит 300ms).

---

## C3. Сервер задушен по CPU — измерено, не гипотеза

**Данные CloudWatch, `i-0ca894046af1a6774`, за 6 часов до 2026-08-14 ~10:40 MSK:**

```
CPUCreditBalance:  2.50 → 1.86 → 1.33 → 0.80 → 0.17 → 0.00
CPUUtilization:    10.6   10.6   10.4   10.5   10.6   10.7  %
```

Нулевой баланс кредитов + идеально плоская линия ровно на baseline t3.micro = инстанс упёрся в потолок и **throttled**. Это ровно урок Ohio 2026-05-26 (`project_cpu_throttle_root_cause.md`), который VIRGINIA.md записала как «осознанно принятый риск» — риск уже реализовался. Все latency-бюджеты (250ms confirm, near-tier 5s, attack sweep 8s) сейчас физически не выполняются.

**Фикс:** non-burstable инстанс (c6i.large / c7i.large), как на Ohio.

**⬜ ОТЛОЖЕНО решением пользователя 2026-08-14.** Апгрейд требует stop/start, а у инстанса **нет Elastic IP** — публичный `34.228.31.133` сменился бы. Рекомендация при возврате к пункту: c6i.large (~$62/мес против ~$7.6) **вместе с** аллокацией EIP, чтобы следующий ресайз уже не менял адрес. t3.small/medium не решают класс проблемы — та же burstable-модель, просто baseline 20/40% вместо 10%.

**🔴 SSH восстановлен 2026-08-14 — и то, что за ним нашлось, важнее самого C3:**

- в SG `sg-0188d12698d074b0b` добавлено правило `188.125.171.241/32:22` (`sgr-0c9318b21f800adef`) — при смене IP правило нужно обновлять/удалять;
- **серверный `SNIPER_DRY_RUN=false`**, при этом `/opt/le-base/` содержит код от **11–12 августа** (`inv_lif_wad` в `core/adapters/morpho_adapter.py` отсутствует → внутри живёт баг B1) и `MORPHO_CONTRACT_ADDRESS=0x36650e1e…` (не v4 `0x204Ff7DB…`). То есть движок **заряжен и вооружён неверной формулой**;
- денег пока не потеряно: за 24ч `liquidatable=0`, ни одного файра в логе;
- пользователь решил 2026-08-14 сервер **не трогать** — состояние зафиксировано здесь как известный риск, а не как «проверено, всё в порядке».

**Побочно, найдено там же (мешает любой форензике):** юнит запускает `/opt/le-base/venv/bin/python3 main.py` без `-u` и без `PYTHONUNBUFFERED` → stdout блочно буферизуется, и journald получает логи **пачками раз в ~60s**. Все строки внутри пачки имеют ОДНУ временную метку (наблюдалось: `[MORPHO_REFRESH]` и `[MORPHO_DISCOVERY]` ровно в `:08` каждой минуты). Любой вывод о каденции/latency по таймстампам журнала на этом сервере недействителен. Фикс — одна строка `Environment=PYTHONUNBUFFERED=1` в юните; **сделать до** замера C4, иначе новый heartbeat будет читаться так же криво.

---

## C4. Пропускная способность protocol-пула не сходится с заявленными каденциями

**Где:** `services/rpc_protocol_pool.py:32` (`PROTOCOL_POOL_RPS = 3.0`), `workers/morpho_scan_worker.py` (`_LOOP_SEC = 5.0`).

**Что не так.** Каждый `_slot()` = один multicall. Один цикл `morpho_refresh_worker` делает три `_scan` (priority / due / admission), каждый: 1 × `_read_market_states` + по multicall на каждые 50 адресов **в каждом рынке**. При десятках активных рынков это 50–150 RPC на цикл → при 3 req/s цикл занимает 17–50s вместо 5s. Тиры «near-liq 5s» и «HOT 30s» де-факто не соблюдаются. Каденцию реально держит только `morpho_attack_refresh` (`skip_throttle=True`), но у него cap 60 позиций.

Плюс стартовый `seed_scoping_map_once()` гоняет `active_borrowers` по всему census: 61.7k / 50 ≈ 1236 multicall при 3 req/s ≈ **7 минут полностью занятого пула**, в течение которых рефреш стоит.

**Фикс:** сначала **замерить** по heartbeat `[MORPHO_REFRESH]` реальное время цикла на сервере. Если >> 5s — поднимать RPS и/или выносить near-liq/attack в отдельный бюджет, а стартовый seed переводить на низкоприоритетный слот.

---

### 🟠 Статус 2026-08-14: телеметрия готова, прямой замер заблокирован; косвенный замер сделан

**(1) Поправка к самому пункту.** Абзац про стартовый seed **неверен**: `seed_scoping_map_once()` → `_fetch_market_borrowers()` — это пагинированный **GraphQL к blue-api по HTTP**, он вообще не ходит в `rpc_protocol_pool` и не занимает его слоты. 1236 multicall / 7 минут занятого пула — ошибка ревью. Реальная стартовая нагрузка на пул — это admission-скан, а он и так капнут 300/цикл.

**(2) Телеметрия добавлена (без неё «замерить» было невозможно — heartbeat не печатал ни времени цикла, ни RPC).**
- `services/rpc_protocol_pool.get_slot_stats(reset=)` — счётчик прошедших через пул вызовов и **чистого времени ожидания троттла**. Второе число ключевое: если `throttle_wait` сопоставим с длиной цикла, узкое место — наш собственный бюджет, а не latency провайдера.
- `workers/morpho_scan_worker`: в `_stats` появились `loop_sec` / `loop_max_sec` / `t_prio` / `t_due` / `t_adm`, и heartbeat печатает
  `loop=X.Xs (max Y.Ys; prio A / due B / adm C) | rpc=N in 50s, throttle_wait=W.Ws`.
- `PROTOCOL_POOL_RPS` вынесен в env (`config.py`) — после замера тюнинг это одна переменная, а не правка кода.

**(3) Прямой замер заблокирован:** heartbeat с этими полями есть только в новом коде, а сервер решением от 2026-08-14 не деплоится (см. C3). Плюс до замера обязателен `PYTHONUNBUFFERED=1` — иначе журнал врёт таймстампами (там же).

**(4) Косвенный замер по РЕАЛЬНЫМ логам сервера (12:35–12:54 UTC+3, 20 heartbeat-семплов) — вывод пункта подтверждается:**

```
watchlist ≈ 4805–4825 | hot=59  maint≈1450  obs≈3320  liquidatable=0
refreshed=400 в 19 из 20 семплов   ← это ровно _REFRESH_CAP
admitted=300 во всех 20            ← это ровно _ADMISSION_BATCH
```

Установившийся спрос на рефреш из тиров:

```
hot   59 / 30s   =  1.97 /s
maint 1450 / 70s = 20.71 /s      ← доминирует
obs   3320 / 1800s = 1.84 /s
                    ───────
                    24.5 /s
```

`refreshed` упирается в кап 400 практически каждый цикл, значит спрос ≥ пропускной способности, и в равновесии `400 / T = 24.5/s` → **T ≈ 16s**. При проектных `_LOOP_SEC = 5s` за цикл набегало бы ~123 due — кап 400 не был бы виден ни разу. Отсюда:

- фактический цикл рефреша **≈16–20s вместо 5s** (≈3–4×);
- спрос ≥ капа ⇒ копится очередь: тир **near-liq (5s) не соблюдается вообще**, HOT (30s) — на грани;
- каденцию у линии реально держит только `morpho_attack_refresh` (`skip_throttle=True`), но у него cap 60 позиций.

**Что делать после деплоя (не «на глаз», а по числам heartbeat'а):** если `throttle_wait` ≈ `loop` — узкое место наш `PROTOCOL_POOL_RPS=3.0`, и это калибровка «на одного бесплатного провайдера», перенесённая с Arbitrum; в ринге 20 провайдеров, но троттл ГЛОБАЛЬНЫЙ, а `get_protocol_w3()` всегда возвращает первого доступного → весь бюджет упирается в один эндпоинт. Два пути: поднять RPS (быстро, риск 429 на publicnode) либо шардить слоты по провайдерам (правильно, но это уже переделка выбора провайдера). Если же `throttle_wait` мал, а `loop` велик — упор в CPU, и это C3, а не C4.

---

# 🟡 ТОЧНОСТЬ И ТЕЛЕМЕТРИЯ

## D1. Классификатор revert не знает Morpho

**Где:** `services/receipt_collector._classify_revert` (:487) и `_detect_competitor` (:548) — обе написаны только под Aave-строки.

- Morpho `"position is healthy"` (нормальная проигранная гонка) → падает в generic `"revert"` → идёт в `MAX_DAILY_LOSS_USD` и в consecutive-счётчик kill switch. **Kill switch будет срабатывать от обычных проигранных гонок.** Должно классифицироваться как `not_liquidatable`/`competitor` — они исключены из daily loss (`core/kill_switch.py:98`).
- `"FLP: morpho: profit insufficient"` — проверка `if "FL:" in raw` **не матчит** `"FLP:"` (такой подстроки в строке нет) → generic.
- Over-repay underflow (Panic 0x11) попадает в ветку Aave IRS → `pool_no_liquidity` с ложной причиной и 1800s cooldown.
- `_detect_competitor` сканирует только `config.AAVE_POOL_ADDRESS` `LiquidationCall` — для Morpho конкурентная форензика слепая. Нужный topic `Liquidate(bytes32,...)` уже посчитан в `services/morpho_discovery.py:66`.

**✅ ЗАКРЫТО 2026-08-14.** `_classify_revert` / `_detect_competitor` / `_oog_threshold_for_batch` / `_reverify_onchain_hf` получили параметр `path` (берётся из `PendingTx.path`, у Morpho-файра там `protocol_morpho`). Aave-ветки не тронуты ни в одном месте — все Morpho-правила либо стоят под `is_morpho`, либо матчат строки, которых на Aave-пути не бывает.

| строка / условие | было | стало |
|---|---|---|
| `"position is healthy"` | generic `revert` → **kill switch + daily loss** | `not_liquidatable` (исключено из технического лосса, включает форензику конкурента) |
| `"FLP: morpho[-aero]: profit insufficient"` | generic `revert` (проверка `"FL:" in raw` НЕ матчит `"FLP:"`) | `swap_unprofitable` (терминально) |
| `"FLP: morpho[-aero]: no collateral received"` / `zero out from Aerodrome` | generic `revert` | `contract_revert` |
| `"FLP: EXPIRED"` | generic `revert` | `revert` — **осознанно retryable**: следующий тик соберёт calldata заново |
| Panic(0x11) на Morpho | `pool_no_liquidity` → **ложный 6h asset-блок коллатераля** | `contract_revert` «morpho over-repay» |
| газ ≥900k | `oog_pre_filter` (без реплея) | порог = 90% от `MORPHO_GAS_LIMIT` (1.26M): штатный UniV3-файр стоит 947k и больше не выглядит OOG |
| газ <100k | `not_liquidatable` вслепую | на Morpho идёт на реплей (там так ревертит только ПРЕ-флеш часть контракта) |
| конкурент | только Aave `LiquidationCall` | Morpho `Liquidate`, ликвидатор из **топика** `caller`, а не из data |

**Найдено попутно и починено там же (в самом пункте ревью этого не было).** `not_liquidatable` уходит в `_reverify_onchain_hf` (FIX-2.3) — а та спрашивает Aave `getUserAccountData`. У Morpho-заёмщика позиции в Aave нет → HF=max(uint) → **re-arm не срабатывал бы никогда**, и каждая проигранная гонка копилась в `NOT_LIQ_BLOCK` (до 6h бана заёмщика). То есть на единственном живом здесь протоколе вся защита FIX-2.3 была мертва — ровно тот класс, что стоил $10.4k на Ohio (0xD9CA02f2). Теперь Morpho-ветка делает один Multicall3 через `confirm_liquidatable` (HF отдаётся его же `state`, вторым RPC не ходим), а re-arm взводит **свои** каналы: `morpho_watchlist` + `morpho_scan_worker.enqueue_priority_admit` (общие `positions_queue`/`sniper_targets` читает только Aave-путь, для Morpho они были бы no-op).

Тесты: `tests/test_receipt_classifier_morpho.py` (23) — каждая строка выше, симметричные проверки «Aave-поведение не изменилось», сверка топика с `morpho_discovery`, fail-closed re-verify без записи в кэше.

## D2. Докстринги и доки врут по числам бонуса

`services/morpho_positions_fetcher._bonus_from_lltv` докстринг: «lltv=0.86 → LIF≈1.131 → bonus≈0.131», «0.945 → 1.058». **Формула в коде верна, примеры — нет:** реально 1.0438 (4.38%) и 1.0168 (1.68%). `docs/2026-08-14_PIPELINE_ACTUAL.md` §2.1 повторяет «при lltv=0.86 → бонус ≈13.1%».

Это не косметика: реальный бюджет на слиппадж/газ втрое меньше, чем описано в доке — на этих числах принимались решения о порогах.

## D3. `_estimate_profit_usd` — не про прибыль

**Где:** `workers/morpho_gate.py:80-89`. Формула `debt_usd × bonus − flash_fee − $0.20`. Не учтены: swap fee (0.05–1%), слиппадж, газ, и обязательный запас из B2. При `MORPHO_MIN_PROFIT_USD = 3.0` пропускает заведомо убыточные файры.

## D4. Мелочи

- `workers/sniper_loop.py`: `_exhaust_until` (Aave `pool_exhausted_reactive`) делает `continue` по активу **до** Morpho-блока — состояние Aave-пула глушит Morpho.
- Стейл-комментарии «🔴 real fire also needs the C1 contract redeploy (OP=8 dead core)» остались в `workers/sniper_loop.py:598` и `main.py:867` — те же, что чистили в §10.3 базового документа; эти два места пропущены.
- `cache/price_cache.get_price("USDC")` → `None` (`_STATIC_PRICE_FALLBACK` = только LUSD/FRAX). `morpho_hf_worker` честно шлёт `notify_update("USDC")`, а `sniper_loop` делает `continue` на `price <= 0` — тик уходит в никуда. Сейчас безвредно (крупных стейбл-коллатеральных рынков на Base нет), но это тихая дыра на будущее.
- `MORPHO_GAS_LIMIT = 800_000` против OOG-эвристики `gas_used >= 900_000` в `_classify_revert` — порог недостижим, реальный OOG всегда пойдёт в дорогой `eth_call` replay.

**✅ ЗАКРЫТО 2026-08-14** — все четыре.

1. **`pool_exhausted` больше не глушит Morpho.** Morpho-блок перенесён **выше** проверки `_exhaust_until` (а не проверка обёрнута в условие — так диff в 30 строк вместо переотступа всего тела цикла). Флаг ставится по Panic(0x11) из Aave IRS и означает «резерв Aave по этому коллатералю пуст»; к ликвидности Morpho-рынка он отношения не имеет. Побочный эффект переноса: Morpho теперь тратит бюджет `effective_max_tx` по активу **первым**, до Aave. На Base это без последствий (Aave выключен), а по сути приоритет верный — Morpho здесь единственный живой протокол. Тест `tests/test_morpho_not_gagged_by_aave_pool.py` гоняет настоящий `_scan_loop` один тик с включённым блоком и требует, чтобы адаптер позвали, а Aave-часть — пропустили.
2. **Стейл-комментарии убраны** (`workers/sniper_loop.py`, `main.py`): вместо «нужен редеплой C1, OP=8 dead core» — факт на сегодня (OP=10 UniV3 / OP=11 Aerodrome в контракте v4 `0x204Ff7DB…`).
3. **Стейблы получили цену.** `_STATIC_PRICE_FALLBACK` расширен `config.STABLECOINS` (LUSD/FRAX сохранены), а `get_price` теперь считает нулевой плейсхолдер отсутствием цены. Инварианты закреплены тестами: живой фид **перебивает** фолбэк (депег обязан быть видим), неизвестный тикер по-прежнему `None`, фидовые символы не подменяются выдуманной ценой.
4. **OOG-порог следует за `MORPHO_GAS_LIMIT`** (см. таблицу D1). Пункт ревью описывал старую ситуацию (лимит 800k < порога 900k → порог недостижим); после подъёма лимита до 1.4M проблема перевернулась — штатный 947k-файр через UniV3 попадал бы под 900k-эвристику и получал 24h блок заёмщика. Теперь порог = 90% лимита пути.

---

# ✅ Проверено, проблем не найдено

- Cold-start scoping map после рестарта закрыт `services/morpho_census_api.seed_scoping_map_once()` — корректно.
- `confirm_liquidatable` честно fail-CLOSED на всех ветках; передача `decimals=1` корректна (на HF не влияют).
- Изоляция Morpho от Aave выдержана: отдельные `morpho_watchlist` / `morpho_record_cache` / `morpho_asset_index` / `morpho_oracle_cache`, отдельные операторские кошельки (`MORPHO_OPERATOR_KEY_1..4`), отдельный контракт через `PROTOCOL_CONTRACTS["morpho"]`.
- `market_for_pair` матчит и collateral, и loan (для Morpho обязательно).
- Eviction по `borrowShares == 0` авторитетна (перечитывается on-chain, не доверяет событию).
- Zombie prune защищён guard'ом «>100 адресов в ответе».
- Обход лимита blue-api `skip ≤ 10000` бисекцией на месте и работает.

---

# Порядок работ

> **Состояние на 2026-08-14:** этапы 1, 2, 3 и 5 пройдены целиком; из этапа 4 закрыт D4, C4 сделан косвенно (телеметрия в коде, прямой замер ждёт деплоя), C3 отложен решением. Единственное, что осталось, — **выкатить код на сервер** (см. C3: там до сих пор 11–12 августа с багом B1 при `SNIPER_DRY_RUN=false`).

## Этап 1 — блокеры файра (только Python, без редеплоя)
1. **B1** — формула `repaid` + обратная формула в клампе + переписать `tests/test_morpho_calldata.py`
2. **B4** — развести `TX_DEADLINE_SEC` и `MORPHO_PRECALLDATA_MAX_AGE_SEC`
3. **B2** — буфер 0.2–0.3% + пересборка calldata по свежему `oracle_price` из `confirm_liquidatable`

> B1+B2+B4 логично делать одним связным патчем в `build_liquidation` + `morpho_gate`.

## Этап 2 — не терять деньги и не ловить ложный kill switch
4. **D1** — Morpho-ветки в `_classify_revert` + Morpho `Liquidate` в `_detect_competitor`
5. **D3** — честный `_estimate_profit_usd` (swap fee + слиппадж + газ)
6. **D2** — поправить докстринги и §2.1 базового документа

## Этап 3 — стать конкурентом
7. **C1** — type-2 tx + profit-пропорциональный tip
8. **C2** — confirm на платном RPC + снять блокировку event loop
9. **B3 (а,б)** — кап `seized` по глубине пула

## Этап 4 — инфраструктура (параллельно, не блокирует код)
10. **C3** — non-burstable инстанс
11. **C4** — замер реального времени цикла `[MORPHO_REFRESH]`, потом решение по RPS/бюджетам
12. **D4** — мелочи

## Этап 5 — требует редеплоя контракта
13. **B3 (в)** — Aerodrome для Morpho-пути

---

# Чек-лист

| # | ID | Пункт | Статус |
|---|---|---|---|
| 1 | B1 | Формула `repaid` через `inv_lif` + кламп + тесты | ✅ 2026-08-14 |
| 2 | B4 | `TX_DEADLINE_SEC` vs TTL precalldata | ✅ 2026-08-14 (`MORPHO_TX_DEADLINE_SEC=120`) |
| 3 | B2 | Буфер flash 0.2–0.3% + calldata по свежему oracle из confirm | ✅ 2026-08-14 (30 bps + rebuild на confirm) |
| 4 | D1 | Morpho-ветки в `_classify_revert` + `_detect_competitor` | ✅ 2026-08-14 (+ Morpho re-verify FIX-2.3) |
| 5 | D3 | `_estimate_profit_usd`: swap fee + слиппадж + газ | ✅ 2026-08-14 (сделан вместе с B3б) |
| 6 | D2 | Докстринги `_bonus_from_lltv` + §2.1 PIPELINE_ACTUAL | ✅ 2026-08-14 |
| 7 | C1 | type-2 tx + profit-пропорциональный priority fee | ✅ 2026-08-14 (tip = 15% est_profit, кап 50 gwei) |
| 8 | C2 | confirm на платном RPC + не блокировать event loop | ✅ 2026-08-14 (Alchemy→base.org цепочка, `to_thread`) |
| 9 | B3а | Кап `seized` по глубине пула (частичная ликвидация) | ✅ 2026-08-14 (`route_liquidity_usd`, 0.5% TVL) |
| 10 | C3 | Инстанс c6i/c7i.large вместо t3.micro | ⬜ отложено решением 2026-08-14 |
| 11 | C4 | Замер цикла `[MORPHO_REFRESH]` → решение по RPC-бюджету | 🟠 телеметрия готова; косвенный замер: цикл ≈16–20s вместо 5s. Прямой — после деплоя |
| 12 | D4 | `_exhaust_until`, стейл-комментарии, стейбл-цены, OOG-порог | ✅ 2026-08-14 (все четыре) |
| 13 | B3в | Aerodrome для Morpho-пути (редеплой контракта) | ✅ 2026-08-14 (контракт v4, OP=11; потолки ×8…×112, LBTC разблокирован) |

---

## Операционные заметки

- **`SNIPER_DRY_RUN` держим `true` до закрытия B1.** Локальный `.env:112` = `true`. Серверный не проверен — SG пускает только `188.125.171.42/32`.
- Проверка серверного флага: `ssh ... "grep SNIPER_DRY_RUN /opt/le-base/.env"` (сначала добавить текущий IP в `sg-0188d12698d074b0b`).
- Операторские кошельки: ~0.0004 ETH каждый (VIRGINIA.md) — пополнить перед первым боевым файром.

---
---

# 🎯 ГОТОВНОСТЬ К БОЮ — повторный проход по коду, 2026-08-14 (вечер)

**Метод:** второй сквозной проход по фактическому коду после всех фиксов (коммит `81532ed3`): `sniper_loop._scan_loop` → `morpho_gate.try_execute_morpho` → `morpho_adapter.plan_liquidation/build_liquidation` → `calldata_encoder` → `FlashLiquidatorProtocol.sol` v4 → `sniper_broadcast` → `receipt_collector` → `kill_switch`; плюс фидер (`morpho_scan_worker`, `morpho_hf_worker`, `morpho_attack_refresh`), оркестрация `main.py`, газ-кэш, RPC-пулы. Не только чтение: **проверено вживую** — контракт и операторы через `eth_call` на Base, состав рынков через blue-api, поведение реплея ревертов на настоящей type-2 транзакции Base.

**Тесты:** `463 passed, 4 failed` — те же четыре доналоговых падения (`test_morpho_discovery` ×2, `test_sniper_gates::TestHappyPath` ×2), к Morpho-пути отношения не имеющие.

---

## ✅ Статус 2026-08-14 (сессия фиксов готовности: №1, №3, №4, №6–№10)

**Закрыто кодом: №1 ✅, №3 ✅, №4 ✅, №6 ✅, №7 ✅, №8 ✅, №9 ✅, №10 ✅ (реализован, по умолчанию выключен).**
**Не трогали по решению пользователя: №2** (пополнение кошельков — делает сам, вернёмся отдельно) **и №5** (сервер/деплой; C3 туда же).
**Тесты: `527 passed, 4 failed`** (было 463) — те же четыре доналоговых падения, к Morpho-пути отношения не имеющие.

| # | Что сделано | Где |
|---|---|---|
| №1 | `gasPrice`/`yParity`/`blockTimestamp`/`accessList` сняты с реплея → type-2 файр снова доезжает до revert-строки, и все ветки D1 (в т.ч. `position is healthy` → `not_liquidatable`) снова живы | `services/receipt_collector.py` (`_REPLAY_DROP_KEYS`), `tests/test_receipt_classifier_morpho.py` (+3 теста, нода эмулируется с её реальной валидацией полей) |
| №3 | Реестр воркеров стал МОДУЛЬНЫМ (`start_worker`/`_supervise_once`), шесть перманентных Morpho-тредов под супервизором; `morpho_backfill` намеренно нет (самозавершается), `morpho_ws` — только когда реально включён | `main.py`, `tests/test_morpho_worker_supervision.py` |
| №4 | Отдельный `MAX_DAILY_RACE_LOSS_USD` + soft-pause (смысл FIX-2.5 сохранён: гонки не глушат бот на обычных потерях). Плюс телеметрия `[RACE_LOSS]` с фактической ценой реверта и **`l1Fee` добавлен в `gas_cost_usd`** — оба потолка стоят на этом поле, а оно занижало расход | `config.py`, `core/kill_switch.py`, `services/receipt_collector.py`, `tests/test_kill_switch_race_loss.py` |
| №6 | Мёртвый предрасчёт `pre_calldata` выключен ФЛАГОМ, симметричным confirm'у (`MORPHO_PRECALLDATA_ENABLED`), а не удалением: выключат confirm — предрасчёт вернётся сам | `config.py`, `workers/morpho_scan_worker.py`, `tests/test_morpho_precalldata_flag.py` |
| №7 | Размер файра = **аналитический оптимум прибыли** `x* = D·(√((1−fee)·LIF) − 1)` (доля 0.75 — максимум плоский, 75% размера дают ≈93% прибыли), `MORPHO_MAX_POOL_IMPACT_PCT` 0.5%→1% и стал потолком на ошибку модели, а не регулятором размера | `analysis/dex_liquidity_model.optimal_trade_size_usd`, `core/adapters/morpho_adapter.plan_liquidation`, `tests/test_morpho_size_optimum.py` |
| №8 | Гейт флеш-займа: loan-токен обязан быть **резервом Aave v3 Base** (снято on-chain: 15 резервов, у всех FLASHLOAN_ENABLED), а не «известен движку»; проверка и по символу (гейт), и по адресу (сборка, fail-CLOSED) | `config.AAVE_BASE_FLASH_RESERVES`/`is_flash_loanable`, `core/adapters/morpho_adapter.py`, `tests/test_morpho_flash_reserve_gate.py` |
| №9 | Проценты начисляются перед вердиктом: `IRM.borrowRateView` + `getCurrentBlockTimestamp` уехали в ТОТ ЖЕ Multicall3 confirm'а (лишнего round-trip нет), `wTaylorCompounded` — целочисленная копия Morpho. Best-effort: не ответил IRM — считаем как раньше | `services/morpho_positions_fetcher.py` (`accrue_borrow_assets`), `tests/test_morpho_interest_accrual.py` |
| №10 | RBF: одна фоновая попытка — поднять ставку (бамп ≥12.5%, тот же nonce ⇒ двойное исполнение невозможно), а на проигранной гонке **вытеснить обречённый файр отменой на 21k газа** вместо реверта на 200–600k | `workers/morpho_rbf.py`, `workers/morpho_gate.py`, `tests/test_morpho_rbf.py` |

**Проверено вживую (Base mainnet, read-only):** список резервов Aave и биты их конфигурации; `IRM.borrowRateView` на настоящем рынке cbBTC/USDC (4.66% APR, начисление применилось корректно).

**Что изменилось в размерах файра** (0.75·оптимум против прежних 0.5% TVL): cbBTC/USDC $44.9k → **$72.8k**, WETH/USDC $56.9k → **$91.8k**, cbETH/USDC $19.6k → **$31.4k**, LBTC/USDC $17.0k → **$27.2k** — и в другую сторону там, где бонус тонкий: wstETH/WETH $13.3k → **$8.3k**, weETH/WETH $2.9k → **$1.8k**, USDe/USDC $5.0k → **$4.8k**. Одна константа не могла быть верной на обоих концах — в этом и был пункт.

**№10 выключен по умолчанию сознательно** (`MORPHO_RBF_ENABLED=false`): поднятую ставку не на что подписывать, пока не закрыт №2 (нода резервирует `gasLimit × maxFeePerGas`, а на операторах 0.0004 ETH). Порядок включения — пополнить кошельки → первые боевые файры → посмотреть телеметрию проигранных гонок → `MORPHO_RBF_ENABLED=1`.

**`SNIPER_DRY_RUN` локально остаётся `true`.** Открытыми остаются №2 (деньги) и №5/C3 (сервер) — оба вне кода.

---

## Вердикт

🟠 **Логика ликвидации — готова. Боевой контур — нет.**

Всё, что относится к «правильно посчитать и правильно собрать транзакцию», перепроверено и держит воду: `inv_lif_wad` — честная копия Morpho's LIF; сайзинг един для калькуляции и калldata; confirm идёт ДО сборки и она пересобирается на подтверждённом состоянии; venue выбирается по деньгам; контракт v4 на месте, иммутабли и операторы верны on-chain. Если такую транзакцию отправить — она исполнится.

Проблема в том, что **отправить её сейчас нельзя, а если бы отправилась — мы бы не поняли результата**:

- операторские кошельки физически не могут подписать конкурентную ставку (блокер №2 — не «мало газа», а отказ ноды по балансу);
- любой реверт классифицируется как generic → кормит kill switch и `MAX_DAILY_LOSS_USD` — то, что чинил D1, снова сломано, но уже из-за C1 (блокер №1);
- единственный живой протокол работает без супервизии (блокер №3);
- ставка выросла в тысячи раз, а тормоз на проигранные гонки остался арбитрумовским (блокер №4).

Первые три — не стратегия, а гигиена: суммарно это ~10 строк кода и одна транзакция пополнения. **`SNIPER_DRY_RUN` держим `true`.**

> **Обновление после сессии фиксов (см. блок выше).** Из четырёх перечисленных блокеров кодом закрыты три: №1 (реплей type-2 → D1 снова жив), №3 (супервизия), №4 (потолок race-loss + честный `gas_cost_usd` с `l1Fee`). Остались **№2** (деньги на операторах — за пользователем) и **№5/C3** (сервер). То есть вердикт сузился: «логика готова, контур упирается в две вещи вне кода».

---

## 🔴 Блокеры

### №1. `_classify_revert` не умеет реплеить type-2 tx → D1 отменён фиксом C1

**Где:** `services/receipt_collector.py:574-576`.

```python
call_tx = {k: v for k, v in dict(tx).items()
           if k not in ("nonce","chainId","hash","blockHash","blockNumber",
                        "transactionIndex","r","s","v","type")}
w3.eth.call(call_tx, block_identifier=receipt.get("blockNumber"))
```

Фильтр писался под legacy type-0, где в транзакции есть только `gasPrice`. Начиная с C1 Morpho-файр — type-2, и `eth_getTransactionByHash` отдаёт **и** `gasPrice` (эффективную), **и** `maxFeePerGas`/`maxPriorityFeePerGas`. geth такое сочетание отвергает.

**Проверено вживую** (реальная type-2 tx из блока Base, тот же самый фильтр):

```
call_tx keys: ['accessList','blockTimestamp','from','gas','gasPrice','input',
               'maxFeePerGas','maxPriorityFeePerGas','to','value','yParity']
REPLAY RAISED: {'code': -32602,
                'message': 'both gasPrice and (maxFeePerGas or maxPriorityFeePerGas) specified'}
```

**Последствие.** Реплей всегда бросает исключение, и `raw` — это текст ошибки RPC, а не revert-строка контракта. Ни одна из веток D1 не матчится → возврат `("revert", reason)`. То есть:

- `"position is healthy"` (обычная проигранная гонка) снова идёт в generic `revert` → **снова кормит consecutive-счётчик kill switch и `MAX_DAILY_LOSS_USD`**;
- `swap_unprofitable`, `EXPIRED`-retry, Panic(0x11) over-repay, `not_liquidatable` → `_reverify_morpho_hf` → re-arm — всё мёртво;
- вся форензика конкурента на Morpho слепа (её вызывает только ветка `not_liquidatable`/`competitor`).

Ирония в том, что D1 закрывался ради ровно этого сценария, а C1 его вернул — просто с другой стороны.

**Фикс:** добавить `"gasPrice"` в исключаемые ключи (заодно `"yParity"`, `"blockTimestamp"`, `"accessList"` — первые два для `eth_call` мусор, третий безвреден, но и не нужен). Одна строка. Aave-путь не задет: там `gasPrice` в вызове тоже не нужен, `eth_call` подставит свой.

**Критерий приёмки:** тест, который скармливает `_classify_revert` мок-`get_transaction` с обоими наборами полей (type-0 и type-2) и требует, чтобы в обоих случаях реплей дошёл до revert-строки; плюс регресс-тест на `"position is healthy"` → `not_liquidatable` именно через type-2 tx.

**✅ ЗАКРЫТО 2026-08-14.** Список исключаемых ключей вынесен в `_REPLAY_DROP_KEYS` и дополнен `gasPrice`, `yParity`, `blockTimestamp`, `accessList`. Aave-путь не задет: `gasPrice` в `eth_call` не нужен и там — нода подставляет свой. Тесты (`tests/test_receipt_classifier_morpho.py`): фейковая нода повторяет РЕАЛЬНУЮ валидацию полей (одновременные `gasPrice` и `max*FeePerGas` → -32602 ДО исполнения), поэтому регресс поймается, а не пройдёт мимо; свип type-0/type-2 требует, чтобы реплей дошёл до строки контракта, отдельный тест — `"position is healthy"` → `not_liquidatable` именно на type-2, ещё один пиннит состав полей, доезжающих до `eth_call`.

---

### №2. Операторские кошельки не могут подписать конкурентную ставку — измерено on-chain

**Данные, снятые с Base 2026-08-14** (read-only, контракт v4 `0x204Ff7DB…`):

```
OP1 0x1C1370931B3e893e13e03f3A50907db7c5024a64  operator=True  bal=0.000400 ETH
OP2 0x3F41272bB1776dc9dCD10B097321eEea8366Cc0B  operator=True  bal=0.000400 ETH
OP3 0xEdbd00e52545161E682F92Bf1D0C81355F533C19  operator=(429) bal=0.000400 ETH
OP4 0x1cD78507094eD8F16221d82F3C039641f3BB9E9E  operator=True  bal=0.000400 ETH
primary/owner 0x567E0065…                        operator=True  bal=0.001153 ETH
```

Права розданы верно — проблема не в них. Проблема в том, что **под EIP-1559 нода резервирует `gasLimit × maxFeePerGas`, а не фактическую стоимость**. При `MORPHO_GAS_LIMIT = 1 400 000`:

| баланс | максимально возможный `maxFeePerGas` | что это значит |
|---|---|---|
| 0.0004 ETH | **0.286 gwei** | потолок ставки |
| 0.0040 ETH | 2.86 gwei | хватит на файр с призом ≈$110 |
| 0.0700 ETH | 50 gwei | полный диапазон до `GAS_TIP_MAX_WEI` |

При `GAS_TIP_PROFIT_PCT = 0.15` tip достигает 0.286 gwei уже на призе **≈$11**. Всё, что дороже, нода отвергнет с `insufficient funds for gas * price + value` — до того, как транзакция попадёт в мемпул. То есть текущее состояние: чем крупнее ликвидация, тем гарантированнее мы её НЕ отправим. Реальный потолок одного файра на главном рынке (cbBTC/USDC, кап 0.5% глубины Aerodrome-пула) — около **$1 400 чистыми**, и на нём нужен tip ≈37 gwei, то есть резерв ≈0.052 ETH.

**Фикс:**
1. Пополнить каждый операторский кошелёк до **≥0.08 ETH** (резерв под tip-кэп + запас на спайк baseFee). Итого ~0.32 ETH на четыре лейна.
2. Поднять `OPERATOR_LOW_ETH` (сейчас 0.0005 — калибровка Arbitrum, где ставка была фиксированно копеечной) до величины того же порядка: разумно `MORPHO_GAS_LIMIT × GAS_TIP_MAX_WEI` с запасом, т.е. ~0.08. Иначе почасовой алерт `[OPERATORS] ETH LOW` продолжит молчать ровно в той ситуации, ради которой он написан (FIX-1.7 — оператор простоял пустым 10 часов, потеряно до $2 770).
3. Опционально — предполётная проверка в гейте: `balance ≥ gas × maxFeePerGas` перед подписью, чтобы отказ был видимой строкой скипа, а не молчаливым провалом broadcast'а на всех 20 провайдерах.

**Критерий приёмки:** на бумаге — таблица выше сходится с фактическим балансом; в коде — тест, что гейт логирует внятную причину, а не уходит в `sign/fire error`.

---

### №3. Ни один Morpho-воркер не под супервизией

**Где:** `main.py:869-905` (запуск) против `main.py:601-656` (`_specs` / `_SUPERVISED`).

Семь Morpho-тредов (`morpho_discovery`, `morpho_census`, `morpho_backfill`, `morpho_ws`, `morpho_refresh`, `morpho_attack`, `morpho_hf`) стартуют отдельным блоком голым `threading.Thread(...)` и **в `_specs` не попадают** — а супервизор перебирает только `_SUPERVISED ∩ _specs`. Имена `"refresh"` и `"attack_refresh"` в whitelist'е — это Aave/Compound-воркеры, не Morpho. `worker_health_monitor` их тоже не видит: ни один Morpho-воркер не зовёт `heartbeat()`.

**Последствие.** Смерть `morpho_refresh` = watchlist замерзает на последнем снимке, `liquidatable` навсегда `0`, ни алерта, ни респавна. Смерть `morpho_discovery` = новые заёмщики не появляются и закрытые не выселяются. Это буквально сценарий FIX-SUPERVISE-ALL (2026-07-04): четыре `breakdown`-воркера умерли и 15 часов никто не заметил, конкурент забрал позицию. Разница в том, что тогда упало 4 воркера из 24, а здесь под риском **все воркеры единственного живого протокола**.

**Фикс:** зарегистрировать Morpho-треды через ту же функцию, что и остальные (`_specs[name] = (target, args)`), и добавить их имена в `_SUPERVISED`. Для `morpho_backfill` — исключение: он самозавершается после полного скана, как `hf_batch`, и в whitelist его класть нельзя.

**Критерий приёмки:** тест, который убивает поток `morpho_refresh` и проверяет, что супервизор его поднял; и что `morpho_backfill` после нормального завершения не респавнится в бесконечном цикле.

**✅ ЗАКРЫТО 2026-08-14.** Корень был не в whitelist'е, а в области видимости: `_threads`/`_specs` жили ЛОКАЛЬНО внутри `start_workers`, а Morpho стартует позже, из `__main__` — попасть туда было физически невозможно. Реестр стал модульным (`_WORKER_THREADS`/`_WORKER_SPECS`/`_SUPERVISED`), появился общий вход `start_worker(name, target, args, supervise=)`, а проход супервизора вынесен из замыкания в `_supervise_once()` (иначе его нельзя выполнить в тесте). Под супервизором шесть Morpho-тредов: `discovery`, `census`, `refresh`, `attack`, `hf` и — условно — `ws` (только когда есть WSS-эндпоинт и включён флаг: иначе воркер печатает причину и выходит, то есть повёл бы себя как backfill). `morpho_backfill` не супервизируется намеренно. Тесты (`tests/test_morpho_worker_supervision.py`): реальный убитый поток поднимается, самозавершившийся — нет, плюс статическая проверка блока запуска (все семь идут через `start_worker`, ни одного голого `threading.Thread`).

---

### №4. Тормоз на проигранные гонки остался арбитрумовским, а цена гонки выросла на три порядка

**Где:** `core/kill_switch.py:98-117`, `db.get_daily_loss_usd(exclude_categories=("not_liquidatable","competitor"))`.

FIX-2.5 исключил race-loss из daily-loss триггера сознательно и правильно — **для Arbitrum**, где реверт проигранной гонки стоил ≈$0.05 и был «ценой участия». Под C1 ставка привязана к призу: на ликвидации за $1 400 tip ≈37 gwei, и реверт, дошедший до `MORPHO.liquidate` (флеш уже взят), сжигает свои 200–400k газа по той же ставке — **$30–60 за проигранную гонку**. Кап отсутствует полностью: race-loss только логируется раз в 30 минут строкой `[KILL SWITCH] daily race loss …`.

Сценарий, который это делает опасным: волатильный час, десятки кандидатов у линии, мы стабильно вторые. Двадцать проигранных гонок = $600–1 200 списаны, `MAX_DAILY_LOSS_USD` не сработал ни разу (все двадцать — `not_liquidatable`), consecutive-счётчик тоже (после фикса №1 они не generic). Формально всё работает как задумано.

**Варианты (решать в следующей сессии):**
- отдельный порог `MAX_DAILY_RACE_LOSS_USD` с тем же soft-pause — сохраняет смысл FIX-2.5 (гонки не глушат бот при разумных потерях), но ставит потолок;
- либо адаптивный: если доля выигранных гонок за окно < X%, снижать `GAS_TIP_PROFIT_PCT` — мы не столько теряем деньги, сколько платим за информацию, что кто-то быстрее.

Отдельно стоит померить, а не угадывать: сколько на самом деле стоит наш реверт. `_classify_revert` уже получает `gasUsed`; после фикса №1 это одна строка телеметрии.

**✅ ЗАКРЫТО 2026-08-14 — выбран первый вариант (отдельный порог).** `MAX_DAILY_RACE_LOSS_USD` + soft-pause на те же `KILL_SWITCH_SOFT_PAUSE_MIN`; `race_loss = total − technical`, так что один и тот же газ не штрафуется дважды, а `0` в переменной возвращает прежнее поведение (только лог раз в 30 мин). Смысл FIX-2.5 сохранён дословно: гонки не глушат бот при разумных потерях — у них просто появился потолок. Заодно закрыт вопрос «померить»: строка `[RACE_LOSS]` печатает фактическую стоимость каждой проигранной гонки (`gasUsed`, effective price, `l1Fee`, путь, категория), а сам `gas_cost_usd` теперь включает **`receipt.l1Fee`** — на этом поле стоят ОБА потолка, и без L1-компоненты они занижали реальный расход кошелька. Тесты: `tests/test_kill_switch_race_loss.py`.

Второй вариант (адаптивно снижать `GAS_TIP_PROFIT_PCT` при низкой доле выигранных гонок) сознательно НЕ делался: его нельзя откалибровать без живой статистики включений, которой у нас пока ноль.

---

### №5. Сервер (перенос C3, состояние не изменилось)

Всё, что записано в C3 выше, в силе дословно:

- `i-0ca894046af1a6774` — t3.micro, `CPUCreditBalance = 0`, **throttled**. Латентные бюджеты (confirm 250ms, near-tier 5s, attack sweep 8s) физически не выполняются;
- в `/opt/le-base/` код от **11–12 августа**: без `inv_lif_wad` (живой B1), с `MORPHO_CONTRACT_ADDRESS=0x36650e1e…` (не v4), при **`SNIPER_DRY_RUN=false`** — заряжен и вооружён неверной формулой;
- нет Elastic IP → любой ресайз меняет публичный адрес;
- юнит запускает `python3 main.py` без `-u`/`PYTHONUNBUFFERED` → journald получает логи пачками раз в ~60s с одинаковыми таймстампами. **Любой вывод о каденции по логам этого сервера недействителен**, и `PYTHONUNBUFFERED=1` надо поставить ДО прямого замера C4.

Порядок при возврате: сначала выкатить текущий код (он снимает B1 с боевого сервера), потом `PYTHONUNBUFFERED=1`, потом замер C4, и только потом решение по инстансу — иначе непонятно, во что упирается цикл, в CPU или в `PROTOCOL_POOL_RPS`.

---

## 🟠 Не блокеры, но мешают побеждать

### №6. Цикл рефреша 16–20s вместо 5s, и часть его тратится впустую

Замер C4 подтверждён: `refreshed` упирается в кап 400 почти каждый цикл, установившийся спрос ≈24.5 позиций/с → `T ≈ 16s`. Тир near-liq (5s) не работает вообще.

Новое, найденное в этом проходе: **`_publish` считает `pre_calldata` для каждой из ≤400 позиций каждого цикла, и этот результат не используется никогда.** При `MORPHO_ONCHAIN_CONFIRM=True` гейт всегда пересобирает calldata на состоянии из confirm'а (B2), а ветка-фолбэк недостижима: `confirm_liquidatable` отдаёт `state` во всех случаях, когда вердикт `True`. При этом с B3в предрасчёт подорожал — теперь это скоринг всех venue-кандидатов + `select_best_route` + ABI-энкод на позицию. На CPU-throttled инстансе это прямой вклад в длину цикла.

Осторожно: выключать надо флагом, симметричным `MORPHO_ONCHAIN_CONFIRM` (при выключенном confirm'е `pre_calldata` — единственный путь), а не удалением.

**✅ Предрасчёт ЗАКРЫТ 2026-08-14** — ровно так, флагом: `MORPHO_PRECALLDATA_ENABLED`, дефолт = `not MORPHO_ONCHAIN_CONFIRM` (то есть выключат confirm — предрасчёт вернётся сам, без правки кода), env-override оставлен для отладки фолбэка. Тесты `tests/test_morpho_precalldata_flag.py` проверяют обе стороны симметрии и то, что гейт по-прежнему умеет собрать calldata сам, если её нет.

Остальные рычаги — те же, что записаны в C4, и они ОСТАЮТСЯ ОТКРЫТЫМИ: поднять `PROTOCOL_POOL_RPS` (быстро, риск 429) либо шардить слоты по провайдерам (правильно: троттл глобальный, а `get_protocol_w3()` всегда отдаёт первого доступного, поэтому весь бюджет упирается в один эндпоинт из ~20). Решать по прямому замеру после деплоя — то есть после №5.

### №7. Кап 0.5% глубины — это стратегическое решение, принятое как техническое

`MORPHO_MAX_POOL_IMPACT_PCT = 0.005` даёт потолок одного файра на cbBTC/USDC ≈$45k нотионала → ≈$1.4k чистыми. На рынке с $1.28B долга это очень скромная доля. Число выбрано как безопасное, не как оптимальное: при 0.5% слиппадж ≈1%, при 1% — ≈2%, а бонус на lltv=0.86 составляет 4.38%, то есть запас ещё есть. Стоит посчитать оптимум явно (максимум `notional × [(1−fee)(1−slip(notional)) − 1/LIF]`), а не оставлять консервативную константу по умолчанию.

**✅ ЗАКРЫТО 2026-08-14 — оптимум посчитан аналитически, а не подобран.** При `impact(x) = x/(D+x)`, `D = TVL/2`:

```
P(x) = (1−fee)·x·D/(D+x) − x/LIF      →      x* = D · (√((1−fee)·LIF) − 1)
```

`analysis.dex_liquidity_model.optimal_trade_size_usd()` считает ровно это; `plan_liquidation` берёт `min(0.75·x*, MORPHO_MAX_POOL_IMPACT_PCT·TVL)`. Три следствия:

- **константа сменила роль**: она больше не регулятор размера, а потолок на ошибку САМОЙ модели (constant-product занижает impact на concentrated-liquidity пуле). Поэтому её подняли 0.5% → 1.0%: ограничивает теперь оптимум, и раньше;
- **0.75 — не «на глаз»**: максимум квадратичный, то есть плоский; 0.75·x* отдаёт ≈93% модельной прибыли при на четверть меньшей экспозиции. Тест это и пиннит;
- **одна константа не могла быть верной**: на lltv=0.86 оптимум ≈1.07% TVL (недобирали), на lltv=0.945 ≈0.41% (перебирали). Итог по маршрутам — cbBTC/USDC $44.9k→**$72.8k**, WETH/USDC $56.9k→**$91.8k**, cbETH $19.6k→**$31.4k**, LBTC $17.0k→**$27.2k**; и вниз: wstETH/WETH $13.3k→**$8.3k**, weETH/WETH $2.9k→**$1.8k**.

Маршрут, у которого `fee ≥ бонуса`, теперь отсеивается на месте (оптимум = 0), а не сайзится до потолка в расчёте на профит-гейт. Тесты: `tests/test_morpho_size_optimum.py` (численная проверка, что аналитический x* действительно максимум).

### №8. Флеш-заём не проверяется на принадлежность резервам Aave

`has_swap_route` пускает loan-токен, если он в `COLLATERAL_WHITELIST ∪ DEBT_TOKENS ∪ STABLECOINS`, а флеш берётся `POOL.flashLoanSimple(this, loanToken, …)`. `STABLECOINS` шире резервов Aave Base намеренно (там USDT и DAI, которых Aave на Base не листит).

Сейчас безопасно — проверено через blue-api 2026-08-14: весь объём Base Morpho в USDC, дальше WETH/EURC/jEUR/msETH/MXNB/eUSD/VCHF/XSGD/FXUSD, и все не-Aave токены и так отсекаются, потому что не входят ни в одно из трёх множеств. Но Morpho пермиссионлесс: рынок с loan=USDT может появиться в любой день, и это будет реверт на `flashLoanSimple` со сожжённым газом. Гейт должен звучать как «loan-токен — резерв Aave Base», а не «известен движку».

**✅ ЗАКРЫТО 2026-08-14.** Список резервов снят **on-chain**, а не составлен по памяти: `Pool.getReservesList()` = 15 адресов, у каждого проверены биты конфигурации (`active`, `paused`, `FLASHLOAN_ENABLED` — бит 63) → `config.AAVE_BASE_FLASH_RESERVES` + `config.is_flash_loanable()`, принимающий и символ, и адрес. Гейт `has_swap_route` теперь начинается с этой проверки, а `plan_liquidation` дополнительно проверяет **адрес** `marketParams.loanToken` и падает fail-CLOSED — символ приходит из нашей же карты адресов, но собирать calldata на токене вне резервов нельзя в принципе. Прежняя проверка «loan известен движку» удалена как поглощённая (каждый резерв Base есть в `COLLATERAL_WHITELIST`), а не оставлена мёртвой. Тесты `tests/test_morpho_flash_reserve_gate.py` в том числе пиннят сам разрыв: `STABLECOINS − резервы = {USDT, DAI}` — если он исчезнет, пункт потеряет смысл, и тест об этом скажет.

### №9. HF считается на неначисленных процентах

`confirm_liquidatable` читает `market(id)` (сохранённые `totalBorrowAssets`), а `Morpho.liquidate` первым делом делает `_accrueInterest`. Наш долг занижен → наш HF завышен → на границе мы скорее не выстрелим. Направление безопасное и кламп §3.7 остаётся консервативным, масштаб на минутах — сотые доли б.п. Но конкурент, начисляющий проценты сам, увидит пограничную позицию ликвидируемой раньше нас. Дешёвый апгрейд точности, когда дойдут руки.

**✅ ЗАКРЫТО 2026-08-14 — и остался дешёвым.** `IRM.borrowRateView(marketParams, market)` и `Multicall3.getCurrentBlockTimestamp()` уехали ДОБАВОЧНЫМИ саб-вызовами в ТОТ ЖЕ `eth_call` confirm'а: лишнего round-trip'а на hot-path нет, только пара sub-call'ов внутри существующего батча. `accrue_borrow_assets()` — целочисленная копия `Morpho._accrueInterest` + `MathLib.wTaylorCompounded` (три члена ряда, а не `exp()`); начисляются только borrow-assets (shares не меняются, комиссия трогает supply-сторону). Начисленный `borrow_raw` уходит в `state`, то есть им же клампится §3.7 — ровно то, что увидит Morpho на исполнении.

Аргумент `market` для `borrowRateView` берётся из снимка записи (`market_struct`, новый ключ), а начисление применяется к СВЕЖИМ `totalBorrowAssets` из того же confirm'а: ставка — функция утилизации и меняется на порядки медленнее долга. Всё best-effort: не ответил IRM или таймстамп — считаем как раньше, вердикт всё равно выносим (fail-CLOSED поведение не тронуто). Скан-путь намеренно оставлен без начисления: там HF — мониторинговое число, а +1 вызов на рынок ударил бы ровно по тому бюджету, который и так узкое место (C4).

**Проверено вживую** на cbBTC/USDC Base 2026-08-14: `borrowRateView` = 1 478 436 502 wad/s (APR 4.66%), начисление применилось на настоящих `market()`. Тесты: `tests/test_morpho_interest_accrual.py`.

### №10. Замена транзакции (RBF) отсутствует

Ставка считается один раз при подписи. Если между подписью и включением кто-то перебил tip, у нас нет ни повторной отправки с большей ставкой, ни отмены. На Base с 2-секундными блоками и 200ms-флешблоками окно короткое, так что это не первоочередное — но это следующий по значимости рычаг после того, как кошельки смогут ставить полноценно.

**✅ РЕАЛИЗОВАНО 2026-08-14, ВЫКЛЮЧЕНО ПО УМОЛЧАНИЮ.** `workers/morpho_rbf.py` — одна фоновая попытка через `MORPHO_RBF_DELAY_SEC` (≈блок Base):

| состояние | действие |
|---|---|
| nonce оператора съеден | мы включились — ничего не делаем |
| nonce жив, позиция ещё ликвидируема | переподписать ТУ ЖЕ calldata тем же nonce со ставкой ×1.25 (бамп ≥12.5% и по tip, и по maxFee — правило замены geth), переслать |
| nonce жив, позиция уже здорова (гонку проиграли) | **отмена**: пустой self-transfer тем же nonce на 21k газа. Наш файр в этом случае гарантированно ревертнёт — разница в цене это 21k против 200–600k по одной ставке |
| не смогли спросить ноду про nonce | ничего: отмена вслепую могла бы вытеснить собственную успешную ликвидацию |
| tip уже упёрся в `GAS_TIP_MAX_WEI` | ничего: бампить нечем, замену нода отвергнет |

Двойное исполнение невозможно конструктивно — nonce у обеих транзакций один, в цепочку попадёт ровно одна; nonce у операторского пула уже выделен и не трогается. Любая ошибка = исходная транзакция живёт своей жизнью, как до фикса.

**Почему `MORPHO_RBF_ENABLED=false` по умолчанию:** поднятую ставку не на что подписывать, пока не закрыт **№2** — нода резервирует `gasLimit × maxFeePerGas`, а на операторах 0.0004 ETH, чего не хватает даже на ПЕРВУЮ конкурентную ставку. Порядок включения: пополнить кошельки → первые боевые файры → посмотреть, сколько гонок реально проигрывается на включении (строка `[RACE_LOSS]`, №4) → `MORPHO_RBF_ENABLED=1`. Тесты: `tests/test_morpho_rbf.py`.

---

## Что делать в следующих сессиях (порядок)

| # | Пункт | Тип | Оценка | Статус |
|---|---|---|---|---|
| 1 | №1 — `gasPrice` из `call_tx` в `_classify_revert` | код, 1 строка + тест | минуты | ✅ 2026-08-14 |
| 2 | №3 — Morpho-воркеры в `_specs` + `_SUPERVISED` | код, ~10 строк + тест | минуты | ✅ 2026-08-14 |
| 3 | №2 — пополнить операторов ≥0.08 ETH, поднять `OPERATOR_LOW_ETH` | деньги + конфиг | одна транзакция | ⬜ пользователь делает сам |
| 4 | №5 — выкатить код на сервер, `PYTHONUNBUFFERED=1` | деплой | — | ⬜ отдельной сессией |
| 5 | C4 — прямой замер цикла по heartbeat; №6 — отключить мёртвый `pre_calldata` | замер → решение | — | 🟠 №6 ✅; замер ждёт деплоя |
| 6 | C3 — инстанс c6i.large + Elastic IP | инфраструктура | ~$62/мес | ⬜ отложено решением |
| 7 | №4 — потолок на race-loss; №7 — оптимум капа глубины | стратегия | обсуждать | ✅ 2026-08-14 (оба) |
| 8 | №8, №9, №10 — гейт резервов Aave, начисление процентов, RBF | точность/скорость | по мере надобности | ✅ 2026-08-14 (№10 выключен до №2) |

**Осталось только то, что вне кода:** №2 (деньги на операторах) и №5/C3 (сервер: деплой, `PYTHONUNBUFFERED=1`, инстанс). Плюс один пункт, который без них не сделать по определению — прямой замер цикла C4 и решение по `PROTOCOL_POOL_RPS` / шардингу слотов.

Порядок при возврате прежний: **выкатить код** (он снимает с боевого сервера баг B1 и ставит туда всё перечисленное выше) → `PYTHONUNBUFFERED=1` → пополнить операторов → первые файры под наблюдением → замер C4 → решение по инстансу → и только потом `MORPHO_RBF_ENABLED=1`.
