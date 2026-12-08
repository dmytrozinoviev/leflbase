# Разбор: пропущенные ликвидации «стейбл-залог → волатильный долг»

> **Дата:** 2026-06-15
> **Источник:** дашборд (конкурентные ликвидации за сутки) + БД/логи сервера Ohio
> **Статус:** ДИАГНОСТИКА завершена, фикс не применён (решение за оператором)
> **Реальная причина в БД:** `reason_not_in_db = collateral_not_whitelisted` (НЕ `in_db_not_watchlisted`)

---

## 0. Триггер — что показал дашборд

За прошедшие сутки конкуренты взяли 5 ликвидаций, помеченных в отчёте как `IN_DB_NOT_WATCHLISTED`:

| Дата | Время | Блок·idx | Пара | Залог $ | Профит $ | Конкурент | Δ | gas |
|------|-------|----------|------|---------|----------|-----------|---|-----|
| 2026-06-15 | 00:15:13 | 473572978·1 | USDC→WBTC | 5.18 | 0.25 | 0x939d…fe99 | Δ85 | $0.05 |
| 2026-06-15 | 00:15:13 | 473572978·1 | USDT→WBTC | 5.57 | 0.27 | 0x939d…fe99 | Δ85 | $0.05 |
| 2026-06-14 | 23:13:40 | 473558209·3 | USDC→WBTC | 5.47 | 0.26 | 0x939d…fe99 | Δ132 | $0.03 |
| 2026-06-14 | 21:26:44 | 473532530·8 | USDC→WETH | 3.12 | 0.14 | 0x939d…fe99 | Δ64 | $0.03 |
| 2026-06-14 | 20:18:27 | 473516167·1 | USDC.e→USDC.e | 2.69 | 0.12 | 0xba76…9573 | — | $0.02 |

Гипотеза оператора: «заёмщик был в нашей базе, но не в активном watchlist; не держали свежий liq_price → не среагировали. Возможно дело в минимальной сумме — снять ограничение, чтобы брать всё».

**Вывод диагностики: гипотеза для этих 5 ликвидаций неверна.** Дело не в минимальной сумме и не в свежести liq_price. Причина — структурная.

---

## 1. Что показала БД сервера (`/opt/radar/db/liquidation_engine_v3.db`)

### 1.1. Реальная причина по каждой ликвидации

```sql
SELECT borrower, collateral_symbol, debt_symbol, debt_usd, liq_block,
       reason_not_in_db, estimated_profit_usd, would_be_filtered, filter_reason
FROM missed_liquidations WHERE liq_block IN (473572978,473558209,473532530,473516167);
```

| borrower | coll | debt | debt$ | reason_not_in_db | est_profit |
|----------|------|------|-------|------------------|------------|
| 0xBf57…Ec8e | USDT | WBTC | 5.58 | **collateral_not_whitelisted** | 0.226 |
| 0x4A46…3a47 | USDC | WBTC | 5.20 | **collateral_not_whitelisted** | 0.209 |
| 0x3B90…2AF1 | USDC | WBTC | 5.48 | **collateral_not_whitelisted** | 0.222 |
| 0x82A3…f6c8 | USDC | WETH | 3.12 | **collateral_not_whitelisted** | 0.127 |
| 0x5248…A635 | USDC.e| USDC.e| 2.69 | **collateral_not_whitelisted** | 0.100 |

Дашборд показывает `IN_DB_NOT_WATCHLISTED`, потому что заёмщик физически есть в таблице `borrowers` (`db.get_borrower` вернул строку). Но более глубокая причина в БД — `collateral_not_whitelisted`.

### 1.2. Состояние заёмщиков в таблице `borrowers`

```sql
SELECT address, last_hf, total_debt_usd, is_active, first_seen, last_seen
FROM borrowers WHERE address IN (...);
```

У всех пяти:
- `last_hf` = **NULL** (HF-базлайна нет)
- `total_debt_usd` = **0**
- `is_active` = **0** (у четырёх; у одного =1)
- позиций в таблице `positions` — **нет вообще**

То есть заёмщиков обнаружил `borrow_scanner` (first_seen 2026-06-03/06-10), занёс в `borrowers`, но **breakdown ни разу не построил позицию**.

### 1.3. Общий объём проблемы (за всё время)

```sql
SELECT reason_not_in_db, COUNT(*), AVG(debt_usd)
FROM missed_liquidations WHERE reason='not_discovered' GROUP BY reason_not_in_db;
```

| reason_not_in_db | кол-во | avg debt | примечание |
|------------------|--------|----------|------------|
| `in_db_not_watchlisted` | **502** | $2238 | **другой класс** — позиции, которые мы УМЕЕМ моделировать, но не было в активном watchlist (свежесть/crash-promotion) |
| `collateral_not_whitelisted` | **35** | $1137 | **этот разбор** — стейбл-залог, структурно невидимы |
| `debt_not_whitelisted` | 3 | — | |

Внутри `collateral_not_whitelisted` (35) — в основном пыль ($1–6), но есть значимые:

| coll | debt | cnt | sum_profit | max_debt |
|------|------|-----|------------|----------|
| USDT | USDT | 2 | $500.43 | $27 536 |
| USDC | USDC | 5 | $263.85 | $4 271 |
| USDT | WETH | 1 | $25.85 | $584 |
| USDC | USDT | 1 | $24.67 | $593 |
| USDC.e| USDC.e| 12 | $2.76 | $27 |
| прочая пыль | … | ~14 | <$2 | <$15 |

Реальный недобор (без пыли) ≈ **$840** за период.

---

## 2. Корневая причина (подтверждено по коду построчно)

### 2.1. Асимметрия whitelist'ов (`config.py`)

- **`COLLATERAL_WHITELIST`** (что умеем *забирать* как залог): WETH, WBTC, wstETH, LINK, ARB, rETH, weETH, tBTC, AAVE, rsETH, GMX, cbETH — **ни одного стейблкоина**.
- **`DEBT_TOKENS`** (что умеем *погашать*): USDC, USDC.e, USDT, DAI, WETH, WBTC, ARB, LINK, wstETH, GHO, FRAX, LUSD.

WBTC/WETH есть в обоих списках. USDC/USDT/USDC.e/DAI — только как долг, никогда как залог.

Все 5 пропущенных = «стейбл-залог → волатильный долг» (шорт-позиции: заняли BTC/ETH под стейбл; рост BTC/ETH → долг дорожает → HF<1).

### 2.2. Fetcher не может собрать позицию (`services/aave_positions_fetcher.py`)

```python
_COLLATERAL_LIST = list(COLLATERAL_WHITELIST.items())   # только волатильные
...
for i, (addr_str, info) in enumerate(_COLLATERAL_LIST):   # стр. 194
    ...
if not best_collateral:
    return []                                              # стр. 238–239
```

У заёмщика с залогом только в USDC ни одного whitelisted-залога с балансом нет → `best_collateral = None` → `return []`.

### 2.3. hf_batch их видит, но breakdown их выкидывает

`hf_batch` использует `getUserAccountData` → видит HF независимо от актива. В логах сервера прямо видно (заёмщик 0x4A46…3a47, 02–04 июня, десятки раз):

```
[HF_BATCH] 0x4A46...3a47 HF=1.061 debt=$4 → watchlist (OBSERVE-init)
```

Но `add_position` в `watchlist_cache` происходит только ПОСЛЕ успешного breakdown. Breakdown возвращает `[]` → позиция с `liq_price` никогда не оседает.

### 2.4. Пустой результат → eviction + mark_inactive (`workers/position_breakdown_worker.py:945`)

```python
if not positions:
    ...
    was_liquidated = _check_missed_liquidation(borrower)
    # снимаем с watchlist
    wl_remove(...); idx_remove(...); remove_borrower_from_all_debt_indices(...)
    _remove_from_health(borrower)
    ...
    _has_active_debt = total_debt_usd > 100
    if not _has_active_debt:          # а тут долг $4–5
        db.mark_borrower_inactive(borrower)   # стр. 980 → is_active=0
```

Поэтому в БД: `is_active=0`, `last_hf=NULL`, позиций нет.

### 2.5. Замкнутый круг недостижимости

Все admission-пути требуют `last_hf > 0`:
- `get_admission_candidates_by_collateral` / `_by_debt` (`db/database.py:863/906`)
- `crash_promotion_worker`
- near-scan в `hf_worker`

У этих заёмщиков `last_hf=NULL` → они **в принципе не могут быть подняты обратно**. На момент выстрела `in_watchlist=False`.

---

## 3. Почему «снять минимальную сумму» здесь не поможет

Никакой min-debt гейт эти позиции не режет:
- admission-запросы — без фильтра по сумме;
- `MIN_DEBT_USD = 0.1`, `MIN_PROFIT_USD = 0.0`, `MIN_PGR = 1.05`.

Блокер чисто структурный: движок умеет забирать только волатильный залог. Позиции «стейбл-залог → волатильный долг» он не моделирует на этапе fetcher → они выкидываются ещё до любых экономических гейтов.

---

## 4. Два РАЗНЫХ класса проблем (в гипотезе оператора они смешаны)

### Бакет A — `collateral_not_whitelisted` (35, включая твои 5)
Структурное расширение. Что нужно (не реализовано):
1. Добавить стейблы (USDC/USDC.e/USDT/DAI) в `COLLATERAL_WHITELIST` с реальными Aave LT/bonus.
2. Проверить swap-путь «забрать USDC → погасить WBTC/WETH».
3. Проверить поддержку контрактом seize стейбла как залога.
4. Учесть рост `_N_PER_BORROWER` в Multicall (25 → ~29 sub-calls/borrower).
Снятие минималки здесь не нужно.

### Бакет B — `in_db_not_watchlisted` (502, avg debt $2238)
Это про свежесть liq_price / промоушен (crash-promotion, near-scan, `HF_WATCHLIST_THRESHOLD`).
Здесь на порядок больше денег. Отдельный разбор.

---

## 5b. РЕАЛИЗАЦИЯ + ВАЛИДАЦИЯ (2026-06-15)

### Вопрос «нужно ли менять контракт» → НЕТ
`FlashLiquidator.sol:727-763` (`_executeLiquidation`) полностью generic:
`POOL.liquidationCall(collateral, asset, ...)` + `SWAP_ROUTER.exactInput({path: swapPath, ...})`.
Залог/долг — параметры, whitelist в контракте нет, swapPath строит движок off-chain.
`get_swap_path_info` (`config.py:1048`) уже делает reverse-lookup → `USDC→WBTC` резолвится
из `(WBTC,USDC)=3000` (тот же пул). **Контракт v19 и swap-роутинг не трогались.**

### Правки движка (config.py)
1. `COLLATERAL_WHITELIST` += USDC/USDC.e/USDT/DAI. LT/liq_bonus/decimals прочитаны с
   Aave DataProvider (getReserveConfigurationData) на чейне 2026-06-15:
   USDC/USDC.e/USDT LT=0.78 bonus=0.05; DAI LT=0.77 bonus=0.05; все active, не frozen,
   usageAsCollateral=True.
2. `SAME_ASSET_SYMBOLS` += USDC.e/DAI (USDC/USDT уже были) — same-asset стейбл фаерим
   только sweeper-путём, без битого X→X swap.
3. `MULTI_HOP_PATHS` += round-trip USDC.e/USDC.e и DAI/DAI через USDC.
4. `SAME_ASSET_INTERMEDIATE_SYMBOL` += USDC.e→USDC, DAI→USDC.

`_N_PER_BORROWER` fetcher: 25 → 29 (+4 collateral sub-call'а в Multicall, только в breakdown).

### Валидация (read-only, live on-chain — `scripts/validate_stable_collateral.py`)
Скрипт реплицирует логику fetcher'а (best_collateral/best_debt + debt-side liq_price)
напрямую через web3, импортируя только новый config. Прогон по живым заёмщикам
(найдены через Aave Borrow-события + субграф) 2026-06-15:

| Заёмщик | Залог / Долг | HF | пара | swap | debt_liq_price |
|---------|--------------|-----|------|------|----------------|
| 0x6049ad28 | USDC $370k / WBTC **$326k** | — | USDC→WBTC | 3000 | $84 547 (WBTC +28.6%) |
| 0x76aDa663 | USDT $12k / WBTC $6.5k | 1.44 | USDT→WBTC | 3000 | $94 413 (+43.7%) |
| 0xb2256071 | USDC $4.4k / WBTC $2k | 1.67 | USDC→WBTC | 3000 | $109 905 (+67.2%) |

**Раньше все давали `[]` (best_collateral=None → eviction).** Теперь: fetcher собирает
позицию, выбирает волатильную долговую ногу, считает debt-side liq_price (цена WBTC при
HF→1), резолвит swap-путь. Найден живой $326k WBTC-долг под USDC — открытый интерес там
не только пыль; при ралли WBTC такие позиции стали бы ликвидируемы, и теперь мы их видим.

### Тесты
`pytest -k "config/fetch/same_asset/swap/profit_sim/gate"`: **94 passed, 2 failed**.
Оба падения (`TestHappyPath::test_live_mode_*`) — ПРЕД-СУЩЕСТВУЮЩИЕ (падают на чистом
дереве без правки, DRY_RUN-артефакт). Моя правка даёт **0 новых падений**.

### Нагрузка (оценка)
hf_batch сканирует всех заёмщиков (getUserAccountData) как раньше — не меняется. Новая
стоимость: +4 sub-call/borrower в fetcher Multicall (только в breakdown, HF<1.40) +
стейбл-залог теперь даёт position-row вместо eviction. У живых сэмплов HF в основном
>1.40 (1.44/1.67/2.77/277 → OBSERVATION-tier, дёшево) — мало кто в активном HOT-watchlist.
Прирост ограничен числом near-liq стейбл-залог позиций (исторически ~3/день).

### Деплой
НЕ задеплоено. Только локально (`liquidation_engine_v3/config.py` + новый скрипт).
Деплой — отдельным шагом по подтверждению. Same-asset стейбл (USDC.e/USDC.e) фаерится
только sweeper-путём; cross-asset (USDC→WBTC/WETH) — основной рабочий путь.

---

## 5c. COVERAGE-режим: «берём всё, включая пыль» (2026-06-15)

> Задача оператора: убедиться, что пайплайн отрабатывает на ВСЕХ ликвидациях, включая
> пыль; заработок сейчас не цель. Движок править можно, контракт — нет.

### Что блокировало пыль (карта экономических гейтов на fire)

| Гейт | Где | Блокирует fire? | Действие |
|------|-----|-----------------|----------|
| **DUST_FILTER** (`profit < gas×3`) | `sniper_gates.py` Gate 5/6/7 (`:899/:939/:979`) | **ДА** — главный «не жечь газ» | `DUST_FILTER_ENABLED=False` |
| **mp_wei floor $0.5** | `position_breakdown_worker.py:445` | **ДА, скрыто** — calldata требует ≥$0.5 net → иначе on-chain `FL: profit insufficient` | non-gattaca floor `0.5→0.0` |
| `effective_min_profit` | `sniper_gates.py:935` | только `profit<0` (норма=0, каскад=0.5) | оставить — структурный |
| `MIN_PROFIT_USD=0` | `position_breakdown_worker.py:394` | только `profit<0` | оставить — структурный (FL нельзя погасить в минус) |
| `MIN_PGR` | `liquidation_call_monitor` (аналитика) + dormant `decision_worker` | **НЕТ** — fire не гейтит | не трогаем |

`effective_min_profit = aggr_profile.min_profit or MIN_PROFIT_USD` (`sniper_oracle.py:376`,
`sniper_loop.py:276`). Структурный пол `profit ≥ 0` сохранён: swap обязан покрыть возврат
flash loan + premium, иначе on-chain revert — математически невозможное взять нельзя.
«Минус по газу» (profit положительный, но < газа) — берём.

### Правки (2 файла)
1. `config.py`: `DUST_FILTER_ENABLED: True → False`.
2. `workers/position_breakdown_worker.py:445`: `_non_gattaca_floor = 0.0 if not DUST_FILTER_ENABLED else 0.5`
   — mp_floor привязан к тому же флагу, авто-возврат к $0.5 при включении DUST_FILTER.

### Kill-switch: подняты пороги, чтобы coverage не ставил движок на паузу

`core/kill_switch.py` имеет 3 soft-pause триггера. Анализ (по `execution_attempts`):

| # | Триггер | Порог было | Риск от пыли | Действие |
|---|---------|-----------|--------------|----------|
| 1 | consecutive reverts | 10 (×2 в каскад) | низкий — `not_liquidatable` **исключён** из счёта (kill_switch.py:64) | `MAX_CONSECUTIVE_REVERTS 10→50` (запас) |
| 2 | daily technical loss | $50 | низкий — `not_liquidatable`+`competitor` **исключены** (FIX-2.5, `:97-98`) | `MAX_DAILY_LOSS_USD 50→500` (запас) |
| 3 | avg PGR < порог (n≥10) | 3.0 | **ВЫСОКИЙ** — пыль с PGR~1 гарантированно роняет avg → пауза 45 мин | `MIN_AVG_PGR 3.0→0.0` (условие `0<avg<0` невозможно = триггер OFF) |

Главным риском был именно #3. Триггеры #1/#2 уже спроектированы (FIX-2.5) так, что
race-loss реверты движок НЕ глушат. Откатные значения (10/50/3.0) прописаны в комментарии config.

### Почему реверты — и что с ними (по фактическим данным prod)

`execution_attempts` (loss_reason):
- **276 из 304 revert'ов (90%) = `not_liquidatable` (`0x930bb771`)** — Aave-селектор «HF не ниже порога»: выстрелили, на блоке приземления Aave видел HF≥1 (oracle-лаг / позицию взял конкурент / HF отскочил).
- `FL: profit insufficient` (риск от пыли) — **0 случаев**; закрыт правкой mp_floor→0.
- Остальное — `broadcast_fail` (nonce/funds, инфраструктура), `timeout` (проигранная гонка).

Выводы:
1. **Реверты не от пыли/профита** — они врождённые для гонки ликвидаций. Любой бот, стреляющий по своему oracle-взгляду, иногда приземляется на блок с HF≥1.
2. **Точностные гейты НЕ трогали** (oracle-подтверждение Gate 12/12s, `HF_EXECUTION_THRESHOLD=0.9997`, sweeper) — точность выстрела не упала. Снят только ПРОФИТ-гейт.
3. Правка по пыли **не повышает revert-долю на выстрел** — добавляет больше мелких выстрелов через те же гейты; растёт абсолютное число дешёвых (~$0.02–0.05) revert'ов, которые kill-switch и так игнорирует.
4. **Рычаг «реверты ≈ 0»** (не применён): пускать пыль ТОЛЬКО sweeper-путём (fire лишь при on-chain-подтверждённом HF<1 ≥2 блока — ровно проверка Aave). Цена: добивание (Δ≥6 блоков), быстрые конкурентные не выигрываем. Для coverage-теста приемлемо; `SWEEPER_ENABLED=True` уже включён. Текущий выбор — предиктив + sweeper (покрывает быстрые и медленные, реверты безвредны).

### Полный список изменённых файлов (uncommitted, оба фикса)
| Файл | Что | Откат для profit-режима |
|------|-----|--------------------------|
| `config.py` | +4 стейбла в COLLATERAL_WHITELIST; SAME_ASSET +USDC.e/DAI; round-trip MULTI_HOP; intermediate | постоянное (coverage заодно) |
| `config.py` | `DUST_FILTER_ENABLED False` | → True |
| `config.py` | `MAX_CONSECUTIVE_REVERTS 50` / `MAX_DAILY_LOSS_USD 500` / `MIN_AVG_PGR 0.0` | → 10 / 50 / 3.0 |
| `workers/position_breakdown_worker.py` | mp_floor привязан к DUST_FILTER_ENABLED | авто (с флагом) |
| `scripts/validate_stable_collateral.py` | read-only валидация (в прод не идёт) | — |

Деплой обоих — отдельным шагом по подтверждению (`rsync config.py + position_breakdown_worker.py`, рестарт `radar`).

---

## 5. Ключевые ссылки на код

- `config.py` — `COLLATERAL_WHITELIST` (~618), `DEBT_TOKENS` (~696), `STABLECOINS` (728)
- `services/aave_positions_fetcher.py:194–239` — выбор best_collateral, `return []`
- `workers/position_breakdown_worker.py:945–984` — eviction + mark_inactive при пустом fetch
- `db/database.py:863–939` — `get_admission_candidates_by_collateral/_by_debt` (требуют `last_hf > 0`)
- `analysis/liquidation_call_monitor.py:186–196` — классификация `reason_not_in_db`
