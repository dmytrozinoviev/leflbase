# ПЛАН: Batch Liquidations в Python

**Дата:** 2026-06-09  
**Приоритет:** P1 — следующий sprint  
**Ожидаемый эффект:** +25-35% revenue (30.6% рынка — batch у конкурентов)

---

## 1. Что уже есть

### Контракт (готов полностью)

`FlashLiquidator v19` (`0x4bb56F8D05fF653c630838505BCB093f06be853d`) поддерживает:

```
liquidateManyBalancer(
    address[] borrowers,
    address[] collateral_assets,
    address  debt_asset,       ← ОДИН на весь batch (ключевое ограничение)
    uint256[] debt_amounts,
    bytes[]  swap_paths,
    uint256  total_min_profit_wei,
    uint256  deadline
)
```

**Encoder уже написан** в `analysis/calldata_encoder.py`:

```python
encode_liquidate_many_balancer(borrowers, collateral_assets, debt_asset,
                                debt_amounts, swap_paths, total_min_profit_wei, deadline)
encode_liquidate_many(...)  # версия с Aave FL 0.09%
```

### Python pipeline (чего НЕ хватает)

| Компонент | Статус |
|---|---|
| `encode_liquidate_many_balancer()` | ✅ Готов |
| `get_nearest(asset, 2000)` — получить N позиций | ✅ Готов |
| `get_positions(asset)` — snapshot всех позиций | ✅ Готов |
| `pos.pre_dtc_wei`, `pos.pre_swap_path` на позицию | ✅ Готов |
| Группировка кандидатов по `debt_symbol` | ❌ Нет |
| Сборка batch calldata из нескольких позиций | ❌ Нет |
| `_try_execute_batch_aio()` — gate chain для batch | ❌ Нет |
| Presign batch TX в decision_worker | ❌ Нет |

---

## 2. Ключевое ограничение контракта

**Все позиции в одном batch должны иметь одинаковый `debt_asset`.**

Balancer FL берётся один раз на весь batch. Это значит:
- `WETH/USDC` + `WBTC/USDC` + `weETH/USDC` → ✅ batch (debt=USDC для всех)
- `WETH/USDC` + `WETH/WETH` → ❌ нельзя смешивать

**Следствие:** группировка по `debt_symbol`. Основные группы в реальном рынке:
- `USDC` / `USDC.e` — крупнейшая группа (топ-1 у конкурентов)
- `USDT` — вторая группа
- `WETH` — третья (corr пары не включаем в batch)
- `DAI`, `FRAX`, `LUSD` — редкие

---

## 3. Текущий hot path (для понимания точек изменения)

```
sniper_loop._scan_loop():
  for asset in updated_assets:
    targets = get_nearest(asset, 2000)        # ← N=2000 уже достаточно
    positions = get_positions(asset)
    candidates = []
    
    for borrower in targets:                  # ← итерация по sorted liq_price
      pos = positions.get(borrower)
      passes = run_16_gates(borrower, pos)    # ← gate chain на каждого
      if passes:
        candidates.append((borrower, pos, score))
    
    candidates.sort(by_score, reverse=True)
    
    for borrower, pos, _ in candidates:       # ← ЗДЕСЬ: сейчас одиночный fire
      await _try_execute_aio(borrower, pos, ...)
```

**Точка изменения:** после сборки `candidates` → перед fire loop.

---

## 4. Архитектурное решение

**Гибридный подход: Phase 1 сейчас (hot path batch без presign), Phase 2 потом (presign batch).**

### Почему не только presign:
- Presign batch требует что несколько позиций одновременно в attack mode → редкий сценарий при первом запуске
- Hot path batch работает всегда, минимальный риск

### Почему не только hot path:
- Signing при fire добавляет ~8ms → для Kairos Phase 0 (3ms window) — мало
- Presign нужен для полного использования Kairos EL advantage

---

## 5. Phase 1: Batch в hot path (sniper_loop)

### 5.1 Новая логика в `sniper_loop._scan_loop()`

После сборки `candidates` — перед fire loop:

```python
# --- BATCH GROUPING ---
# Group gate-passing candidates by debt_symbol.
# Key constraint: liquidateManyBalancer requires single debt_asset.
_debt_groups: dict[str, list[tuple]] = {}
for _b, _p, _sc in candidates:
    _debt_key = getattr(_p, "debt_symbol", "")
    if _debt_key and getattr(_p, "pre_use_balancer", False):  # only Balancer FL eligible
        _debt_groups.setdefault(_debt_key, []).append((_b, _p, _sc))

_fired_borrowers: set[str] = set()

# Try batch for largest debt group first (most positions = most revenue)
_sorted_groups = sorted(_debt_groups.items(), key=lambda x: len(x[1]), reverse=True)
for _debt_sym, _group in _sorted_groups:
    if len(_group) < BATCH_MIN_SIZE:          # config: default 2
        continue
    _batch = _group[:BATCH_MAX_SIZE]          # config: default 5
    _ok = await _try_execute_batch_aio(
        _batch, asset, _debt_sym, account, contract_addr, t_wake,
        oracle_confirmed=oracle_confirmed,
    )
    if _ok:
        _fired_borrowers |= {b for b, _, _ in _batch}
        break  # one batch per asset per tick

# Fire remaining singles (non-batched or batch failed)
for borrower, pos, _ in candidates:
    if borrower in _fired_borrowers:
        continue
    if fired_this_asset >= effective_max_tx:
        break
    ok = await _try_execute_aio(borrower, pos, ...)  # existing single fire
    if ok:
        _fired_borrowers.add(borrower)
        fired_this_asset += 1
```

### 5.2 Новая функция `_try_execute_batch_aio()` в `sniper_gates.py`

```python
async def _try_execute_batch_aio(
    batch: list[tuple[str, Position, float]],  # [(borrower, pos, score), ...]
    coll_symbol: str,
    debt_symbol: str,
    account,
    contract_addr: str,
    t_wake: float,
    oracle_confirmed: bool = False,
) -> bool:
    """
    Build and fire a multi-borrower liquidateManyBalancer TX.
    All positions share debt_symbol (Balancer FL constraint).
    Returns True if TX was submitted.
    """
    # GATE B-0: minimum viable batch
    if len(batch) < 2:
        return False

    # GATE B-1: validate pre_computed data for all members
    valid = []
    for borrower, pos, score in batch:
        if not pos.pre_dtc_wei or not pos.pre_swap_path:
            continue  # skip positions without precomputed data
        if pos.pre_computed_at and time.time() - pos.pre_computed_at > PRE_COMPUTE_TTL:
            continue  # stale precompute — skip from batch, will fire as single
        valid.append((borrower, pos, score))

    if len(valid) < 2:
        return False

    # GATE B-2: all must use Balancer FL (pre_use_balancer = True)
    if not all(getattr(p, "pre_use_balancer", False) for _, p, _ in valid):
        # Drop non-Balancer positions
        valid = [(b, p, s) for b, p, s in valid if getattr(p, "pre_use_balancer", False)]
        if len(valid) < 2:
            return False

    # GATE B-3: total gas estimate check
    # ~350k per position + ~100k base ≈ conservative estimate
    _estimated_gas = 100_000 + len(valid) * 380_000
    if _estimated_gas > BATCH_GAS_LIMIT:        # config: default 2_500_000
        # Trim to fit
        valid = valid[:max(2, (BATCH_GAS_LIMIT - 100_000) // 380_000)]

    # GATE B-4: total Balancer FL depth check
    # Sum of all debt_to_cover_wei vs Balancer pool TVL
    _total_dtc_usd = sum(getattr(p, "pre_dtc_usd", 0.0) for _, p, _ in valid)
    _pool_depth = get_balancer_pool_depth(debt_symbol)  # existing function
    if _pool_depth and _total_dtc_usd > _pool_depth * 0.5:
        # Trim batch to fit within 50% of pool depth
        _cumulative = 0.0
        trimmed = []
        for b, p, s in valid:
            _cumulative += getattr(p, "pre_dtc_usd", 0.0)
            if _cumulative > _pool_depth * 0.5:
                break
            trimmed.append((b, p, s))
        if len(trimmed) < 2:
            return False
        valid = trimmed

    # GATE B-5: oracle gate — require all positions oracle_confirmed
    # OR all positions deeply below liq_price (HF < BATCH_ORACLE_DEPTH_THRESHOLD)
    _oracle_depth = getattr(config, "BATCH_ORACLE_DEPTH_THRESHOLD", 0.980)
    for borrower, pos, _ in valid:
        _price = get_oracle_price(coll_symbol) or get_price(coll_symbol) or 0.0
        _hf_ratio = _price / pos.liq_price if pos.liq_price > 0 else 1.0
        if not oracle_confirmed and _hf_ratio >= _oracle_depth:
            return False  # not deep enough for batch without confirmation

    # BUILD batch calldata
    try:
        _borrowers = [b for b, _, _ in valid]
        _colls = [pos.collateral_asset for _, pos, _ in valid]
        _debt_asset_addr = valid[0][1].debt_asset
        _dtc_list = [pos.pre_dtc_wei for _, pos, _ in valid]
        _paths = [pos.pre_swap_path for _, pos, _ in valid]
        _total_mp = sum(pos.pre_mp_wei or 0 for _, pos, _ in valid)
        _deadline = int(time.time()) + TX_DEADLINE_SEC

        batch_calldata = encode_liquidate_many_balancer(
            borrowers=_borrowers,
            collateral_assets=_colls,
            debt_asset=_debt_asset_addr,
            debt_amounts=_dtc_list,
            swap_paths=_paths,
            total_min_profit_wei=_total_mp,
            deadline=_deadline,
        )
    except Exception as e:
        _log(f"[BATCH] calldata build error: {e}")
        return False

    # SIGN & FIRE
    try:
        nonce = allocate_nonce()
        gas_price_wei = max(
            int(get_gas_price() * 1e9 * GAS_MULTIPLIER_ATTACK),
            ARBITRUM_MIN_GAS_PRICE_WEI,
        )
        tx = {
            "to": contract_addr,
            "data": batch_calldata,
            "gas": _estimated_gas,
            "gasPrice": gas_price_wei,
            "nonce": nonce,
            "chainId": CHAIN_ID,
        }
        signed = account.sign_transaction(tx)
        raw_tx = bytes(signed.raw_transaction)
    except Exception as e:
        reset_nonce(nonce)
        _log(f"[BATCH] sign error: {e}")
        return False

    # Calculate aggregate profit for logging and Gattaca threshold
    _total_profit = sum(getattr(p, "pre_profit", 0.0) for _, p, _ in valid)
    _names = "+".join(b[:8] for b, _, _ in valid)

    await fire_batch_aio(
        raw_tx=raw_tx,
        borrowers=_borrowers,
        total_profit=_total_profit,
        coll_symbol=coll_symbol,
        debt_symbol=debt_symbol,
        batch_size=len(valid),
        nonce=nonce,
        t_wake=t_wake,
    )

    _log(f"[BATCH] fire {len(valid)}x {coll_symbol}/{debt_symbol} "
         f"profit=${_total_profit:.0f} nonce={nonce} [{_names}...]")
    return True
```

### 5.3 Новая функция `fire_batch_aio()` в `sniper_broadcast.py`

Минимальный wrapper вокруг существующего `_fire_async_coro`:

```python
def fire_batch_aio(
    raw_tx: bytes,
    borrowers: list[str],
    total_profit: float,
    coll_symbol: str,
    debt_symbol: str,
    batch_size: int,
    nonce: int,
    t_wake: float,
) -> None:
    """Submit batch liquidation TX to broadcast loop."""
    # Gattaca threshold: use total profit (sum across all positions)
    _include_gattaca = (
        config.GATTACA_ENABLED
        and total_profit >= config.GATTACA_MIN_PROFIT_USD
    )
    asyncio.run_coroutine_threadsafe(
        _do_broadcast_aio(raw_tx, include_gattaca=_include_gattaca),
        _aio_loop,
    )
    # TG notification (batch label)
    _notify_batch_fire(borrowers, total_profit, coll_symbol, debt_symbol, batch_size, nonce)
```

---

## 6. Phase 2: Presign batch в decision_worker

> Phase 2 реализуется после подтверждения Phase 1 работает корректно.

### Концепция

В `decision_worker._process_hf_batch()`, когда обрабатывается HF_BATCH event с несколькими позициями одного `debt_symbol`:

1. После расчёта calldata для каждой позиции индивидуально — проверяем наличие batch-кандидатов
2. Группируем по `debt_symbol` кандидатов с `attack_mode=True`
3. Строим `encode_liquidate_many_balancer(...)` для группы
4. Сохраняем в presign cache с ключом = `"batch:" + sorted_borrowers_hash`

### Presign cache key для batch

```python
# В presigned_tx_cache.py — добавить:
def store_batch(
    batch_key: str,          # "batch:" + sha256(sorted borrowers)[:16]
    nonce: int,
    raw_tx: bytes,
    gas_price_wei: int,
    operator_addr: str = "",
    borrowers: list[str] = None,
) -> None: ...

def get_batch(batch_key: str, gas_price_wei: int) -> bytes | None: ...
```

### Когда fire использует presigned batch

В `_try_execute_batch_aio()` перед fresh signing:
```python
_batch_key = "batch:" + _build_batch_key(_borrowers)
_raw_presigned = _presign_cache.get_batch(_batch_key, gas_price_wei)
if _raw_presigned:
    raw_tx = _raw_presigned  # use presigned
else:
    # fresh sign (Phase 1 fallback)
    ...
```

---

## 7. Конфиг-переменные (добавить в config.py)

```python
# Batch liquidations
BATCH_ENABLED          = True          # master switch
BATCH_MIN_SIZE         = 2             # minimum positions in batch
BATCH_MAX_SIZE         = 5             # maximum positions per batch TX
BATCH_GAS_LIMIT        = 2_500_000     # max gas for batch TX (5 × 400k + overhead)
BATCH_ORACLE_DEPTH_THRESHOLD = 0.980   # oracle gate: require HF < 0.980 for unconfirmed batch
BATCH_PRESIGN_ENABLED  = False         # Phase 2 flag (default off until validated)
```

---

## 8. Риски и митигации

### R1: Partial revert — одна позиция в batch становится not_liquidatable
**Вероятность:** Средняя (позиции на границе)  
**Последствие:** Весь batch ревертится, газ сгорает (~$0.30–0.50)  
**Митигация:**
- `BATCH_ORACLE_DEPTH_THRESHOLD = 0.980` — только позиции глубже 2% от liq_price
- Сортировка: берём самые глубокие (наименьший HF) первыми
- При revert: логируем, перезапускаем как single TXs (автоматически через следующий tick)

### R2: Flash loan pool depth не хватает на весь batch
**Вероятность:** Низкая (Balancer USDC pool очень глубокий)  
**Последствие:** Revert  
**Митигация:** Gate B-4 проверяет sum(dtc) против 50% pool depth перед fire

### R3: Gas overflow при большом batch
**Вероятность:** Низкая при `BATCH_MAX_SIZE=5`  
**Последствие:** Revert `out of gas`  
**Митигация:** Gate B-3 оценивает gas и обрезает batch. Консервативная оценка 380k/позиция + 100k base ≈ 2.0M для 5 позиций (лимит Arbitrum 32M — безопасно с запасом)

### R4: Batch медленнее single (signing overhead)
**Вероятность:** Высокая для Phase 0 (Kairos EL)  
**Последствие:** Пропускаем Phase 0 для batch без presign  
**Митигация:** Phase 1 работает на oracle_confirmed path (Δ=1). Phase 2 добавляет presign для Kairos.

### R5: Batch не нужен при cascade (один заёмщик dominant)
**Вероятность:** Средняя  
**Последствие:** Batch не даёт преимущества, overhead без выгоды  
**Митигация:** `BATCH_MIN_SIZE=2` — batch формируется только если ≥2 позиции. Если не набирается, fallback на single без потерь.

---

## 9. TG уведомления для batch

Новый формат (добавить в Telegram-бот):

```
[OHIO] 🔫🔫 Batch Fire x3

WETH/USDC × 3 позиции
Профит: ~$8,240 (сумм)
Nonce: 1847
└ 0x5eFb...2A33 $4,100
└ 0x3718...3b4b $2,950
└ 0x0541...5F4e $1,190
```

```
[OHIO] ✅ Batch Success x3

WETH/USDC × 3 | Gas: 1,247,000
Прибыль: ~$8,240
TX: 0xabc123...
```

---

## 10. Метрики успеха

| Метрика | Цель | Как мерить |
|---|---|---|
| Batch TX % | >15% от всех fires | log `[BATCH]` / total fires |
| Batch success rate | >70% | successful / attempted |
| Revenue uplift | +20-30% | USD profit week-over-week |
| Avg batch size | 2.5-3.5 | log `batch_size` field |
| Gas per liquidation in batch | <150k (vs 370k single) | `gas / batch_size` |

---

## 11. Последовательность имплементации

```
Шаг 1: config.py
  └── добавить BATCH_* переменные

Шаг 2: analysis/calldata_encoder.py
  └── убедиться что encode_liquidate_many_balancer() корректна (уже есть)

Шаг 3: workers/sniper_broadcast.py
  └── добавить fire_batch_aio()
  └── добавить _notify_batch_fire()

Шаг 4: workers/sniper_gates.py
  └── добавить _try_execute_batch_aio()

Шаг 5: workers/sniper_loop.py
  └── добавить batch grouping после candidates сборки
  └── вызов _try_execute_batch_aio() перед single fire loop

Шаг 6: тест на live с BATCH_MAX_SIZE=2, BATCH_ORACLE_DEPTH_THRESHOLD=0.970
  └── наблюдать в логах
  └── если batch success rate >60% → повысить BATCH_MAX_SIZE до 5

[Позже] Шаг 7: Phase 2 presign batch в decision_worker
```

---

## 12. Файлы под изменение

| Файл | Изменение | Строки |
|---|---|---|
| `config.py` | +6 BATCH_* переменных | +10 |
| `workers/sniper_loop.py` | batch grouping + fire call | +40 |
| `workers/sniper_gates.py` | `_try_execute_batch_aio()` | +120 |
| `workers/sniper_broadcast.py` | `fire_batch_aio()` + TG | +50 |
| `analysis/calldata_encoder.py` | без изменений | — |
| `cache/presigned_tx_cache.py` | Phase 2: batch key | +40 |
| `workers/decision_worker.py` | Phase 2: batch presign | +80 |

**Итого Phase 1:** ~220 строк нового кода, 0 изменений контракта.
