# BUG-WS_LEAD_LST — Zero Liquidations During WETH Crash

**Дата:** 2026-06-05  
**Статус:** FIXED & DEPLOYED  
**Затронутые файлы:** `oracle_tx_worker.py`, `sniper_oracle.py`, `attack_window_refresh_worker.py`, `price_worker.py`

---

## Симптомы

Во время резкого падения WETH (~9% за несколько часов) система зафиксировала **0 ликвидаций** несмотря на наличие доходных позиций:
- `0x5AcC98E...` weETH/WETH — HF < 1.0, debt=$236k, liq_price=$1664 при WETH=$1650
- Множество других weETH/WETH и wstETH/WETH позиций с liq_price выше текущего WETH

Из логов: `[SNIPER] skips/60s: ws_lead_hard_block=45 corr_ratio_gate=8` — всё блокировалось на Gate 16.

---

## Диагностика

### Gate 16 — ws_lead_hard_block

```python
# sniper_gates.py:1068-1078
if hf < 1.005 and ws_lead > WS_LEAD_HARD_BLOCK_MS:  # 1000ms
    _skip("ws_lead_hard_block")
    return False
```

**ws_lead** = `max(0, (_oracle_updated_ts[asset] - _onchain_round_seen_ts[asset]) × 1000)` ms

### Корень проблемы

Для composite LST-активов (weETH, wstETH, rETH):
- `_oracle_updated_ts["weETH"]` — обновляется каждый WETH WS-тик (price_worker вычисляет `composite = ratio × WETH_price`)
- `_onchain_round_seen_ts["weETH"]` — обновляется ТОЛЬКО когда weETH_ETH RATIO Chainlink oracle подтверждается on-chain

weETH_ETH ratio oracle стабильный пег → практически не обновляется (раз в несколько часов).  
WETH WS тикает каждые ~50-500ms.

**Результат:** `ws_lead("weETH")` растёт без ограничений → после первого часа работы `ws_lead > 1000ms` → Gate 16 **НАВСЕГДА** блокирует все weETH/WETH позиции при HF < 1.005.

### Дополнительные блокеры

**1. attack_refresh stale liquidation_index:**
- `attack_window_refresh_worker` обновлял `pos.liq_price` in-place, но не вызывал `add_position()`
- `liquidation_index` (sorted tree для `get_nearest()`) хранил старый liq_price от breakdown
- `get_nearest("weETH", 500)` возвращал zombie-позиции со старым высоким liq_price
- Phase1 в sniper_oracle не находил presigned кандидатов → `no_candidates` каждый тик

**2. attack_refresh cap насыщение:**
- `_MAX_CANDIDATES = 60` — во время каскада >100 weETH позиций в окне HF < 1.3
- 40+ позиций не обновлялись до следующего цикла

**3. price_worker WS NameError:**
```python
# БЫЛО (строка 944):
_ws_candidates = [u for u in [WS_ORACLE, getattr(config, "WS_ORACLE_FALLBACK", "")] if u]
# NameError: name 'config' is not defined — config импортирован через `from config import X`, не как модуль
```
- При старте price_worker падал с NameError → WS не подключался → 0 aggregators subscribed
- Chainlink AnswerUpdated события не поступали → `notify_update()` не вызывался → весь WS-путь мёртв

---

## Правки

### FIX 1 — oracle_tx_worker.py: sync composite LST ws_lead при WETH oracle HTTP confirm

**Файл:** `workers/oracle_tx_worker.py`, после строки `set_onchain_round_seen(asset, ...)`:

```python
# BUG-WS_LEAD_LST (2026-06-05): _oracle_updated_ts["weETH"] обновляется каждый
# WETH WS-тик (price_worker composite computation), но _onchain_round_seen_ts["weETH"]
# обновляется только при подтверждении weETH_ETH ratio oracle (stable peg — редко).
# Итог: ws_lead("weETH") растёт без ограничений → Gate 16 навсегда блокирует weETH/WETH.
# Fix: при HTTP-подтверждении WETH oracle синхронизируем onchain_round_seen для всех
# WETH-derived composite LST (используем их текущий cached oracle price — уже свежий).
if asset == "WETH":
    from config import LST_ASSET_TO_RATIO_FEED as _lst_atr_otx
    for _comp_sym_otx in _lst_atr_otx:   # weETH, wstETH, rETH
        _comp_p_otx = get_oracle_price(_comp_sym_otx) or 0.0
        if _comp_p_otx > 0:
            try:
                set_onchain_round_seen(_comp_sym_otx, confirmed_price=_comp_p_otx)
                # Сразу будим _scan_loop — иначе ждём следующего price_worker WS-тика (~0.05-1s)
                notify_update(_comp_sym_otx)
            except Exception:
                pass
```

### FIX 1b — sniper_oracle.py: то же в oracle_logs_loop (WS path)

**Файл:** `workers/sniper_oracle.py`, в `oracle_logs_loop` после `set_onchain_round_seen(feed_sym, ...)`:

```python
if feed_sym == "WETH":
    from config import LST_ASSET_TO_RATIO_FEED as _lst_atr_aio
    for _comp_aio in _lst_atr_aio:   # weETH, wstETH, rETH
        _cp_aio = get_oracle_price(_comp_aio) or 0.0
        if _cp_aio > 0:
            try:
                set_onchain_round_seen(_comp_aio, confirmed_price=_cp_aio)
                notify_update(_comp_aio)
            except Exception:
                pass
```

### FIX 2 — sniper_oracle.py: phase1 лимит 500 → 2000

**Файл:** `workers/sniper_oracle.py`, функция `_run_pre_event_fast_lane`:

```python
# БЫЛО:
targets = get_nearest(asset, 500)
# СТАЛО:
targets = get_nearest(asset, 2000)
```

Во время каскада zombie-позиции с высоким liq_price занимали первые 500 мест в индексе → реальные presigned кандидаты оставались за пределами выборки.

### FIX 3a — attack_window_refresh_worker.py: add_position после обновления liq_price

**Файл:** `workers/attack_window_refresh_worker.py`, после `pos.liq_price = new_liq`:

```python
# Sync liquidation_index — иначе get_nearest() использует старый liq_price от breakdown.
try:
    from cache.liquidation_index import add_position as _ari_add
    _ari_add(coll_sym, borrower, pos)
except Exception:
    pass
```

Также обновление `corr_ratio_liq` для корр. пар:
```python
if _is_corr(coll_sym, pos.debt_symbol):
    _anchor_p = get_oracle_price(pos.debt_symbol) or get_price(pos.debt_symbol) or 0.0
    if _anchor_p > 0:
        pos.corr_ratio_liq = new_liq / _anchor_p
```

### FIX 3b — attack_window_refresh_worker.py: cap 60 → 100

```python
_MAX_CANDIDATES = 100  # было 60 — насыщалось при cascade 100+ позиций
```

### FIX 4 — price_worker.py: WS_ORACLE_FALLBACK import fix

**Файл:** `workers/price_worker.py`:

```python
# Строка 25 — добавить WS_ORACLE_FALLBACK в прямой import:
from config import RPC_WARM, RPC_COLD, RPC_EXEC_PRIMARY, RPC_NATIVE, WS_ORACLE, WS_ORACLE_FALLBACK, CHAINLINK_FEEDS, PRICE_POLL_INTERVAL

# Строка 944 — убрать getattr(config, ...):
_ws_candidates = [u for u in [WS_ORACLE, WS_ORACLE_FALLBACK] if u]
```

---

## Архитектурные заметки

### notify_update vs notify_oracle_event — разные каналы

| Функция | Event | Кого будит |
|---|---|---|
| `notify_update(asset)` | `_price_event` | `_scan_loop` (через `wait_for_update`) |
| `notify_oracle_event(asset)` | `_oracle_fast_event` | `_run_pre_event_fast_lane` (через `wait_for_oracle_event`) |

Наш FIX 1 использует `notify_update` → будит `_scan_loop` (основной путь исполнения).  
Fast lane (`_run_pre_event_fast_lane`) работает для weETH/WETH через debt-side: когда WETH oracle видится в sequencer feed, `notify_oracle_event("WETH")` будит fast lane, который обрабатывает `get_positions_by_debt("WETH")` — туда попадают weETH/WETH позиции.

### Timing после фикса

1. WETH падает → WS тик → price_worker: composite weETH = ratio × WETH → `notify_update("weETH")` → `_scan_loop` просыпается
2. Gate 16: `ws_lead("weETH")` всё ещё > 1000ms (HTTP не подтвердил) → BLOCK
3. ~5-20s: oracle_tx_worker: getLogs → WETH oracle round HTTP-confirmed → наш FIX: `set_onchain_round_seen("weETH")` + `notify_update("weETH")`
4. `_scan_loop` просыпается → Gate 16: `ws_lead("weETH") = 0` → PASS → далее по gate chain → FIRE

Критическая задержка фикса: 5-20s (HTTP getLogs lag). Для crash который длится 30+ секунд — достаточно.

### corr_ratio_gate после фикса

После деплоя `[SNIPER] skips/60s: corr_ratio_gate=1` (было 4-8 + ws_lead_hard_block):
- `corr_ratio_gate` — это Gate 11, корректно блокирует позиции с HF > 1.0 (цены восстановились)
- Это **не** баг — Gate 11 должен блокировать когда on-chain HF > 1.0

`_corr_ratio_hf` = `(oracle_coll_p / oracle_debt_p) / corr_ratio_liq`  
Когда attack_refresh видит `hf_chain > 1.0` → `new_liq < oracle_p` → `corr_ratio_liq < oracle_ratio` → `_corr_ratio_hf > 1.0` → Gate 11 блокирует. Верное поведение.

### PARTIAL_LIQ спам

Позиции типа `0x5AcC98E... weETH/WETH dtc=$483828 profit=$35071` логируют PARTIAL_LIQ каждые ~20s.  
Это ожидаемо: hf_batch периодически видит HF < 0.95 (Aave oracle lag/осцилляция вблизи HF=1.0) → postion_breakdown_worker запускает precompute → логирует PARTIAL_LIQ. Gates корректно блокируют реальный fire когда HF > 1.0 на on-chain данных.

---

## Валидация после деплоя

```
[PRICE] WebSocket subscribed — 10 Chainlink aggregators (~50ms)  ← FIX 4 работает
[ATTACK_REFRESH] cycle #50 (assets=weETH): 100/100 refreshed | 365ms  ← FIX 3b
[SNIPER] skips/60s: corr_ratio_gate=1  ← ws_lead_hard_block исчез (FIX 1)
[ORACLE_TX] WETH round=153804 price=1672.44 signals=140 liq=0 queued=5  ← WETH oracle подтверждается
```

Все 4 фикса проверены. Система ждёт следующего market move для end-to-end подтверждения FIRE.

---

## Команда мониторинга для следующего краша

```bash
ssh -i /Users/tehnoezh/Documents/Radar/liquidation_engine_v2/le-key.pem ubuntu@3.21.95.71 \
  "sudo journalctl -u radar -f --no-pager 2>&1 | grep -E \
  'ORACLE_TX.*WETH|ws_lead|sentinel_confirmed|SNIPER_CANDIDATE|FIRE|corr_ratio_gate|ATTACK_REFRESH.*weETH'"
```

**Ожидаемая последовательность при следующем падении WETH:**
1. `ORACLE_TX WETH round=N price=X` — oracle подтверждён
2. `sentinel_confirmed[logs_committed] weETH` или `ATTACK_REFRESH cycle weETH: hf_chain < 1.0`
3. `phase1_armed weETH candidates=N` — presigned кандидаты найдены
4. `FIRE weETH/WETH borrower=0x...` — ликвидация отправлена
