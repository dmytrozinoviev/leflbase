# Gate 12 / SVR Apply Scheduler — анализ 84 GATE_BLOCKED позиций

**Дата:** 2026-06-26  
**Источник:** liquidations_1782367396_1782453856.csv  
**Блоки:** 1782367396 – 1782453856 (~6 часов, первая волна после рестарта)  
**Статусы:** GATE_BLOCKED=84, IN_DB_NOT_WATCHLISTED=15, WATCHED_NO_ATTEMPT=12, WE_WON=8, NOT_IN_WATCHLIST=4, LOST_RACE=1

Заблокированный профит: WBTC/USDC $997 + $80 + $66 + $52 + $43 + ряд средних; ~70 микро WETH/USDC.e по $0.06.  
Конкуренты: `0xe76c95ba...` (WBTC), `0x763fc7439...` (WETH micro).

---

## Диагноз: 4 независимых бага в Gate 12s / svr_apply_scheduler

---

### Баг 1 — КРИТИЧЕСКИЙ: bootstrap-окно блокирует ВСЕ SVR-активы на 30–60s после рестарта

**Файл:** `workers/svr_apply_scheduler.py`, строки 274–294

`_bootstrap()` делает до 10 попыток × 3s sleep на резолвинг агрегаторов (aggregator(), typeAndVersion(), getBlock, getLogs). На плохом RPC — до 60 секунд. Всё это время `set_applied_scheduler_heartbeat()` не вызывался — первый вызов только на строке 377, в начале main loop.

Следствие: `applied_scheduler_alive()` = False → `_get_applied_price()` использует fallback TTL = 2s → пустой store → None → Gate 12s: `svr_applied_unknown` для WBTC, WETH, LINK, ARB, AAVE, weETH, wstETH, rETH.

Если каскад начался во время bootstrap (перезапуск был прямо перед движением) — 100% промах по всем SVR-позициям.

**Доказательство из CSV:** WE_WON = 8 микро-позиций — взяты только ПОСЛЕ завершения bootstrap, когда store уже тёплый. 84 GATE_BLOCKED — всё что было до / во время.

---

### Баг 2 — ВЫСОКИЙ: LST-токены не сидируются при старте

**Файл:** `workers/svr_apply_scheduler.py`, строки 291–310

Seed-цикл (строки 291–294) итерирует `asset_token` = только `DUAL_AGGREGATOR_ASSETS` (WBTC, WETH, LINK, ARB, AAVE). Но `_lst_tokens` (weETH, wstETH, rETH) определяется на строках 308–310 — **ПОСЛЕ** seed-цикла. Результат: weETH/wstETH/rETH не сидируются. После bootstrap они блокируют ещё ~5s (до первого `_WARM_REFRESH_SEC = 5.0s`).

```python
# строки 291–294: только asset_token, _lst_tokens ещё не существует
for _seed_a, _seed_tok in asset_token.items():
    _seed_p = _get_applied_price(w3, oracle_addr, _seed_tok)
    if _seed_p:
        set_applied_oracle_price(_seed_a, _seed_p)

# строки 308–310: _lst_tokens определяется ЗДЕСЬ — слишком поздно
_lst_tokens: dict[str, str] = {
    _s: _token_of[_s] for _s in ("weETH", "wstETH", "rETH") if _s in _token_of
}
```

---

### Баг 3 — ВЫСОКИЙ: SecondaryRoundIdUpdated детектируется через getLogs-поллинг (лаг 0–500ms)

**Файл:** `workers/svr_apply_scheduler.py`, строки 380–401

Конкурент `0xe76c95ba...` взял WBTC/USDC $997 при `delta_blocks=106` (26.5s после раунда N). Это означает досрочный unlock через `SecondaryRoundIdUpdated` — Atlas FastLane OEV выпустил `transmitSecondary`, приложив цену на 3.5s раньше 30s окна.

Конкурент: прямая WS-подписка на DualAggregator → событие за <10ms → TX отправляется немедленно.

Мы: getLogs-поллинг с интервалом `_POLL_LOGS_SEC = 0.5s` → лаг 0–500ms. Пока детектируем SecondaryRoundIdUpdated и вызываем `_fire_if_applied` → конкурент уже в блоке.

Это объясняет и `delta_blocks = 5–11` у малых WBTC-позиций: взяты в первые 1–3 блока после apply-события, пока наш getLogs не опросил.

---

### Баг 4 — СРЕДНИЙ: нормальное apply-окно (30s) — конкурент отправляет TX до apply, мы после

**Файл:** `workers/sniper_gates.py`, `workers/svr_apply_scheduler.py`

Для ~70 позиций WETH/USDC.e ($0.06 gross), заблокированных в apply-окне WETH:

Конкурент `0x763fc7439...` отправляет TX за 1–2s до `apply_ts` → TX ждёт в очереди секвенсора. Когда apply-блок приходит — их TX первый (FIFO Arbitrum).

Мы: newHeads thread (FIX-NEWHEADS 2026-06-25) детектирует apply-блок за ≤250ms, но к этому моменту очередь конкурента уже набита. Наш TX приходит вторым.

`_PREWARM_LEAD = 2.0s`: вызываем `notify_attack_refresh` (обновляем presign), но TX **не отправляем**. Конкурент отправляет. Это функциональный gap.

---

## Приоритизация по профиту

| Баг | Блокированный профит | Сложность фикса |
|-----|---------------------|-----------------|
| 1 (bootstrap window) | $997 + $80 + $66 + вся первая волна | Средняя |
| 3 (SecondaryRound WS) | $997 + несколько крупных | Средняя |
| 4 (apply-window pre-submit) | $43 + $11 + 70 микро-позиций | Сложная (strategy change) |
| 2 (LST seed) | Малый (weETH/wstETH позиций мало) | Лёгкая (3 строки) |

---

## Предлагаемые фиксы

### Fix 1 (Критический): Pre-seed + early heartbeat ДО полного bootstrap

В `workers/svr_apply_scheduler.py`, в функции `svr_apply_scheduler()`, сразу после получения `oracle_addr`, **ДО блока `_bootstrap()`**:

```python
# FAST PRE-SEED: заполняем applied-store ДО bootstrap (он может идти 30-60s).
# oracle_addr известен сразу. Все вызовы — AaveOracle.getAssetPrice() без aggregator.
_token_map_fast: dict[str, str] = {}
for _a, _i in {**getattr(config, "COLLATERAL_WHITELIST", {}),
               **getattr(config, "DEBT_TOKENS", {})}.items():
    _s = (_i or {}).get("symbol")
    if _s and _s not in _token_map_fast:
        _token_map_fast[_s] = _a

_svr_assets_fast = getattr(config, "SVR_AFFECTED_ASSETS",
    frozenset({"WETH", "WBTC", "LINK", "ARB", "AAVE", "weETH", "wstETH", "rETH"}))
for _fast_sym in _svr_assets_fast:
    _fast_tok = _token_map_fast.get(_fast_sym)
    if not _fast_tok:
        continue
    try:
        _fast_p = _get_applied_price(w3, oracle_addr, _fast_tok)
        if _fast_p:
            set_applied_oracle_price(_fast_sym, _fast_p)
    except Exception:
        pass
set_applied_scheduler_heartbeat()   # ← heartbeat ПОСЛЕ pre-seed, ДО bootstrap
```

Результат: через ~100–200ms после старта (5–8 параллельных RPC-вызовов) все SVR-активы доступны для Gate 12s. Bootstrap продолжается — нужен для aggregator addresses + getLogs.

---

### Fix 2 (Высокий, 5 строк): LST-токены в seed-цикле

В `workers/svr_apply_scheduler.py` переместить определение `_lst_tokens` (строки 301–310) **ВЫШЕ**, до строки 291 (до seed-цикла), затем добавить после строки 294:

```python
# Сидируем LST-композиты (не входят в asset_token)
for _la, _lt in _lst_tokens.items():
    _lp = _get_applied_price(w3, oracle_addr, _lt)
    if _lp:
        set_applied_oracle_price(_la, _lp)
```

---

### Fix 3 (Высокий): WS-подписка на SecondaryRoundIdUpdated

В `_newheads_apply_loop()`, передать `agg_cs` и `agg_to_asset` в thread. В `_run()`, после подписки на newHeads, добавить параллельную подписку на DualAggregator-логи:

```python
await ws.send(json.dumps({
    "jsonrpc": "2.0", "id": 2,
    "method": "eth_subscribe",
    "params": ["logs", {
        "address": list(agg_cs),
        "topics":  [_SECONDARY_ROUND],
    }]
}))
```

При получении события SecondaryRoundIdUpdated: немедленно вызвать `_fire_if_applied(asset, "unlock")` + `notify_update`. Срезает лаг детектирования с 0–500ms до <20ms.

Требует изменения сигнатуры `_newheads_apply_loop(pending, oracle_addr, asset_token, lst_tokens, ws_url)` → добавить `agg_cs, agg_to_asset`.

---

### Fix 4 (Стратегический): SVR pre-event fire для глубоких позиций

**СТАТУС: НЕ РЕАЛИЗОВАН — высокий revert rate, плохое соотношение выигрыш/реверт.**

Идея: при `apply_ts - PREWARM_LEAD` (2s до apply) отправить pre-signed TX в секвенсор до подтверждения apply, чтобы оказаться в очереди раньше конкурента.

**Почему не делаем:**

Pre-submit TX за 2s до `apply_ts = recorded_timestamp + 30s`. TX попадёт в блоки T+28–T+29.75s. В каждом из этих блоков условие DualAggregator ещё не выполнено:

```
block.timestamp < recorded_timestamp + cutoffTime  → Aave oracle = старая цена → HF > 1.0
```

Результат: `not_liquidatable` → revert. Для нормального apply-окна pre-submit за 2s = **100% revert rate** на всех позициях, где именно текущий round N делает позицию ликвидируемой впервые (самый частый сценарий во время cascade).

Fix 4 помогает только если позиция уже была ликвидируемой с предыдущего apply-цикла (round N-1 applied уже ниже liq). Но такие позиции должны быть взяты на предыдущем apply-событии.

**Главный кейс ($997 WBTC, delta_blocks=106) закрыт Fix 3:** это был SecondaryRoundIdUpdated (досрочный unlock в T+26.5s). WS-подписка детектирует его за <20ms и стреляет без revert-риска — pre-submit не нужен.

**Что реально закрывает оставшуюся гонку latency на normal-apply:**

Конкурент и мы оба детектируем apply-блок через newHeads — это чистая гонка latency. Правильный путь — снижение RTT в цепочке `_check_one → notify_update → scan_loop → sign → broadcast`, а не спекулятивный pre-submit с высоким revert rate.

---

## Связанные файлы

- `workers/svr_apply_scheduler.py` — основной файл всех фиксов 1–3
- `workers/sniper_gates.py` — Gate 12s (строки 1626–1638), Gate 12b (строки 1641–1673)
- `cache/price_cache.py` — `_get_applied_price`, `_applied_uncertain`, `applied_scheduler_alive`
- `workers/sniper_oracle.py` — `oracle_logs_loop` (строки 926–1076, proxy-адреса)
