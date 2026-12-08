# Compound — инцидент массовых ложных fire/revert (cold-start HF) + разбор паритета гейтов с Aave

> **Дата:** 2026-06-17 (сессия Phase B, после go-live)
> **Статус:** Compound **ОСТАНОВЛЕН** (`SUPPORTED_PROTOCOLS=["aave"]`, рестарт 15:34 UTC). Решение по фиксам — позже.
> **Связано:** [[2026-06-17_PHASE_B_COMPOUND_ADAPTER]], `AAVE_PIPELINE_FULL_SCHEMA.md` (gate chain), B9-FIX (порог/Comet-фид/on-chain confirm).
> **Главный вывод:** Aave решил этот класс проблем 16-звенной gate-цепочкой `_try_execute_aio`. **Compound через неё НЕ проходит** — у него свой тонкий `try_execute_compound` (~6 проверок). Защиты Aave НЕ унаследованы.

---

## 1. Что произошло

Два залпа сразу после рестартов движка (15:15 и особенно 15:29 UTC): ~49 compound-fire за 2ч, серия revert'ов, операторские кошельки подсажены по газу. В Telegram — «ужас сколько ревертов».

Пример залпа 15:30–15:32 (25 разных заёмщиков), HF разбросан **0.0006 → 0.99**:
```
FIRE 0x879B3270 HF=0.0006   FIRE 0x1aBE61D4 HF=0.0007   FIRE 0x52E19669 HF=0.0483
FIRE 0x891fCC7A HF=0.6801   FIRE 0xEC93a2b7 HF=0.8416   FIRE 0xbce2bd51 HF=0.9705 ...
revert data 0xddeb79ba = Comet.NotLiquidatable()
```

## 2. Корневая причина — НЕ зомби и НЕ устаревшая БД, а ошибка расчёта HF от холодных цен

Проверка 10 заёмщиков по on-chain состоянию: **все живые и здоровые** (`isLiquidatable=False`, реальный коллатерал + долг, HF_real ≈ 1.0–1.3). Census 3959 валиден.

| Заёмщик | On-chain (USDC-маркет) | HF_real | isLiquidatable | Мы стрельнули |
|---|---|---|---|---|
| 0x879B3270 | 5.47 WETH / $8 433 | 1.00 | False | 0.0006 |
| 0x1aBE61D4 | 91.0 WETH / $110 343 | 1.27 | False | 0.0007 |
| 0x844d39d9 | 40.4 WETH / $50 712 | 1.23 | False | 0.0007 |

**Доказательство (арифметика).** `HF = coll × price × LCF / debt`. Чтобы у 0x879B3270 вышло 0.0006, нужна цена WETH **≈ $1** вместо $1752:
- `HF@$1` → 0.0006 / 0.0007 / 0.0007 — **ровно** зафайренные значения.
- `HF@$1752` → 1.00 / 1.27 / 1.23 — здоровые, как `isLiquidatable=False`.

**Почему cold-start.** Залпы строго после рестартов. HF — это не равномерный ноль, а **спред 0.0006 → 0.99** = градиент прогрева кэша цен: кого сканировали первым (WETH «холодный» ~$1) → HF≈0.0006; позже → 0.5, 0.9; полностью прогрелось → ≥1.0 → перестали стрелять. В коде: `_batch_compute_hf` / `compute_live_hf` берут `coll_price = get_price(sym) or 0.0` и `comet_basis_price(sym, get_oracle_price(sym))` — **без санитизации/проверки свежести**: холодное/мусорное значение (~$1) проходит, коллатерал обесценивается в ~1750×, здоровая позиция выглядит на 1000× под водой.

> NB: на Aave-стороне `get_price(WETH)` был тёплый ($1763) уже через 3с после рестарта — значит холодным был именно тот источник, что использует compound-путь (oracle/ratio-кэш), и/или запись строилась во время прогрева. Точную строку-источник «$1» не до конца локализовали (отдельный процесс не видит in-memory кэш движка), но диагноз класса однозначен.

## 3. Усилители (почему рвануло именно сейчас)

1. **`_build_records` fail-OPEN на cold-start.** Верификация `isLiquidatable` для HF<1 кандидатов при упавшем RPC трактует ВСЕХ как ликвидируемых (`verified_liq = set(cand)`) → публикует ложные записи вместо пропуска.
2. **Borderline-floor из B9-FIX.** Оптимизация latency: on-chain confirm зовётся только при `trigger_hf > 0.995`. Позиции с ложным HF=0.0006 **ниже floor → confirm пропущен → стреляют вслепую**. На сборке 15:15 (confirm всегда) их ловило (`isLiquidatable=False → skip`); после floor-оптимизации 15:29 — прорвало.
3. **Нет глобального circuit-breaker'а** на серию not_liquidatable (см. §4, Gate 0②) — 25 разных заёмщиков выстрелили без общего тормоза.

## 4. ⭐ ПАРИТЕТ ГЕЙТОВ: Aave `_try_execute_aio` (16) vs Compound `try_execute_compound` (~6)

Aave-движок считает этот класс **решённым** — но решения живут в Aave-специфичном коде (`sniper_gates.py`, confirmation-машинерия `price_cache`, `attack_window_refresh_worker`). **Compound — параллельный изолированный пайплайн**, который переимплементировал лишь часть. Ниже — пономерное сопоставление (источник: `AAVE_PIPELINE_FULL_SCHEMA.md §5`).

| Aave gate | Что защищает | Есть в Compound? |
|---|---|---|
| **Gate 12b / FIX-2.2** «незасеянная цена (0.0) блокирует; confirmed-цена обязана быть ниже liq×thr» | **cold-start / unseeded price** — ровно наш баг | ❌ **НЕТ.** Главный пробел. Compound стреляет на холодной/мусорной цене |
| **Gate 9** STALE_BLOCK: `liq_price_age > 120s → SKIP` | устаревший liq_price | ❌ нет блока по возрасту liq_price |
| **Gate 10 / FIX-2.2 debt-side** позитивное подтверждение долговой ноги | unseeded debt price | ❌ нет |
| **Gate 8** DRIFT GUARD: `|Δdebt_price| > 2% → SKIP` | дрейф цены долга от precompute | ❌ нет |
| **Gate 0②** contract_revert_blocked: `4 not_liq/60s→5min`, `3 not_liq/24h→6h (zombie)`, `2 inclusion<0/90s→60s` | **серия ложных reverts / зомби / landing-too-early** | ⚠️ частично: только per-borrower cooldown 120s; нет global/zombie circuit-breaker → 25 заёмщиков прошли |
| **Gate 12** ORACLE USD: `oracle_p/liq ≥ 0.9997 → BLOCK` + ws_lead-bypass | borderline (Plan 14) | ⚠️ частично: B9-FIX даёт порог 0.9997, но без round_seen/ws_lead-bypass-механики |
| **Gate 12s** SVR applied-price (`AaveOracle.getAssetPrice`) | фид Aave ≠ прямое чтение агрегатора | ⚠️ частично: B9-FIX fix#2 даёт `Comet.getPrice` (применённая цена Comet), но сэмплится раз/цикл, не real-time |
| **Gate 0①b** SWEEPER: onchain_hf<1 ≥2 блока → bypass oracle-гейтов | добивание подтверждённых | ✅ есть (fire_sweeper по `onchain_hf`, age≤35s) |
| **Gate 0③** per-borrower cooldown после revert | повторный спам по одному | ✅ есть (cooldown 120s) |
| **Gate 0①c** SAME-ASSET gate (coll==debt) | price-инвариантный HF | ❌ нет (для USDC-маркета неактуально; для WETH-маркета wstETH/WETH — да) |
| Gate 1/2/4/6/7 (availability/pool-depth/size/precompute) | ликвидность/глубина/размер | частично иначе (calldata считает флеш сам) |
| **B9 on-chain isLiquidatable confirm** (Compound-only) | финальная страховка от NotLiquidatable | ✅ есть, НО `только при HF>0.995` → cold-start (HF≈0) проскочил |

**Вывод.** Допущение «проблемы решены в пайплайне» верно **только для Aave**. Compound не потребитель той же цепочки — это его собственный тонкий гейт, в котором отсутствуют именно те защиты (Gate 12b unseeded-price, Gate 9 stale, Gate 0② circuit-breaker), что предотвращают данный класс. Архитектурно нужно либо (а) вынести защитные гейты в **протокол-агностичный слой**, через который проходят ВСЕ адаптеры, либо (б) явно переимплементировать недостающие гейты в `compound_gate`.

## 5. План фиксов (выполнить ПЕРЕД повторным включением Compound)

Приоритет — порядок устранения:

1. **Price-freshness / sanity gate (≈ Gate 12b FIX-2.2).** Не считать HF и не стрелять, если цена коллатерала/долга: отсутствует, устарела (нет HTTP-подтверждения/round_seen), или неправдоподобна (санити-флор, напр. WETH < $100, стейбл вне [0.5;2]). Незасеянная/холодная цена → блок.
2. **Warmup-guard.** Compound-воркеры не строят записи и не будят снайпер первые N сек после старта, пока кэш цен не прогрет (флаг готовности price_worker/oracle).
3. **verify_liquidatable → fail-CLOSED** на cold-start (пропускать кандидата, а не публиковать, если RPC проверки упал).
4. **Circuit-breaker (≈ Gate 0②).** N not_liquidatable за окно → пауза заёмщика/маркета (+zombie-блок), а не только per-borrower cooldown.
5. **Stale liq_price block (≈ Gate 9)** по возрасту записи.
6. **Пересмотр borderline-floor:** либо confirm всегда (он дёшев ~34ms), либо floor только при доказанной свежести цены.
7. **Стратегически:** вынести §4-гейты в общий слой адаптеров (чтобы Morpho/Fluid не повторяли те же грабли).

## 6. Текущее состояние

- Compound **остановлен**, 0 fire после 15:34, движок aave-only здоров (NRestarts=0).
- Операторы compound: ~0.0005 ETH (~$0.88) каждый — реверты сожгли ~$0.12/кошелёк (нужен газ перед повторным go-live).
- Контракт FLP `0x605E4269`: **$10 цел** (реверты не дошли до `_payKairos`).
- B9-FIX (порог 0.9997 + Comet-фид + on-chain confirm) остаётся в коде — он корректно закрывает **borderline-класс** (первый revert 14:40 HF=0.9998), но НЕ cold-start-класс (этот документ).
