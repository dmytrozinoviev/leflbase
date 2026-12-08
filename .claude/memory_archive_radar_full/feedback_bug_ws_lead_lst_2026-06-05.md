---
name: bug-ws-lead-lst-2026-06-05
description: BUG-WS_LEAD_LST — gate 16 permanently blocked all weETH/WETH liquidations; also attack_refresh stale index + price_worker WS NameError
metadata: 
  node_type: memory
  type: feedback
  originSessionId: c68b80be-89d5-4d2a-beac-2c0fefef2a4e
---

## BUG-WS_LEAD_LST (2026-06-05) — Корень zero liquidations во время WETH crash

### Root cause
`_oracle_updated_ts["weETH"]` обновляется при каждом WETH WS-тике (price_worker вычисляет composite = ratio × WETH_price).
`_onchain_round_seen_ts["weETH"]` обновляется только когда weETH_ETH RATIO Chainlink oracle подтверждается (stable peg → раз в несколько часов).

Результат: `ws_lead("weETH") = max(0, _oracle_updated_ts - _onchain_round_seen_ts) × 1000` растёт без ограничений → Gate 16 (ws_lead_hard_block, порог 1000ms) НАВСЕГДА блокирует все weETH/WETH позиции при HF < 1.005.

### Fix (deployed 2026-06-05)
**oracle_tx_worker.py** (HTTP getLogs path): после `set_onchain_round_seen(asset="WETH")`:
```python
if asset == "WETH":
    for _comp_sym_otx in LST_ASSET_TO_RATIO_FEED:  # weETH, wstETH, rETH
        _comp_p_otx = get_oracle_price(_comp_sym_otx) or 0.0
        if _comp_p_otx > 0:
            set_onchain_round_seen(_comp_sym_otx, confirmed_price=_comp_p_otx)
            notify_update(_comp_sym_otx)  # wakes _scan_loop immediately
```

**sniper_oracle.py** (oracle_logs_loop WS path): то же самое после `set_onchain_round_seen(feed_sym="WETH")`.

**Why:** `notify_update("weETH")` будит `_scan_loop` (asyncio.to_thread → wait_for_update), который сразу ищет weETH-кандидатов. Без этого пришлось бы ждать следующего WS price_worker тика (~0.05-1s).

### Связанные фиксы в той же сессии

**attack_refresh stale liquidation_index** (attack_window_refresh_worker.py):
attack_refresh обновлял `pos.liq_price` in-place, но НЕ вызывал `add_position()` → `get_nearest()` возвращал zombie-позиции со старым liq_price → phase1 no_candidates.
Fix: после `pos.liq_price = new_liq` добавлен вызов `_ari_add(coll_sym, borrower, pos)`.

**attack_refresh cap** (attack_window_refresh_worker.py): `_MAX_CANDIDATES = 60` → `100` (было насыщение во время каскада 100+ weETH позиций).

**price_worker NameError** (price_worker.py):
```python
# БЫЛО: getattr(config, "WS_ORACLE_FALLBACK", "") — NameError т.к. config не импортирован как модуль
# СТАЛО:
from config import WS_ORACLE_FALLBACK  # строка 25
_ws_candidates = [u for u in [WS_ORACLE, WS_ORACLE_FALLBACK] if u]  # строка 944
```
Из-за этого бага price_worker WS падал при каждом старте → subscribed 0 aggregators → НЕТ WS Chainlink ценового потока.

**Why:** `from config import X, Y` не делает `config` доступным как модуль — нужен отдельный `import config` или прямой импорт нужных атрибутов.

### Архитектурное понимание (не очевидно)

- `notify_update(asset)` → `_price_event.set()` → будит `_scan_loop` (wait_for_update)
- `notify_oracle_event(asset)` → `_oracle_fast_event.set()` → будит `_run_pre_event_fast_lane` (wait_for_oracle_event)
- Это разные события! Наш fix использует `notify_update` (для scan_loop), НЕ `notify_oracle_event` (fast lane).
- Fast lane для weETH можно было бы добавить через `set_oracle_pending("weETH") + notify_oracle_event("weETH")` в oracle_tx_worker, но это enhancement, не bug fix.

### Validation

После деплоя: `[SNIPER] skips/60s: corr_ratio_gate=1` (было 4-8 + ws_lead_hard_block).
`ws_lead_hard_block` исчез из skip stats → fix работает.
`[PRICE] WebSocket subscribed — 10 Chainlink aggregators (~50ms)` — WS снова работает.

**How to apply:** При диагностике zero liquidations для LST-пар (weETH/WETH, wstETH/WETH, rETH/WETH) в первую очередь проверить ws_lead в логах. Если `ws_lead_hard_block` присутствует → ratio oracle стал stale → нужен sync через WETH oracle confirmation.
