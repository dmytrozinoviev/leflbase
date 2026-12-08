# Refactor: dex_liquidity_worker → Multicall3 batch

**Статус:** DONE (2026-06-03)  
**Приоритет:** Medium (temporary mitigation: DEX_LIQUIDITY_POLL_SEC=120s → вернули 60s)  
**Файл:** `workers/dex_liquidity_worker.py`  
**Ожидаемый результат:** poll body 30s → **< 1s**, cold_pool нагрузка 72 calls → **2 calls**

---

## 1. Проблема

### Симптом
```
[DEX_LIQ] WARNING: poll body 30530ms (>30000ms = 50% of 60s) — TVL drift risk, Gate 2 may read stale _POOL_TVL
```

### Root cause — последовательные cold_pool вызовы

Каждый poll-цикл делает N **последовательных** вызовов через `acquire_cold_slot()`:

```
Uniswap V3 pairs:   ~30 пар × slot0()      = 30 cold_slot
                    ~30 пар × balanceOf()   = 30 cold_slot
Camelot LST:        3 пула × 2 вызова       =  6 cold_slot
Fluid LST:          3 пула × 1 вызов        =  3 cold_slot
─────────────────────────────────────────────────────────
                                  Итого:     ~69 cold_slot
```

**cold_pool = 3 req/s (shared** с hf_batch, breakdown, NCM, near_cascade).  
Доля dex_liquidity: ~1 req/s → 69 / 1 = **~70 секунд** worst case, ~30s на практике.

Граница предупреждения: 50% × 120s = 60s (после патча интервала). На 60s интервале была 50% × 60s = 30s.

### Почему это проблема

1. **Gate 2 (POOL_PRE_FIRE)** читает `_POOL_TVL` который обновляется только этим воркером. Устаревший TVL → неверное решение "пул слишком мелкий".
2. **cold_pool contention**: 69 вызовов каждые 120s = 0.58 req/s — забирает ~19% cold_pool capacity у hf_batch.
3. **Предсказуемость**: poll тянется 30s, перекрывается со следующим poll-циклом в худшем случае.

---

## 2. Текущая архитектура

```python
# dex_liquidity_worker.py — main loop (упрощённо)

for coll_sym, debt_sym, ... in pairs:          # ~30 итераций
    acquire_cold_slot()
    slot0 = pool_contract.functions.slot0().call()   # 1 cold_slot
    sqrt_p = slot0[0]
    # ... compute spot_usd ...

    acquire_cold_slot()
    t0_bal = token_contract.functions.balanceOf(pool_addr).call()  # 1 cold_slot
    # ... compute tvl_usd ...

_poll_non_univ3_lst_tvls(w3, acquire_cold_slot, on_cold_429)
    # Camelot: 3 пула × 2 = 6 cold_slot
    # Fluid:   3 пула × 1 = 3 cold_slot
```

**Итого: 69 последовательных RPC-вызовов, каждый ждёт cold_slot.**

---

## 3. Предлагаемое решение — Multicall3 aggregate3

Существующий паттерн в проекте: `attack_window_refresh_worker.py` — уже использует aggregate3 для батчинга getUserAccountData по 15 вызовов за раз.

Для dex_liquidity_worker нужно то же самое, но для `slot0()` и `balanceOf(address)`.

### Целевая архитектура

```python
# ПОСЛЕ рефакторинга

# Шаг 1: собрать все calls в один список
calls = []
for pool_addr, token_addr, pool_addr in pairs_with_resolved_addresses:
    calls.append({"target": pool_addr,  "allowFailure": True, "callData": SLOT0_SELECTOR})
    calls.append({"target": token_addr, "allowFailure": True, "callData": encode_balanceof(pool_addr)})

# Camelot + Fluid тоже в этот же список

# Шаг 2: один aggregate3 вызов (<=50 sub-calls)
acquire_cold_slot()                              # 1 cold_slot
results = mc3.functions.aggregate3(calls).call() # возвращает все результаты

# Шаг 3: decode и update caches
for i, (coll_sym, ...) in enumerate(pairs):
    slot0_raw   = results[i*2]
    balance_raw = results[i*2 + 1]
    if slot0_raw.success:
        sqrt_p = decode_slot0(slot0_raw.returnData)
    if balance_raw.success:
        tvl = decode_balanceof(balance_raw.returnData)
```

**Итого: 69 calls → 2 aggregate3 вызова = 2 cold_slot.**

---

## 4. Детали реализации

### 4.1 Multicall3 ABI (уже есть в attack_window_refresh_worker)

```python
_MULTICALL3_ADDR = "0xcA11bde05977b3631167028862bE2a173976CA11"

_AGGREGATE3_ABI = [{
    "inputs": [{"components": [
        {"name": "target",       "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData",     "type": "bytes"},
    ], "name": "calls", "type": "tuple[]"}],
    "name": "aggregate3",
    "outputs": [{"components": [
        {"name": "success",    "type": "bool"},
        {"name": "returnData", "type": "bytes"},
    ], "name": "returnData", "type": "tuple[]"}],
    "stateMutability": "view",
    "type": "function",
}]
```

### 4.2 Encoders и decoders

```python
from eth_abi import decode as abi_decode
from web3 import Web3

# ── slot0() ──────────────────────────────────────────────────────────────────
# keccak256("slot0()") = 0x3850c7bd...
_SLOT0_SELECTOR = Web3.keccak(text="slot0()")[:4]

def encode_slot0() -> bytes:
    return _SLOT0_SELECTOR

def decode_slot0(return_data: bytes) -> int:
    """Returns sqrtPriceX96 (uint160) or 0 on failure."""
    if not return_data or len(return_data) < 32:
        return 0
    try:
        result = abi_decode(
            ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"],
            return_data,
        )
        return result[0]  # sqrtPriceX96
    except Exception:
        return 0

# ── balanceOf(address) ───────────────────────────────────────────────────────
# keccak256("balanceOf(address)") = 0x70a08231...
_BALANCEOF_SELECTOR = Web3.keccak(text="balanceOf(address)")[:4]

def encode_balanceof(account: str) -> bytes:
    """Encode balanceOf(account) calldata."""
    from eth_abi import encode as abi_encode
    return _BALANCEOF_SELECTOR + abi_encode(["address"], [account])

def decode_balanceof(return_data: bytes) -> int:
    """Returns uint256 balance or 0 on failure."""
    if not return_data or len(return_data) < 32:
        return 0
    try:
        return abi_decode(["uint256"], return_data)[0]
    except Exception:
        return 0
```

### 4.3 Fluid pool — raw bytes decode

Fluid уже использует raw eth_call с ручным decode (`word[16]`). Это тоже работает через Multicall3:

```python
# Fluid: encode getPoolReserves(pool_addr)
_GET_POOL_RESERVES_SELECTOR = Web3.keccak(text="getPoolReserves(address)")[:4]

def encode_fluid_reserves(pool_addr: str) -> bytes:
    from eth_abi import encode as abi_encode
    return _GET_POOL_RESERVES_SELECTOR + abi_encode(["address"], [pool_addr])

def decode_fluid_eth_available(return_data: bytes) -> float:
    """word[16] = available ETH (wei) for LST→ETH swap."""
    word_start = 16 * 32
    if not return_data or len(return_data) < word_start + 32:
        return 0.0
    return int.from_bytes(return_data[word_start:word_start + 32], "big") / 1e18
```

### 4.4 Новая структура poll loop

```python
def _poll_all_multicall3(
    w3, mc3, pairs, pool_addresses, pairs_token0_addr,
    camelot_pools, fluid_pools, eth_price,
    acquire_cold_slot, on_cold_429, get_cold_w3
):
    """
    Единый батч: все slot0 + balanceOf (UniV3 + Camelot) + Fluid getPoolReserves.
    Возвращает количество успешно обновлённых primary пар.
    """
    # ── Строим вызовы ────────────────────────────────────────────────────────
    call_index: list[dict] = []   # метаданные для decode
    calls: list[dict] = []        # для aggregate3

    # UniV3: slot0 + balanceOf для каждой пары
    for coll_sym, debt_sym, coll_addr, debt_addr, coll_dec, debt_dec, fee, is_primary in pairs:
        key = (coll_sym, debt_sym, fee)
        pool_addr = pool_addresses.get(key)
        if not pool_addr:
            continue
        token0_addr = pairs_token0_addr.get(key)  # нужен для balanceOf

        calls.append({"target": pool_addr,  "allowFailure": True, "callData": encode_slot0()})
        call_index.append({"type": "slot0",     "key": key, "coll_sym": coll_sym, "debt_sym": debt_sym,
                            "fee": fee, "coll_dec": coll_dec, "debt_dec": debt_dec,
                            "coll_addr": coll_addr, "is_primary": is_primary, "pool_addr": pool_addr})

        calls.append({"target": token0_addr, "allowFailure": True, "callData": encode_balanceof(pool_addr)})
        call_index.append({"type": "balanceof", "key": key, "coll_sym": coll_sym, "debt_sym": debt_sym,
                            "fee": fee, "coll_dec": coll_dec, "debt_dec": debt_dec,
                            "is_primary": is_primary, "is_coll_token0": ...})

    # Camelot: token balanceOf + WETH balanceOf
    for sym, (pool_addr, token_addr) in camelot_pools.items():
        calls.append({"target": token_addr, "allowFailure": True, "callData": encode_balanceof(pool_addr)})
        call_index.append({"type": "camelot_token", "sym": sym, "pool_addr": pool_addr})
        calls.append({"target": WETH_ADDR,  "allowFailure": True, "callData": encode_balanceof(pool_addr)})
        call_index.append({"type": "camelot_weth",  "sym": sym})

    # Fluid: getPoolReserves
    for sym, pool_addr in fluid_pools.items():
        calls.append({"target": FLUID_RESOLVER_ADDR, "allowFailure": True,
                      "callData": encode_fluid_reserves(pool_addr)})
        call_index.append({"type": "fluid", "sym": sym})

    if not calls:
        return 0

    # ── Батчим: 50 sub-calls за aggregate3 ──────────────────────────────────
    _BATCH = 50
    all_results = []
    for i in range(0, len(calls), _BATCH):
        batch = calls[i:i + _BATCH]
        try:
            acquire_cold_slot()                                  # 1 slot на весь батч
            results = mc3.functions.aggregate3(batch).call()
            all_results.extend(results)
        except Exception as e:
            if on_cold_429(e):
                w3 = get_cold_w3()
                mc3 = w3.eth.contract(address=_MULTICALL3_ADDR, abi=_AGGREGATE3_ABI)
            all_results.extend([{"success": False, "returnData": b""}] * len(batch))

    # ── Decode + update caches ───────────────────────────────────────────────
    n_primary_updated = 0
    prev_spot: dict = {}   # (coll_sym, debt_sym, fee) → last spot

    for idx, meta in enumerate(call_index):
        if idx >= len(all_results):
            break
        result = all_results[idx]
        if not result.success:
            continue

        t = meta["type"]
        if t == "slot0":
            sqrt_p = decode_slot0(result.returnData)
            if sqrt_p == 0:
                continue
            # compute spot_usd из sqrtPriceX96 (логика из _spot_from_sqrt)
            ...
            update_dex_pool_price(meta["coll_sym"], meta["debt_sym"], meta["fee"], spot_usd)
            if meta["is_primary"]:
                update_dex_spot_price(meta["coll_sym"], spot_usd)
                n_primary_updated += 1

        elif t == "balanceof":
            balance = decode_balanceof(result.returnData)
            # compute tvl_usd, call update_pool_tvl_by_fee(...)
            ...

        elif t == "camelot_token":
            balance = decode_balanceof(result.returnData)
            lst_price = get_price(meta["sym"]) or eth_price
            tvl_usd = (balance / 1e18) * lst_price * 2
            if tvl_usd > 0:
                update_camelot_liq_tvl(meta["sym"], tvl_usd)

        elif t == "camelot_weth":
            weth_bal = decode_balanceof(result.returnData)
            weth_usd = (weth_bal / 1e18) * eth_price
            if weth_usd > 0:
                update_camelot_weth_available(meta["sym"], weth_usd)

        elif t == "fluid":
            eth_avail = decode_fluid_eth_available(result.returnData)
            if eth_avail > 0:
                update_fluid_liq_available(meta["sym"], eth_avail * eth_price)

    return n_primary_updated
```

---

## 5. Изменения в main loop

```python
def dex_liquidity_worker():
    ...
    # Добавить: инициализация mc3
    mc3 = w3.eth.contract(
        address=Web3.to_checksum_address(_MULTICALL3_ADDR),
        abi=_AGGREGATE3_ABI,
    )
    # Добавить: token0 адреса для balanceOf (нужны для decide которому token делать balanceOf)
    pairs_token0_addr = _build_token0_map(pairs, pool_addresses)

    while not KILL_EVENT.is_set():
        ...
        _iter_start = time.time()

        # ЗАМЕНЯЕМ весь for-pair-loop + _poll_non_univ3_lst_tvls НА:
        n_primary_updated = _poll_all_multicall3(
            w3, mc3, pairs, pool_addresses, pairs_token0_addr,
            _CAMELOT_LST_POOLS, _FLUID_LST_POOLS, eth_price,
            acquire_cold_slot, on_cold_429, get_cold_w3,
        )

        # При ротации w3 нужно и mc3 пересоздать — вернуть из функции
        ...
```

---

## 6. Что нужно предусмотреть

| Аспект | Детали |
|--------|--------|
| **w3 rotation при 429** | При ротации w3 нужно пересоздать `mc3` (Contract привязан к provider). Функция должна возвращать обновлённый `w3`/`mc3`. |
| **token0 mapping** | Для balanceOf нужен адрес token0 пула. Сейчас он вычисляется inline через `coll_int < debt_int`. Нужно предварительно построить mapping `(coll_sym, debt_sym, fee) → token0_addr`. |
| **allowFailure=True** | Обязательно — иначе одна поломка кладёт весь batch. Каждый результат проверяем `.success`. |
| **Batch size** | 50 sub-calls на aggregate3 безопасны. 69 total calls → 2 batch вызова. |
| **Fluid decode** | Fluid возвращает packed bytes, не ABI-encoded. `word[16] × 32` = ETH available. Тот же decode что сейчас (строка 270-275). |
| **DEX_LIQUIDITY_POLL_SEC** | После рефакторинга можно вернуть 60s. Poll body < 1s → 1.7% overhead. |

---

## 7. Ожидаемые результаты

| Метрика | До | После |
|---------|----|----|
| cold_pool вызовов за poll | 69 | **2** |
| Poll body duration | ~30s | **< 1s** |
| Предупреждение DEX_LIQ WARNING | каждые 120s | **никогда** |
| cold_pool capacity freed | +0.58 req/s | ← отдаётся hf_batch/breakdown |
| DEX_LIQUIDITY_POLL_SEC | 120s (mitigation) | можно вернуть **60s** |
| Gate 2 freshness | max 120s | max 60s |

---

## 8. Референс — как это сделано в attack_window_refresh_worker

Файл: `workers/attack_window_refresh_worker.py`, функция `_aggregate3()`:

```python
_BATCH_SIZE = 15    # sub-calls per aggregate3
_MULTICALL3_ADDR = "0xcA11bde05977b3631167028862bE2a173976CA11"

def _aggregate3(w3, calls: list) -> list:
    mc = w3.eth.contract(address=_MULTICALL3_ADDR, abi=_AGGREGATE3_ABI)
    return mc.functions.aggregate3(calls).call()
```

Для getUserAccountData (returns tuple) — decode через `eth_abi.decode(["uint256","uint256","uint256","uint256","uint256","uint256",...], returnData)`.

Та же логика применима для `slot0` (returns tuple) и `balanceOf` (returns uint256).

---

## 9. Тест после рефакторинга

```python
# tests/test_dex_liquidity_multicall.py

def test_encode_slot0():
    from web3 import Web3
    sel = Web3.keccak(text="slot0()")[:4]
    assert sel.hex() == "3850c7bd"

def test_decode_balanceof_empty():
    assert decode_balanceof(b"") == 0

def test_decode_slot0_zero():
    assert decode_slot0(b"\x00" * 32) == 0

def test_poll_body_time(mocker):
    # mock aggregate3 → assert poll < 2s
    ...
```

---

## 10. Связанные файлы

- `workers/dex_liquidity_worker.py` — основной файл рефакторинга
- `workers/attack_window_refresh_worker.py` — референс (строки 128–258)
- `analysis/dex_liquidity_model.py` — caches (update_pool_tvl, update_dex_spot_price, ...)
- `config.py` — DEX_LIQUIDITY_POLL_SEC (вернуть 60s после рефакторинга)
- `docs/RPC_MAP.md` — §4b 429 behaviour, обновить после
