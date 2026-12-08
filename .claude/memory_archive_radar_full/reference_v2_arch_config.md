---
name: reference-v2-arch-config
description: "V2-эра — полный пайплайн, Plan 14 oracle gate, ключевые параметры конфига, liq_price формула, Stage 5 воркеры, особенности пайплайна"
metadata: 
  node_type: memory
  type: reference
  originSessionId: 5be361a9-f232-4a48-8ba5-4323b207f2f8
---

# Архитектурный пайплайн V2 (полный)
```
borrow_scanner → borrowers_queue → hf_batch_worker (Multicall3) → positions_queue
                                                                          ↓
price_worker (WS ~50ms) → price_cache + oracle_price_cache → hf_worker ← position_breakdown_worker
cex_price_worker (Binance) → price_cache ONLY (NOT oracle_price_cache)       → watchlist_cache
                                           ↓
radar_worker ← PRICE_UPDATE       decision_worker (attack_mode, multi-hop calldata)
                                           ↓
sniper_loop: price_cache wake → ORACLE GATE (oracle_price_cache) → fire TX
             (Plan 14: CEX будит для presign, oracle разрешает отправку)
                                   opportunity_queue (PriorityQueue по score)
                                           ↓
                                   execution_worker (pre-check get_oracle_price для _deep_skip)
                                           ↓
                                   FlashLiquidator.liquidate() → _withdraw()

timeboost_worker → polls Express Lane auction каждые 20s
```

## Plan 14 — Oracle Gate Fix (2026-03-27, сессия 61)
Критический фикс 100% failure rate (418 попыток, 0 успехов). Корень: CEX-цена (Binance) обновляла price_cache на 50-150ms раньше Chainlink → sniper стрелял до обновления Aave oracle → 80.6% REVERT `not_liquidatable`. Добавлен `oracle_price_cache` (пишет только price_worker); oracle gate в `sniper_loop._try_execute()` перед `allocate_nonce()`: `oracle_p/liq_price >= 1.0 → skip`; `execution_worker._deep_skip` использует `get_oracle_price()`.

## Конфиг — ключевые параметры
- `PAPER_MODE = False` — LIVE
- `FLASH_LOAN_FEE_RATE = 0.0009`, `CLOSE_FACTOR = 0.5`, `MAX_DEBT_USD = 2M`, `SKIP_DEBT_USD = 10M`
- `MIN_PROFIT_USD = 0.0` (gas ~$0.05), `MIN_DEBT_USD = 0.1`
- `HF_ATTACK_THRESHOLD = 1.008` — attack mode (pre-sign TX)
- `HF_EXECUTION_THRESHOLD = 0.9997` — tx при `price < liq_price × 0.9997` (0.9999→0.9995 2026-06-02 → 0.9997 2026-06-09)
- `DEEP_ATTACK_HF_THRESHOLD = 0.9999` — skip pre-check (save 120ms)
- `HF_WATCHLIST_THRESHOLD = 1.30`, `HF_DEBT_WATCHLIST_THRESHOLD = 1.40`, `HF_ATTACK_WINDOW = 1.03`
- `GAS_MULTIPLIER_ATTACK = 1.02`, `GAS_MULTIPLIER_NORMAL = 1.0` (FIFO — gas не даёт приоритета; Audit#81 P0-2)
- `MIN_PGR = 1.05`, `MAX_CONSECUTIVE_REVERTS = 10`, `MAX_DAILY_LOSS_USD = 50.0`
- `FAST_LANE_ENABLED = False` — sniper_loop primary executor
- `TIMEBOOST_POLL_SEC = 20`, `SNIPER_POLL_MS = 2000`

**liq_price формула (aave_positions_fetcher.py):**
`liq_price = oracle_price + total_debt_usd × (1 - hf) / (tokens × effective_lt)`, где `effective_lt = acc[3]/10000` (E-Mode-aware). P2-5 Audit#81: раньше hardcoded LT (82.5% WETH) при E-Mode LT=93% → liq_price на 13% выше реального.

**DEBT_TOKENS (Audit#81):** wstETH (E-Mode only), GHO ($1 stable), FRAX/LUSD (legacy, thin). FRAX/LUSD/GHO — Aave FL 0.09%, НЕ в BALANCER_LIQ_DEBT_V2_ASSETS (GHO: Balancer ревертит BAL#528).

## Stage 5 — воркеры (session 27)
- `aave_event_listener`: Borrow/Repay/Supply/Withdraw poll 30s → refresh watchlist (drift fix)
- `dex_liquidity_worker`: Uniswap V3 slot0 + TVL 60s → dex_liquidity_model
- `watchlist_watchdog`: 120s — emergency refresh позиций >900s / high drift
- `sequencer_latency_monitor`: per-RPC rolling latency → dynamic ranking
- `oracle_gap_detector`: Chainlink vs DEX spot, флаг gap >0.5%
- `cross_dex_arbitrage`, `watchlist_health_monitor` (position age + HF drift)

## Особенности пайплайна
- `position_refresh_worker`: watchlist refresh 300s + deep scan 7200s (все active из DB)
- `hf_worker` → `decision_worker`: передаёт `event_price` (цена момента детекции)
- `aave_positions_fetcher`: ОДНА пара (best collateral + best debt) на заёмщика
- TG бот: 24 команды; `/watchlist` — `⚡ HF<1.00` отдельным бакетом
- `position_breakdown_worker`: вызывает `touch_position(borrower)` → health_monitor
