# MISS — Самохедж same-asset WETH/WETH: sweeper не успел засеять onchain_hf

**Дата:** 2026-06-15
**Триггер:** дашборд-карточка «Ликвидация `0xef99…4342`», заёмщик `0xd4b0…53bf`,
статус `WATCHED_NO_ATTEMPT`, `engine_miss_reason = watchlist_missed`.
Конкурент `0x4e95…07b3` взял позицию в блоке **473733176, tx_index=1**, gas 0.02 gwei,
debt/seized = $0.98 / $0.99.

Связь с `2026-06-15_DEBT_SIDE_SELF_HEDGE_FALSE_FIRE.md`: **тот же структурный класс**
(самохедж — один актив и в залоге, и в долге → HF price-инвариантен, ликвидируется
начислением процентов), но **противоположная сторона**: тот док лечил *ложный выстрел*,
этот — *пропуск*. FIX-A/FIX-C из того дока здесь **не помогают** (они гасят over-fire,
а не ускоряют sweeper-seed).

---

## 1. Факты (сервер + БД + код)

### Состав позиции (`positions`, два залоговых плеча против одного долга WETH)

| Плечо | coll_tokens | coll_usd | debt | HF в строке | updated_at |
|------|------------|---------|------|-------------|-----------|
| **WETH** (id 6459976) | 0.000563 | $0.99 | WETH | **0.99911** | **11:27:56** (блок ликвидации) |
| weETH (id 8073166)    | 0.000245 | $0.48 | WETH | 1.0054      | 12:59:28 (после) |

Долг = WETH, в залоге **тоже** WETH (+weETH) → HF **price-инвариантен** (самохедж).
Под воду ушёл **начислением процентов**, не движением цены.

### Таймлайн (journalctl)

```
11:26:04  HF_BATCH HF=1.002 debt=$4 → watchlist (MAINTAIN)          ← ещё над 1.0
11:26:31  [ATTACK_REFRESH] sweep exceeded 10s — provider slow, resetting   ← сидер сломан
11:27:56  КОНКУРЕНТ ликвидировал, block 473733176, tx_index=1, gas 0.02 gwei
11:28:12  hot-path: GATE0_same_asset skip, hf=0.997 (oracle 1759/liq 1764)  ← на 16с ПОЗЖЕ
11:28:23  POSITIONS weETH/WETH HF=1.011 + [LIQ_MONITOR] MISSED reason=watchlist_missed
11:28:47  [BURN_SCAN] WETH burn → 0xd4b0 → PRIORITY_HOT
```

`liq_gate_skips` для борровера: GATE0_same_asset (`same_asset_needs_onchain`) в 11:28:12
и 12:52:14. `execution_attempts` — **пусто**: мы не стреляли ни разу.

---

## 2. Корень

WETH/WETH (`coll==debt`) по **FIX-5.1** стреляет **только sweeper-путём**
(`workers/sniper_gates.py:749`):

```python
if coll_symbol == debt_symbol and not _sweep_ok:
    _skip("same_asset_needs_onchain")
    _add_sniper_target(borrower, ttl=30)
    return False
```

`_sweep_ok` (`_sweeper_confirmed`, sniper_gates.py:455-472) требует свежий `onchain_hf<1`
(≤15с) **И** держится ≥0.5с (≥2 блока). Единственный сидер `onchain_hf` для такой
позиции — `attack_window_refresh_worker._run_sweep` (`_rec_hf`, строка 425).

**Цепочка отказа:**
1. HF пересёк 1.0 начислением между 11:26:04 (1.002) и 11:27:56.
2. `attack_refresh` сеет `onchain_hf` **только** на PRICE-событие по залоговому активу,
   да ещё через 10с asset-cooldown. Для accrual-перехода **price-события по WETH могло
   не быть вовсе** → seed не пришёл. Вдобавок `attack_refresh` в этот момент стоял
   (`sweep exceeded 10s — provider slow`).
3. Конкурент-свипер взял позицию в том же блоке на `tx_index=1`. Наш первый sub-1 замер —
   только 11:28:12, через 16с.

То есть **не «слепой пропуск окна»**: гейт (GATE0_same_asset) сработал — но seed для
sweeper структурно не успел.

### Вторично — мисатрибуция плеча в трассировке миссов

`liquidation_call_monitor._record_missed` (строки 122-128 до фикса) брал **первый**
watchlist-бакет, где встретил борровера, а `_check_missed_liquidation` —
`get_recent_position` (последняя строка). К моменту записи (11:28:23) breakdown уже
переключил best-collateral на **weETH** (WETH-залог съеден) → миссу присвоено плечо
weETH/WETH (HF 1.011, корреляционное, **никогда** не выглядело ликвидируемым) вместо
реального WETH/WETH. Дашборд искал гейт-скип по weETH/WETH, не нашёл → «гейт-скип не
зафиксирован = слепой пропуск». Ложная картина.

---

## 3. Применённые фиксы

### FIX-SAME-ASSET-SWEEP-SEED — выделенный seed-loop (`attack_window_refresh_worker.py`)
Новый daemon `same_asset_seed_loop` (зарегистрирован в `main.py`, supervised):
каждые `_SAME_ASSET_SEED_SEC=1.5s` сканирует **только** бакеты `SAME_ASSET_SYMBOLS`,
берёт near-boundary позиции `coll==debt` (`oracle/liq < 1.02` ИЛИ уже sniper-target) с
устаревшим `onchain_hf` (>2с), и одним `aggregate3(≤15)` getUserAccountData сеет
`onchain_hf` (+ `add_target(ttl=15)` + `notify_update` при HF<1). Свой RPC-сокет
(`_w3_seed`) — без контеншна с основным sweep-сокетом. RPC бьёт **только** когда есть
near-boundary same-asset позиция; иначе — пустой in-memory скан.
Развязывает same-asset seed от price-событий, от 10с asset-cooldown и от здоровья
общего sweep — ровно дыра кейса 0xd4b0.

### FIX-MISS-LEG — атрибуция миссу реального плеча (`liquidation_call_monitor.py`)
При `in_watchlist` сначала ищем watchlist-бакет, совпадающий с on-chain
`collateralAsset` события (ground truth), и берём именно его (`coll==debt` плечо для
самохеджа). Fallback — старый first-match скан. Больше нет подмены на постликвидационное
healthy-плечо.

### FIX-MISS-GATE-STITCH — сшивка миссов с `liq_gate_skips` (`liquidation_call_monitor.py`
+ `db.get_recent_gate_skip`)
Новый `db.get_recent_gate_skip(borrower, within_sec=180)` возвращает последний гейт-скип
борровера. При `watchlist_missed` без dust-вердикта пишем в `filter_reason`
`gated:<GATE>(<skip_reason>)@<coll>/<debt>` → дашборд показывает реальную причину
(`GATE0_same_asset(same_asset_needs_onchain)@WETH/WETH`) вместо «гейт-скип не зафиксирован».

---

## 4. Phase 2 — ускорение реакции (FIX-MONOTONIC-SWEEP, 2026-06-15)

Seed-loop устранил **слепоту**, но оставалось 2 источника опоздания: 2-блочный анти-
фликер sweeper'а и грубый 1.5с каданс seed-loop (≈6 блоков). Оба сняты для same-asset:

**Рычаг 1 — монотонный sub1-guard (`config.py` + `sniper_gates.py`).**
Same-asset HF price-инвариантен → падает строго монотонно (только начисление), отскока
нет → 2-блочный guard `SWEEPER_MIN_SUB1_AGE_SEC=0.5` избыточен. Новый
`SWEEPER_MONOTONIC_SUB1_AGE_SEC=0.0`: `_sweeper_confirmed` для пар `coll==debt` стреляет
на **первом** подтверждённом sub-1 (getUserAccountData = ground truth), минус ~2 блока
опоздания. Прочие пары — прежний guard.

**Рычаг 2 — адаптивный sub-second каданс (`attack_window_refresh_worker.py`).**
У самой границы (ratio ≥ 0.997 или onchain_hf < 1.004) seed-loop роняет каданс
1.5с → `_SAME_ASSET_SEED_FAST_SEC=0.3` (≈1 блок) и stale-порог 2.0с → 0.25с, т.е.
re-seed каждый ~блок. Самоподдерживается: `0.3 > 0.25` гарантирует, что hot-позиция
переквалифицируется каждый цикл. RPC бьёт только по горстке boundary-позиций.

Итог: seed (≤0.3с) + fire на первом sub-1 = попадание в **блок пересечения**, а не +16с.

## 5. Остаточный экономический предел (НЕ чинится — сознательно)

«Быть **tx_index=1**» = либо чистая латентность (Gattaca 2.3мс + та же AZ — мы быстрейшие
против обычного TX; конкурент 0x4e95 стрелял gas 0.02 gwei = обычный TX, без Express
Lane), либо Timeboost EL (~$2.30/успех). Для дуста <$3 `GATTACA_MIN_PROFIT_USD` уводит
fire на HTTP-only → дуст не берём сознательно (EL дороже профита). Рычаги 1+2 окупаются
для самохедж-позиций **покрупнее**, ликвидируемых начислением. Предиктивный arming по
ставкам — **фаза 3**, спроектирована ниже (НЕ реализована).

---

## 6. Phase 3 — предиктивный arming по ставкам (РЕАЛИЗОВАНО 2026-06-15)

> **Реализация (FIX-PREDICTIVE-ARM):** `config.py` (`PREDICTIVE_ARM_*`) +
> `workers/attack_window_refresh_worker.py` (`predictive_arm_loop`, `_arm_candidates`,
> `_fetch_reserve_rates`, projection `t_cross`) + seed-loop hot-флаг
> (`_is_predictive_imminent` в `_same_asset_seed_candidates`) + регистрация в `main.py`.
> **Директива:** профит-гейт `PREDICTIVE_ARM_MIN_PROFIT_USD = 3.0` (== `GATTACA_MIN_PROFIT_USD`):
> **всё, что ≥$3, армится и уходит на Kairos EL** (`include_gattaca = GATTACA_ENABLED && profit ≥ 3`,
> `sniper_broadcast.py` — уже живой). Дуст <$3 не армим (EL дороже профита, §5).
> Отличие от первоначального проекта ниже: `PREDICTIVE_ARM_ENABLED=true`, порог $3 вместо $25,
> и крос-блок ловится через ускорение seed-loop (рычаг 2 на fast-кадансе) + monotonic sweeper
> (рычаг 1), а не отдельным block-scheduler'ом с собственным broadcast — переиспользуем
> фактический fire-путь, который уже маршрутизирует ≥$3 на EL.

### 6.1 Идея
Рычаги 1+2 **реактивны**: ждём пока seed-loop увидит `onchain_hf<1`, потом стреляем.
Минимум опоздания = время реакции (≤0.3с seed + латентность fire). Но accrual-переход
**детерминирован**: HF самохедж-позиции падает гладко и считаемо во времени, без
непредсказуемого Chainlink-раунда. Значит для **крупных** таких позиций можно перейти от
«реагировать» к «знать блок пересечения B заранее, пресайнить и встать в очередь под B».

### 6.2 Математика кросса
Aave v3 индексы (из `getReserveData(asset)`):
- залог (aToken): `liquidityIndex` растёт **линейно** по `currentLiquidityRate` (supply APR);
- variable-долг: `variableBorrowIndex` растёт **компаундом** по `currentVariableBorrowRate`
  (borrow APR), на горизонте минут ≈ линейно.

Ставки в ray (1e27, годовые), меняются только при изменении utilization (т.е. при
взаимодействии с пулом) → стабильны на коротком окне, периодически пере-поллим.

Из `getUserReserveData` берём scaled-балансы (aToken `scaledBalance`, `scaledVariableDebt`)
по каждой ноге. Тогда фактический баланс в момент `t`:
```
coll_c(t) = scaledColl_c × liquidityIndex_c(t)
debt_d(t) = scaledDebt_d × variableBorrowIndex_d(t)
HF(t) = Σ_c coll_c(t)·price_c·LT_c / Σ_d debt_d(t)·price_d
```
Для same-asset / co-moving цены сокращаются (ratio стабилен) → `HF(t)` — гладкая функция
только от `dt`. Решаем `HF(t)=1` относительно `dt` → `t_cross` → блок
`B = block_now + round(t_cross / 0.25)` (Arbitrum ~0.25с/блок).

Грубая верхняя оценка (если лень тащить scaled-балансы): чистая скорость распада
`r_net ≈ (Σ borrowRate·debt_share) − (Σ supplyRate·LT·coll_share)`, тогда
`t_cross ≈ (HF_now − 1) / (HF_now · r_net)`.

### 6.3 Поток исполнения
1. **Отбор:** watchlist same-asset (или net-hedged) с `HF ∈ [1.0, ~1.03]` **И**
   `est_profit_at_cross ≥ PREDICTIVE_ARM_MIN_PROFIT_USD` (порог окупаемости усилий/EL).
2. **Один `getReserveData`×N ног + `getUserReserveData`** (cold/seed pool) → проекция
   `HF(t)` → `t_cross`, блок `B`. Пере-считываем ставки раз в ~30–60с (utilization дрейф).
3. **Pre-sign заранее** (calldata уже есть из breakdown) → ставим в `liquidation_index`/
   таймер, ключ = блок `B`.
4. **На границе `B-1 → B`** — финальный одиночный `getUserAccountData` (самый быстрый RPC,
   <50мс): подтверждаем что HF реально входит в <1 в `B`. Подтвердилось → broadcast
   пресайненного TX, **синхронизированный к открытию блока B**, по самому быстрому пути,
   который оправдан профитом (Gattaca/EL при `profit ≥ GATTACA_MIN_PROFIT_USD`).
5. **Промах на блок** (предсказали B, а пересёк B+1) → revert `not_liquidatable` ловит
   `REVERT_STILL_LIQ` (FIX-2.3) → re-arm на следующий блок. Цена промаха ~$0.02 газа.

### 6.4 Что это даёт сверх рычагов 1+2
- Убирает зависимость от того, успел ли seed-loop: мы **уже стоим в очереди под блок B**.
- Реакция «увидел sub-1 → стреляю» (≥1 блок) → «жду блок B, в котором заведомо стрельну».
  На сильно-латентном конкуренте (обычный TX) наша Gattaca/AZ-латентность тогда выигрывает
  tx_index без EL; на EL-конкуренте — поднимаем EL-бид (оправдано только крупным профитом).

### 6.5 Ограничения / почему отдельной фазой
- **Слабая price-чувствительность смешанных самохеджей** (напр. WBTC/WETH): `t_cross`
  становится оценкой окна, а не точным блоком → arming ставим консервативно (ранний B,
  опираемся на финальный `B-1` re-check). Для **чистого** same-asset (`coll==debt`) крос
  строго детерминирован — там предиктив надёжен.
- **RPC-стоимость:** `getReserveData`+`getUserReserveData` per-позиция + пере-полл ставок.
  Окупается только для позиций выше `PREDICTIVE_ARM_MIN_PROFIT_USD` — отсюда профит-гейт.
- **Сложность:** новый компонент (accrual-проектор + block-scheduler + B-1 re-check).
  Не нужен для дуста; внедрять, только когда появятся крупные accrual-самохеджи в watchlist.

### 6.6 Параметры (предложение)
```
PREDICTIVE_ARM_ENABLED          = False   # включать вручную, когда есть крупные кандидаты
PREDICTIVE_ARM_MIN_PROFIT_USD   = 25.0    # порог окупаемости предиктива/EL
PREDICTIVE_ARM_HF_WINDOW        = 1.03    # отбираем только HF ≤ этого
PREDICTIVE_RATE_REPOLL_SEC      = 45.0    # пере-полл ставок (utilization дрейф)
PREDICTIVE_ARM_HORIZON_SEC      = 600.0   # не армим крос дальше 10 мин (ставки уплывут)
```
