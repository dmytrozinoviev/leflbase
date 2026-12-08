# Aave Liquidation Pipeline — полная архитектурная схема (v3)

> **Актуально:** 2026-06-10 (v3 — asyncio hot path). Контракт: FlashLiquidator v19. Сервер: Ohio (c6i.large, 2 vCPU).
> **Scope:** архитектура, пути исполнения, gate chain, RPC-топология, latency.
> **2026-06-03 фиксы:** `_pair_class()` reverse corr pairs (volatile→correlated); Camelot LST swap fee (0.3%→0.05%); Balancer depth fire-time re-check (gate BAL); Position.pre_use_balancer / pre_dtc_usd.
> **2026-06-05 фиксы (GATE 9 audit):** MAINTAINED timer 90s→70s; attack_refresh cap 40→60→100; _try_direct_hf_update liq_threshold BUG fix; emergency oscillation guard; safe_age в price_worker.
> **2026-06-05 фиксы (Gate 5/6 + boundary latency):** BUG-GATE5-GATE6-ORDER: Gate 6 теперь выполняется ДО Gate 5 (пул восстановился, pool_too_shallow=-999999 больше не блокирует Gate 5 вечно); BUG-BORDERLINE-CONFIRMED: Gate 12 ws_lead=0 bypass (HTTP confirmed = on-chain price, borderline check избыточен); BUG-BORDERLINE-WAKE: notify_update при hf<1.0 — scan_loop просыпается за 5–10ms вместо 2000ms; BUG-GATE12B-BORDERLINE-BYPASS: Gate 12b пропускается если borderline кеш подтвердил hf<1.0 (1s TTL) — итоговая latency для boundary WETH/USDC ~10ms вместо 250ms.
> **2026-06-09 фиксы:** **BUG-CROSS-LST** — weETH/wstETH, rETH/wstETH, weETH/rETH, rETH/weETH добавлены в `CORRELATED_DEBT_SIDE` → Gate 11 ratio_hf; до фикса эти пары шли через Gate 12 USD-gate → 100% not_liquidatable reverts при движении WETH/USD. **Batch liquidations Phase 1** — `_try_execute_batch_aio` (gates B-1..B-6): группировка кандидатов по debt_symbol, liquidateManyBalancer(OP=15) — N позиций × 1 TX, Balancer 0% FL; `_fire_batch_async_coro` + `_fire_batch_forensics_coro`. **BUG-STALE-CAP** — dual-bucket в `_get_candidates()`: 20 слотов резервируется для позиций `age>90s` (oldest-first), 80 слотов — urgency sort; до фикса с 4000+ watchlist corr-pair позиции (oracle_p/liq≈0.997) стабильно вылетали за топ-100 → liq_price_updated_at рос до 1000s+ → Gate 9 блокировал 14 HOT позиций.
> **2026-06-09 batch fixes (Phase 2):** **BUG-BATCH-OOG-MISCLASSIFY** — ratio-based OOG: `gas_used ≥ 90% × gas_limit` (вместо абс. порога 900k); batch x5 потребляет 1.2–1.4M без OOG → не блокировать 24h. Gas per position: 380k→**500k** (weETH/LST large-amount V3 swaps cross many ticks). `BATCH_GAS_LIMIT` 2.5M→**4M**. **BUG-BATCH-PRE-MP-WEI** — `pre_mp_wei` снижен 50%→**10% net profit** (min=$1): 50% от gross прибыли превышал ожидаемый net profit для крупных позиций с большим slippage через тонкий пул → "FL: multi-bal: profit insufficient" revert. **BUG-BATCH-EMPTY-REVERT** — `('execution reverted', '0x')` в `_classify_revert` теперь возвращает `contract_revert` (terminal, no retries) вместо `revert`; Balancer nested callback обрезает error string. **B-5 oracle depth** (oracle_confirmed): теперь применяется `HF_EXECUTION_THRESHOLD` даже при oracle_confirmed=True (ранее gate пропускался целиком → borderline позиции включались в batch → revert).
> **2026-06-10 — фиксы по аудиту пролива 2026-06-05** (`2026-06-10_AUDIT_PROLIV_WHY_WE_MISS.md`, Фазы 1–5):
> **Ф1 (P0)**: FIX-1.10 broadcast drain — победитель НЕ отменяет остальные пути (41% fires испарялись gattaca-only); batch: Gate 9 parity в B-1, claim lifecycle до receipt, batch-revert без бана primary + pair-guard; ws_lead watchdog; receipt RPC → Alchemy (`RPC_RECEIPT`); hourly баланс операторов; gas headroom при подписи (`GAS_FIRE_HEADROOM=1.30`, gas poll 15s→5s).
> **Ф2 (P1, доктрина «подтверждённый выстрел»)**: FIX-2.1 slow-sweeper — exec path `path_s`: подтверждённый on-chain HF<1 (≥2 блока) → обход всех oracle-гейтов; FIX-2.2 позитивное HTTP-подтверждение (Gate 10 debt-side / corr / Gate 12b — незасеянная цена блокирует); FIX-2.3 REVERT_STILL_LIQ — реверт при on-chain HF<1 → re-fire вместо NOT_LIQ_BLOCK; FIX-2.4 pre-event backoff `_N_BAD` 1→3; FIX-2.5 kill switch per-категория (not_liquidatable/competitor не кормят паузу); FIX-2.6 real-time инвалидация чужих ликвидаций (WSS burn cooldown + LiquidationCall subscribe).
> **2026-06-11 — FIX-ROUND-NS + FIX-WETH-LST-SYNC** (`2026-06-11_WS_LEAD_LST_STUCK_AUDIT.md`): namespace-коллизия roundId (proxy `phase<<64|round` от HTTP/force_fetch против aggregator round от WS/getLogs/sentinel) отравляла монотонный guard `_oracle_round_id` → все WS/getLogs/sentinel записи oracle_price_cache молча отвергались с первого HTTP-цикла; WS-пересчёт composite LST был мёртв. Фикс: маска `& (2^64−1)` + reset-gap 10k (апгрейд агрегатора). LST round_seen синк — единый хелпер `confirm_weth_derived_round_seen()` во всех 6 WETH-confirm путях; round_seen в HTTP-путях ставится ДО accept-гейта.
> **2026-06-12 — FIX-SVR-APPLY + FIX-BORDERLINE-FALLBACK + FIX-CRL-DIVERGE + FIX-REVERTED-TRANSMIT** (`2026-06-11_BUG_CORR_REVERSE_FALSE_POSITIVE.md`, дополнение): СИСТЕМНОЕ — фиды WETH/WBTC/LINK/ARB/AAVE = Chainlink **DualAggregator (SVR)**: AaveOracle применяет цену на **2–31s+ позже AnswerUpdated** (замер: WETH round 161542 — event 472492530, apply 472492653). Новый Gate 12s: fire по Dual-активу требует ПРИМЕНЁННУЮ цену (`AaveOracle.getAssetPrice`, кэш 1s, async); смена applied-цены будит scan_loop (стреляем в apply-блок). Fallback-пендинги больше не глушат borderline (`_authoritative_pending`); corr_ratio_liq самокорректируется инвариантом R_onchain/HF_onchain (CRL_DIVERGE); реверт keeper transmit гасит фантомную pending-цену.
> **Ф3 (P1)**: новый `crash_promotion_worker` (падение ≥2%/мин → bulk-промоушен из БД мимо hf_batch-очереди); bootstrap_watchlist — HF ASC первым + DB-добор HF<1.05.
> **Ф4 (P2)**: FIX-4.1 mp_wei floor (Gattaca-floor только для TX, идущих в Kairos); FIX-4.2 liq_price co-moving families + удалена подмена «весь портфель = один актив»; FIX-4.3 urgency = boundary-first (`abs(ratio−0.999)`, зомби в хвост); FIX-4.4 Gate 6/7 без CEX-прокси (`_gate67_onchain_hf`); FIX-4.5 corr debt-нога ws-confirm; FIX-4.6 Gate 13 → inline recompute; FIX-4.7 corr_usd_safety_guard только forward.
> **Ф5 (P3)**: FIX-5.1 same-asset пары (WETH/WETH, USDT/USDT, USDC/USDC — fire только sweeper-путём); FIX-5.2 partial liquidation для китов (UniV3-fallback corr-depth ×20, venue/fee/est_hf фиксы); FIX-5.3 гигиена (DAI decimals, dedup, мёртвый код); FIX-5.4 batch corr per-member ratio-логика (`_batch_corr_member_ok`).
> **Тюнинг**: `HF_EXECUTION_THRESHOLD` 0.9995→**0.9997**; `PRE_EVENT_FIRE_FAST_LANE=`**False** (A/B: predictive early-fire 0/15 wins vs reactive 3/3); sentinel/Phase-2 poll — пул RPC с ротацией + общий кэш тёплых AsyncWeb3 (FIX-READ-*, см. RPC_MAP.md); oracle_logs_loop — пул 7 провайдеров, Lava в PRIMARY.

---

## 1. Четыре слоя пайплайна

| Слой | Назначение | Target latency | RPC-основа |
|------|-----------|----------------|------------|
| **COLD** — discovery, breakdown, refresh | Находим заёмщиков, вычисляем liq_price, кладём в watchlist | 30s–2h | `rpc_cold_pool` (3 req/s) + `rpc_logs_pool` (arb1 CDN) |
| **WARM** — oracle, price, HF-monitor | Следим за ценами, вычисляем HF, пресайним calldata | 10–100ms | Alchemy WSS (`zRhYf`) + Binance WS + sequencer feed |
| **HOT** — gate → fire | Принимаем решение "стрелять", выделяем nonce | < 2ms (gate chain) | In-memory only |
| **BROADCAST** — TX → sequencer | Шлём подписанный TX по 2 HTTP + Kairos EL | ~3ms | Gattaca EL (2.3ms) + arb1-sequencer (276ms) + Alchemy B0XYM HTTP (276ms) |

---

## 2. Полная диаграмма пайплайна

```
═══════════════════════════════════════════════════════════════════════════════
COLD PATH                                                  Latency: 30s – 2h
═══════════════════════════════════════════════════════════════════════════════

  borrow_scanner (WSS: Alchemy zRhYf)
    Aave Borrow events → borrowers_queue

  debt_burn_scanner (WSS: Alchemy zRhYf)
    VariableDebtToken Transfer(to=0x0) — burns при repay + liquidation
    12 контрактов: по одному на каждый DEBT_TOKEN
    → borrower в watchlist → add_addresses(PRIORITY_HOT) → breakdown → evict если debt=0
    → borrower активен в DB → add_addresses(PRIORITY_WARM)
    Catch-up при реконнекте: rpc_logs_pool LOW
    HTTP fallback: getLogs poll каждые 30s
    FIX-2.6 (2026-06-10): burn watchlist-заёмщика → set_cooldown_pending_verify(30s)
      сразу (WSS real-time, было: окно до 30s через aave_state_listener poll);
      breakdown, подтвердив HF<1, снимает ТОЛЬКО такой cooldown
      (confirm_still_liquidatable; post-revert cooldown'ы не трогаются).
      Вторая WSS-подписка на том же соединении: Aave Pool LiquidationCall →
      process_liquidation_call_fast (немедленный 30s cooldown, дедуп по
      (tx_hash, borrower)); 30s-poll aave_state_listener остаётся backstop'ом
                                  ↓
  hf_batch_worker
    Multicall3 HF batch, 20 sub-calls/batch, rpc_cold_pool[1] = arb1 CDN (3 req/s)
    Пишет HF-projection baseline в DB: last_coll_price/last_debt_price = get_price(symbols)
    Развилка по HF:
      HF < HF_MAINTAIN_THRESHOLD=1.10  → breakdown (MAINTAINED: свежий liq_price + presign)
      1.10 ≤ HF < 1.30, НЕ в watchlist  → breakdown ОДИН раз (OBSERVE-init: baseline liq_price)
      1.10 ≤ HF < 1.30, уже tracked     → SKIP breakdown (OBSERVATION, кэш liq_price)
      HF ≥ 1.30 и в watchlist           → breakdown (proper eviction)
                                  ↓
  position_breakdown_worker × 4
    Batch pre-fetch: fetch_multi_user_positions(batch_size=10)
      N×25 sub-calls = 1 aggregate3 call → 1 cold_pool slot
      HOT positions: warm pool FIRST (arb1 CDN → Ankr → Infura → Nodereal)
    → liq_price = oracle_price + total_debt × (1-hf) / (denom × effective_lt)
      где effective_lt = currentLiquidationThreshold / 10000 (E-Mode aware)
      FIX-4.2a (2026-06-10, multi-collateral): denom = Σ co-moving tokens_i ×
      (P_i/P_best) по семействам _CO_MOVING_FAMILIES (ETH = WETH+LST, BTC =
      WBTC+tBTC) вместо только best-leg — для LST-портфелей (WETH+wstETH+weETH)
      знаменатель был занижен → liq_price слишком низкий → Gate 12 блокировал
      реально ликвидируемые позиции на ETH-каскаде (C9a). Single-collateral
      путь не изменился. Same-asset пары (FIX-5.1): liq_price = P_conf/hf
      (снэпшот для индексов/Gate 9, не триггер — HF price-инвариантен)
    → _simulate_profit() → calldata → presign
    → watchlist_cache.add_position(borrower, coll, debt, hf, liq_price)
                                  ↓
  position_refresh_worker  (maintain/observe tiers)
    HOT tier (HF<1.02):          каждые 30s → breakdown
    MAINTAINED tier (1.02–1.10): каждые 70s → breakdown + precompute + presign
      (2026-06-04: поднят с 1.03; 2026-06-05: 90s→70s — 50s margin до LIQ_PRICE_MAX_AGE_SEC=120s)
    OBSERVATION tier (1.10–1.30): каждые 1800s → hf_batch (НЕ breakdown)
      → детект окна для этих позиций — in-memory (hf_worker, бесплатно)
    Near-liq accel: HF<1.005 + liq_price age>20s → HOT requeue
                    HF<1.015 + liq_price age>60s → HOT requeue
    Deep scan (все active borrowers из DB): каждые 7200s → hf_batch

  subgraph_sync (TheGraph, раз в 24h)
    Fresh borrowers → borrowers_queue (add_borrowers → hf_batch)
    borrowers_queue HARD_CAP=20000 + backpressure

  protocol_event_scanner  ⏸ DISABLED (SUPPORTED_PROTOCOLS=["aave"])

  interest_accrual_scanner
    NEAR tier [1.30, 1.60): min debt $50k, каждые 120s, max 200
    FAR  tier [1.60, 2.50): min debt $1M,  каждые 300s, max 150

  near_cascade_monitor
    NEAR tier [1.30, 1.60): все debt sizes, каждые 60s, max 400
    FAR  tier [1.60, 2.50): min debt $100k, каждые 120s, max 200
    Multicall3 getUserAccountData через rpc_cold_pool (bypass borrowers_queue)

  hf_worker near-scan → admission projection (price-triggered)
    Триггер: flash ≥1.5% single / cumulative drift ≥0.3%, 180s cooldown
    db.get_admission_candidates_by_collateral/_by_debt(asset, price)
    → проекция HF_proj = last_hf × (price/last_coll_price) < margin (1.32)

  crash_promotion_worker (FIX-3.1, 2026-06-10)
    record_price(asset, price) — in-memory 60s-окно; зовётся из hf_worker на
    каждом PRICE_UPDATE (включая inline-LST ветку WETH), без RPC/DB в hot path
    Триггер: падение ≥ CRASH_DROP_PCT_PER_MIN=2% от пика минуты (cooldown 60s/asset)
    → get_admission_candidates_by_collateral(limit=CRASH_PROMOTION_LIMIT=2000)
    → фильтр уже-watchlisted → прямой Multicall3 по 50 (cold pool, 429-ротация)
    → HF < HF_WATCHLIST_THRESHOLD → add_position("PENDING") + positions_queue
      (HOT при HF<1.10, иначе WARM), last_hf ASC — самые рисковые первыми
    Обходит borrowers_queue → hf_batch (дренаж ~1800/3min не успевал за обвалом:
    514 ликвидаций 06-05 «в БД, не в watchlist»). Существующий near-scan
    остаётся путём для движений <2%/мин

  watchlist_watchdog (каждые 120s)
    Emergency refresh: positions liq_price_updated_at age >900s → PRIORITY_WARM requeue

  attack_window_refresh_worker (event-driven)
    Назначение: держать liq_price свежим для HF<1.30, обходя positions_queue
    Триггер: price_cache.wait_for_attack_refresh(timeout=60s)
    Поток:
      1. Получает updated_assets
      2. Per-asset cooldown 10s
      3. _get_candidates(HF<1.30, liq_price_age>5s), cap _MAX_CANDIDATES=100
         Dual-bucket (BUG-STALE-CAP): 20 резервных слотов для age>90s (oldest-first)
         + 80 слотов urgency sort. FIX-4.3 (2026-06-10): urgency =
         (zombie ratio<0.97 → в хвост, abs(oracle/liq − 0.999)) — boundary-позиции
         первыми; до фикса ASC по oracle/liq ставил глубоко подводных зомби в
         голову 80 слотов → boundary вылетали за cap → Gate 9 блокировал лучшие.
      4. Multicall3 aggregate3(15) — getUserAccountData — keep-alive arb1 CDN
      5. In-place update: pos.liq_price, liq_price_updated_at, liq_price_breakdown_at, corr_ratio_liq
         + record_onchain_hf(pos, hf_chain) (FIX-2.1: onchain_hf/onchain_hf_at/
           onchain_hf_sub1_since — топливо sweeper-пути path_s)
         FIX-4.2b: удалена подмена collateral_amount=total_coll/oracle_p в
           emergency-fallback (завышала liq_price multi-collateral → premature fires);
           при denom≤0 работает консервативный fallback oracle/hf
      6. notify_update(asset) → sniper просыпается
         + при HF<1: add_target(ttl=15) → targets-путь _scan_loop ведёт sweeper
           мимо ценовых прокси-фильтров (FIX-2.1)
    Zombie eviction: liq_price=0 + age>24h → mark_inactive(DB) + remove_watchlist
    no_liq requeue: liq_price=0 + age>120s → HOT breakdown retry (каждые 120s)
    max liq_price_age ≈ 10s (cooldown 10s + batch <0.3s) << 120s STALE_BLOCK

═══════════════════════════════════════════════════════════════════════════════
WARM PATH                                                  Latency: 10–100ms
═══════════════════════════════════════════════════════════════════════════════

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  price_worker (Alchemy WSS zRhYf — eth_subscribe("logs"))               │
  │    AnswerUpdated × 10 Chainlink feeds:                                   │
  │      WETH, WBTC, USDC, USDT, DAI, ARB, LINK, wstETH, rETH, weETH       │
  │    → update_oracle_price(asset, price) → oracle_price_cache             │
  │    → update_price(asset, price) → price_cache                           │
  │    → notify_update(asset):                                               │
  │         channel 1 → sniper hot path                                     │
  │         channel 2 → attack_window_refresh_worker                        │
  │    NOT set_onchain_round_seen — WS не является on-chain подтверждением. │
  │    Authoritative round_seen ставится только из HTTP-путей:              │
  │      • oracle_tx_worker (250ms poll AnswerUpdated getLogs)              │
  │      • oracle_logs_loop (async, в hot_main)                             │
  │      • _oracle_poll_and_fire / sentinel (HTTP getLogs)                  │
  │      • force_fetch HTTP path (post-revert recovery)                     │
  │                                                                          │
  │  LST prices: wstETH = stETH/USD × ETH/USD, rETH = rETH/ETH × ETH/USD, │
  │              weETH = eETH/ETH × ETH/USD                                 │
  │  oracle_price_cache LST: oracle-first (Plan 14); price_cache LST: CEX  │
  │  force_fetch (post-revert, throttle 2s/asset): LST-aware ratio feed    │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  cex_price_worker (Binance aggTrade WSS)                                 │
  │    → price_cache ONLY (НЕ oracle_price_cache)                           │
  │    → notify_update(asset) → pre-wakes presign-цикл                     │
  │    Назначение: будит presign до Chainlink update; НЕ разрешает fire     │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  sequencer_feed_worker A+B (wss://arb1.arbitrum.io/feed — FREE)          │
  │    Binary l2Msg batch → decode RLP TX → Chainlink OCR2 transmit() match  │
  │    → set_oracle_pending(asset, TTL=20.0s)                               │
  │    → set_oracle_pending_price(asset, decoded_price)                     │
  │    → notify_oracle_event(asset) → _run_pre_event_fast_lane просыпается  │
  │    Преимущество: ~250ms раньше on-chain inclusion                       │
  │    PING_INTERVAL=30s, PING_TIMEOUT=20s, _SILENCE_TIMEOUT=150s          │
  │    FEED-B стартует с задержкой 45s (десинхронизация disconnect циклов) │
  │    Dual WSS dedup: price unchanged → notify_update гейтирован          │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  oracle_tx_worker (rpc_logs_pool HIGH lane = arb1 CDN)                   │
  │    eth_getLogs AnswerUpdated каждые 250ms (ORACLE_TX_SCAN_SEC=0.25)     │
  │    10 aggregators (USD + LST ratio):                                     │
  │      USD path:   WETH/WBTC/LINK/ARB/tBTC/GMX/AAVE — decode 1e8 price   │
  │      LST path:   wstETH_ETH/rETH_ETH/weETH_ETH — decode 1e18 ratio,    │
  │                  composite USD = ratio × oracle(WETH)                   │
  │    getLogs range: fromBlock = last_block+1, toBlock = current_block-4   │
  │      CDN 3-4 блока впереди committed state → toBlock=-4 гарантирует    │
  │      только закоммиченные блоки. Стоимость: +1s задержки;              │
  │      sentinel_persist покрывает near-liq на 15ms.                      │
  │    → set_onchain_round_seen(asset)  ← AUTHORITATIVE source             │
  │    → update_oracle_price(asset, price, round_id) — monotonic guard     │
  │    → notify_update(asset) → hot path + attack_refresh                  │
  │    Startup bootstrap: latestRoundData() для всех 10 фидов →            │
  │      _last_http_confirmed_price инициализирован сразу                  │
  │    _ws_lead_watchdog (30s, FIX-1.5): ws_lead>1000ms дольше 2 мин →     │
  │      принудительный re-confirm latestRoundData + TG-алерт (throttle    │
  │      30 мин). Класс «тихий гейт-блок на часы» (BUG-WS_LEAD_LST:        │
  │      4h ws_lead_hard_block утром 06-05) детектится за минуты           │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  hf_worker                                                               │
  │    PRICE_UPDATE event (от price_worker / cex_price_worker)               │
  │    hf = oracle_price × collateral_amount / total_debt_usd               │
  │    HF < HF_ATTACK_THRESHOLD=1.008 → decision_worker                    │
  │    Inline stable-debt touch:                                             │
  │      if hf < 1.05 and debt_symbol in STABLECOINS                        │
  │             and liq_price_breakdown_at age < STABLE_DEBT_TOUCH_MAX_AGE_SEC=300s:
  │          pos.liq_price_updated_at = now  ← gate 9 STALE_BLOCK недостижим│
  │    Option B — inline LST batches при WETH update                        │
  │    Cap top-20 candidates (по proximity к liq_price) per-asset per-tick  │
  │    → crash_promotion.record_price(asset, price) на каждом PRICE_UPDATE  │
  │      (включая inline-LST ветку; FIX-3.1)                                │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  decision_worker  (ThreadPoolExecutor max_workers=4)                     │
  │    subscribe(HF_BATCH) → dispatcher → _pool.submit(_process_hf_batch)   │
  │    HF < HF_ATTACK_THRESHOLD → simulate_profit → calldata → presign      │
  │    ws_lead_metric: max(0, (t_oracle_updated - t_onchain_round_seen)×1000)│
  └──────────────────────────────────────────────────────────────────════────┘

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  Дополнительные WARM воркеры                                             │
  │                                                                          │
  │  aave_event_listener (logs_pool HIGH, 30s)                              │
  │    Borrow/Repay/Supply/Withdraw → hot refresh watchlist borrowers        │
  │                                                                          │
  │  liquidation_call_monitor (logs_pool HIGH) — split                       │
  │    fast inline: 0 RPC, dedup(tx,borrower), PRIORITY_HOT requeue, 30s cd │
  │    analytics: liquidation_analytics_worker (daemon, q=2000, heartbeat)  │
  │                                                                          │
  │  dex_liquidity_worker (каждые 60s)                                       │
  │    Multicall3 aggregate3 batch: slot0 + balanceOf (UniV3 primary+alt)   │
  │    + Camelot balanceOf (LST + WETH) + Fluid getPoolReserves (LST)       │
  │    69 serial cold_pool → 2 aggregate3 вызова, poll body <1s (было ~30s) │
  │    → dex_liquidity_model: spot_price + pool_tvl → gate 2 (POOL_PRE_FIRE)│
  │                                                                          │
  │  aave_utilization_monitor (Multicall3 каждые 5s)                        │
  │    aToken utilization → balancer_depth.update_balance() → gate 1       │
  │                                                                          │
  │  fragility_worker → cascade_probability → AggressionProfile             │
  │    cascade_p > 0.7: min_profit=0.5, drift_max=0.05,                    │
  │                     max_tx_per_tick=6, max_candidates_per_tick=20        │
  │                                                                          │
  │  gmx_oracle_signal_worker (Binance CEX-proxy vs oracle Δ → presign)     │
  │  svr_oracle_worker + svr_event_worker (SVR bundle detection)            │
  │  dex_flow_worker (large Uniswap swap → pre-position)                    │
  │  uniswap_ws_worker (Alchemy zRhYf WSS, 19 pools real-time)             │
  │  worker_supervisor (main.py, 30s): is_alive() respawn + heartbeat       │
  └──────────────────────────────────────────────────────────────────────────┘

═══════════════════════════════════════════════════════════════════════════════
HOT PATH — два asyncio event loop                  Gate chain target: < 2ms
═══════════════════════════════════════════════════════════════════════════════

  Модульный split:
    sniper_state.py    — shared constants (MAX_TX_PER_TICK, PRICE_DRIFT_MAX, …)
    sniper_oracle.py   — price_feed_loop, oracle_logs_loop, sequencer_feed_loop,
                         _oracle_poll_and_fire, _oracle_poll_sentinel,
                         _run_pre_event_fast_lane
    sniper_gates.py    — _try_execute_aio (async, single-fire gate chain, 16 gates)
                         _try_execute_batch_aio (async, batch gate chain B-1..B-6)
                         sweep_gate_state_caches
    sniper_broadcast.py — _fire_async, _fire_async_coro, aiohttp sessions,
                          _do_broadcast_aio
                          _fire_batch_async_coro, _fire_batch_forensics_coro
    sniper_loop.py     — hot_main(), _scan_loop, _maintenance_loop (~400 строк)

  Два активных event loop:
    Loop 1 — hot_main (asyncio.run в sniper_loop thread):
      price_feed_loop, oracle_logs_loop, sequencer_feed_loop, _scan_loop,
      _maintenance_loop, _broadcast_keepalive_aio, _run_pre_event_fast_lane,
      + asyncio.create_task(_oracle_poll_and_fire/sentinel) из _run_pre_event_fast_lane
    Loop 2 — _aio_loop (sniper_broadcast, daemon thread):
      _do_broadcast_aio (HTTP broadcast aiohttp sessions)
      _fire_async/_fire_async_coro → run_coroutine_threadsafe(→ _aio_loop)

  hot_main() запускает через asyncio.gather():
    price_feed_loop(account, contract_addr)
    oracle_logs_loop(account, contract_addr)    # toBlock=curr-4
    sequencer_feed_loop()
    _broadcast_keepalive_aio()
    _scan_loop(account, contract_addr)
    _maintenance_loop(account, contract_addr)
    _run_pre_event_fast_lane(account, contract_addr)

  Граница Loop 1 ↔ threads:
    threads пишут → watchlist_cache, borrowers_queue, positions_queue, DB
    Loop 1 читает → watchlist_cache (GIL-atomic dict reads)
    Loop 1 пишет → oracle_price_cache, price_cache, execution_state
    Loop 1 → Loop 2: run_coroutine_threadsafe(_do_broadcast_aio, _aio_loop)

  ┌─ (A) _scan_loop ──────────────────────────────────────────────────────────┐
  │  await event от price_feed_loop / asyncio.sleep(timeout)                │
  │  → snapshot watchlist[asset] → await _try_execute_aio(borrower)        │
  │  Gate chain: pure in-memory, нет await внутри гейтов → < 2ms           │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌─ (D) _run_pre_event_fast_lane ────────────────────────────────────────────┐
  │  await asyncio.to_thread(wait_for_oracle_event, 2.0)                    │
  │                                                                          │
  │  keeper_tx_hash поток:                                                   │
  │    sequencer_feed → _set_keeper_hash(asset, keccak256(raw_tx_bytes))    │
  │    _run_pre_event_fast_lane → get_oracle_pending_keeper_hash(asset)     │
  │                                                                          │
  │  ── Phase 0 (PRE_EVENT_FIRE_FAST_LANE=False — ⏸ выключен 2026-06-10) ──│
  │    GATE10a: is_oracle_pending + oracle_pending_price / liq_price < 0.999│
  │      AND CEX confirms AND presigned AND oracle NOT going up              │
  │    → _pre_event_fire=True → bypass gates 12/12b/15/16                   │
  │    → _fire_async_coro() → Gattaca EL (~2ms) → block N (same as oracle) │
  │    Depth guard: pending/liq < 0.999 (flat, из config — 2026-06-04)     │
  │    oracle_confirmed=False в этих вызовах → GATE10a активен              │
  │                                                                          │
  │  ── Phase 1 — pre-select candidates in-memory (~1ms) ─────────          │
  │    (параллельно Phase 0 для тех же кандидатов)                          │
  │                                                                          │
  │  ── Phase 2 — _oracle_poll_and_fire(keeper_tx_hash) ──────────          │
  │    PRIMARY: eth_getTransactionReceipt(keeper_tx_hash)                   │
  │      receipt=None → sleep 15ms → retry                                  │
  │      receipt + AnswerUpdated → confirmed via receipt (NO curr-4 offset) │
  │      receipt committed, no AnswerUpdated → fallback to getLogs          │
  │    FALLBACK: getLogs toBlock=curr-4                                     │
  │    via= logged: "receipt" or "logs_committed"                           │
  │    → set_onchain_round_seen() → _try_execute_aio(oracle_confirmed=True) │
  │      oracle_confirmed=True → GATE10a ПОЛНОСТЬЮ ПРОПУСКАЕТСЯ             │
  │      oracle gates 12/12b/15/16 проходят (oracle подтверждён receipt)   │
  │    timeout 8s → return, oracle_logs_loop подберёт                      │
  │                                                                          │
  │  ── sentinel (если нет Phase 0/2 кандидатов) ─────────────────          │
  │    FIX-SENTINEL-RECEIPT (2026-06-10): keeper hash есть → receipt-путь   │
  │    (как Phase 2, без curr-4, ~1s быстрее); подтвердив round, sentinel   │
  │    сам стреляет по nearest c oracle_confirmed=True (BUG-6)              │
  │    SENTINEL_LAG audit (2026-06-11, P0-1/P0-2/P1-4):                     │
  │    • fallback-пендинг (shared forwarder, чужой фид) → sentinel НЕ       │
  │      спавнится (was: 1464 таймаута/сутки выбивали RPC-пул в cooldown)   │
  │    • бегущий getLogs-sentinel перечитывает keeper hash каждую итерацию  │
  │      → sentinel_upgrade на receipt-путь когда настоящий TX приходит     │
  │    • receipt-путь: TransactionNotFound = полл; транспортная ошибка      │
  │      (429/timeout) → cooldown + rotate (раньше глоталась, URL залипал)  │
  │    sentinel_persist: confirm N + near-liq <1.015 → поллит N+1 (getLogs, │
  │    апгрейд на receipt при новом hash). Cap: _SENTINEL_PERSIST_MAX=3     │
  │    SENTINEL_LAG алерт: порог 5000ms, persist-confirm'ы НЕ алертятся     │
  │    (их lag = межраундовый интервал by construction); деградация RPC —   │
  │    отдельный алерт READ_POOL_DEGRADED (доступно ≤1 URL пула)            │
  └──────────────────────────────────────────────────────────────────────────┘

  ┌─ (E) execution_worker ───────────────────────────────── ДОРМАНТ ─────────┐
  │  FAST_LANE_ENABLED=False → loop крутит sleep(0.05).                     │
  │  Мульти-EOA параллелизм реализован в sniper_loop (op1..4).              │
  └──────────────────────────────────────────────────────────────────────────┘

  ОТКЛЮЧЕНО (EXECUTION_PATHS_SIMPLIFIED=True):
    (B) main_loop_pre_event (scan_loop), (C) predictive_pre_event, (F) FAST_LANE
  ОТКЛЮЧЕНО 2026-06-10 (PRE_EVENT_FIRE_FAST_LANE=False — A/B):
    Phase 0 predictive early-fire дал 0/15 wins vs reactive 3/3 (oracle-race
    not_liquidatable) → reactive-only: Phase 2 receipt-confirm — основной путь
  ДОБАВЛЕНО 2026-06-10 (FIX-2.1):
    path_s — slow-sweeper: подтверждённый on-chain HF<1 (≥2 блока) → fire из
    _scan_loop (ценовой + targets-путь) в обход всех oracle-гейтов

═══════════════════════════════════════════════════════════════════════════════
BROADCAST PATH — _do_broadcast_aio()               Target: ~15ms
═══════════════════════════════════════════════════════════════════════════════

  aiohttp + asyncio.gather (first-success). _aio_loop в daemon-треде.
  _aio_http_sessions: pre-warmed ClientSession per URL (TCPConnector keepalive=90s).

  _do_broadcast_aio(raw_tx):
    asyncio.create_task(_send_http_aio(session, url)) × N HTTP
    asyncio.create_task(_send_gattaca_aio())           если profit ≥ $3 (включая pre_event!)
    asyncio.wait(FIRST_COMPLETED) → first hash → _drain_broadcast_tasks (FIX-1.10)

  FIX-1.10 «broadcast чёрная дыра» (2026-06-10): победитель НЕ отменяет остальные
    пути. До фикса Gattaca-ответ (~2.3ms) cancel'ил sequencer-task до завершения,
    а Kairos в standard mode молча дропал TX → 41% всех fires (222/544 на проливе
    06-05) испарялись, не доходя до sequencer. Теперь все HTTP-пути доводятся до
    конца в фоне (_BROADCAST_DRAIN_TIMEOUT_SEC); если ни один HTTP не подтвердил
    доставку → лог `[BROADCAST_DRAIN] ⚠ gattaca-only`.

  FIX-1.8 gas при подписи: get_fire_gas_price_wei() — base fee × GAS_FIRE_HEADROOM=1.30
    (gas poll 15s→5s). Только подпись TX — Arbitrum списывает фактический base fee,
    превышение бесплатно; оценка затрат не тронута. Применён в single-fire live sign,
    batch sign, presign (decision_worker). Лечит 23 отказа sequencer
    «max fee per gas less than block base fee» в пик 14:04–14:06 (stale presigned maxFee).

  ┌──────────────────────────────────────────┬──────────┬──────────────────────────────────────┐
  │ Канал                                    │ RTT Ohio │ Тип                                  │
  ├──────────────────────────────────────────┼──────────┼──────────────────────────────────────┤
  │ Kairos rpc.kairos-timeboost.xyz         │ 2.3ms    │ Express Lane [EL] ★★ PRIMARY          │
  │   profit ≥ GATTACA_MIN_PROFIT_USD=$3.0 — все fires включая pre_event (2026-06-04 fix)     │
  │   Ранее: skip pre_event → TX шёл только HTTP (T≈280ms) → конкурент Gattaca T≈5ms побеждал│
  │ arb1-sequencer.arbitrum.io/rpc           │ 3.7ms    │ HTTP [1] FALLBACK (276ms обработки)   │
  │ Alchemy B0XYM HTTP (из WSS_EXEC_FALLBACK)│ 37ms     │ HTTP [2] FALLBACK (276ms обработки)   │
  └──────────────────────────────────────────┴──────────┴──────────────────────────────────────┘

  Canary F (2026-06-03, Ohio): Gattaca p50=2.3ms, arb1-seq p50=277ms, Alchemy HTTP p50=276ms.
  _BROADCAST_COLLECT_TIMEOUT_SEC = 0.85s (было 2.05s когда WSS были активны).
  arb1-CDN убран: всегда "nonce too low" в parallel (sequencer первый, CDN отклоняет дубль).
  WSS убраны: Chainstack 153ms, Alchemy B0XYM 85ms warm — в 10–65x медленнее Gattaca 2.3ms.
    В parallel тянули total_ms до 686ms (свежее соединение каждый раз = connect overhead).

  Arbitrum sequencer FIFO — первый прибывший выигрывает.
  HTTP keepalive: _broadcast_keepalive_aio (async, 10s).
  _fire_async (Фаза 1): submit → daemon thread forensics.
  _fire_async_coro (Фаза 3): submit → asyncio.create_task(forensics) → return immediately.
  Kairos: pay-per-success (0.001 ETH = ~$2.30), in-contract ETH, priority ordering.
```

---

## 3. Pre-computation: breakdown → sniper

```
position_breakdown_worker._precompute_position(position, coll_symbol, borrower)
  │
  ├─ _est_hf = get_price(coll_symbol) / position.liq_price
  ├─ _simulate_profit(liq_pair)
  │    ├─ Balancer flash loan check → use_balancer_flash
  │    ├─ path_info = get_swap_path_info(coll, debt)
  │    ├─ pool depth check (primary): get_pool_tvl × 0.5 × depth_multiplier × 0.20
  │    ├─ alt fee tier fallback (если shallow + direct pool)
  │    ├─ Partial liquidation guard (если pool_too_shallow):
  │    │    _est_hf = estimated_hf or health_factor (FIX-5.2: decision-путь
  │    │      передаёт только health_factor; раньше дефолт 1.0 разрешал partial
  │    │      при HF<0.95 → Aave V3.3 обязательная 100% → revert)
  │    │    _est_hf ≥ 0.95 AND remaining_debt ≥ $1000 → partial allowed
  │    └─ pool_too_shallow → expected_profit = -999999
  │
  ├─ dtc_wei = debt_to_cover_usd / debt_price × 10^decimals
  ├─ mp_wei  = _mp_floor / debt_price × 10^decimals          (FIX-4.1, 2026-06-10)
  │    _mp_floor = max(GATTACA_MIN if _goes_gattaca else $0.5, profit × 0.10)
  │    _goes_gattaca = GATTACA_ENABLED and profit ≥ GATTACA_MIN_PROFIT_USD=$3
  │      (зеркало sniper_broadcast._include_gattaca; до фикса floor $1–3 для ВСЕХ
  │       TX давал детерминированный «FL: profit insufficient» на микро-ликвидациях)
  ├─ calldata = encode_liquidate(borrower, coll, debt, dtc_wei, swap_path, mp_wei)
  │
  ├─ position.pre_calldata      = calldata
  │  position.pre_profit        = expected_profit
  │  position.pre_computed_at   = time.time()
  │  position.pre_debt_price    = dtc_price
  │  position.pre_trigger_price = liq_price × (1 + PREDICTIVE_TRIGGER_BUFFER)
  │
  ├─ _try_presign(borrower, calldata, GAS_MULTIPLIER_ATTACK)
  └─ если partial_liq_marker=True: notify_update(coll_symbol)
```

---

## 4. Дерево вызовов FIRE → Sequencer

```
─── Путь (A): _scan_loop ──────────────────────────────────────────────────────

hot_main() → asyncio.gather(…, _scan_loop(), …)
  └─ _scan_loop(): await event / sleep
       └─ snapshot watchlist[asset]
            └─ await _try_execute_aio(borrower)
                 ├─ GATE CHAIN 0–16 (< 2ms, pure in-memory)
                 ├─ try_claim(borrower)
                 ├─ allocate_nonce(1)
                 └─ await _fire_async_coro(raw_tx, …)
                      ├─ run_coroutine_threadsafe(_do_broadcast_aio, _aio_loop)
                      └─ asyncio.create_task(_fire_forensics_coro)  ← non-blocking

─── Путь (A-BATCH): _scan_loop → batch path ───────────────────────────────────

hot_main() → _scan_loop() → snapshot watchlist[asset]
  └─ batch grouping: candidates с pre_use_balancer=True → dict[debt_symbol → list]
       └─ await _try_execute_batch_aio(group, coll_symbol, debt_symbol, ...)
            ├─ BATCH GATE CHAIN B-1..B-6 (< 2ms, pure in-memory)
            ├─ atomic try_claim × N
            ├─ allocate_nonce(1)
            └─ await _fire_batch_async_coro(raw_tx, claimed, ...)
                 ├─ run_coroutine_threadsafe(_do_broadcast_aio, _aio_loop)
                 └─ asyncio.create_task(_fire_batch_forensics_coro) ← non-blocking
                      (logs [BATCH_FIRE], submits receipt с PendingTx.batch_borrowers;
                       FIX-1.3: extras-claims живут до receipt — освобождает
                       receipt_collector._finalize_batch_extras на всех терминальных
                       путях; раннее clear_execution после broadcast удалено)
  └─ _batch_fired = {b for b, _, _ in group[:BATCH_MAX_SIZE]}
       → single-fire loop ПРОПУСКАЕТ этих заёмщиков в этом тике

─── Путь (D): _run_pre_event_fast_lane ────────────────────────────────────────

sequencer_feed_loop() → set_oracle_pending() + _set_keeper_hash(asset, tx_hash) → signal
  └─ _run_pre_event_fast_lane():
       await asyncio.to_thread(wait_for_oracle_event)

       ── Phase 0 (PRE_EVENT_FIRE_FAST_LANE=False — ⏸ 2026-06-10, справочно) ──
       For each candidate с oracle_pending_price / liq_price < 0.999:
         await _try_execute_aio(..., oracle_confirmed=False)
           GATE10a: PRE_EVENT_FIRE → bypass gates 12/12b/15/16
           → _fire_async_coro() → Gattaca EL → T=0ms (same block as oracle)

       ── Phase 1: pre-select phase1_candidates (~1ms) ────────────────────

       ── Phase 2: asyncio.create_task(_oracle_poll_and_fire(keeper_tx_hash)) ─
            PRIMARY: eth_getTransactionReceipt(hash) каждые 15ms
              → found → set_onchain_round_seen() → _try_execute_aio(oracle_confirmed=True)
              GATE10a ПРОПУСКАЕТСЯ (oracle_confirmed=True) → gates 12/12b pass
            FALLBACK: getLogs toBlock=curr-4
            → timeout 8s: return, oracle_logs_loop (250ms) подберёт

─── Путь (E): execution_worker ─────────────────────────── ДОРМАНТ ────────────

decision_worker → opportunity_queue → execution_worker (FAST_LANE_ENABLED=False)

─── Multi-agent re-attack (после успешной TX) ────────────────────────────────

_collect_receipt() → TX confirmed
  └─ _push_positions_queue([borrower], PRIORITY_HOT)
       └─ breakdown → свежий calldata + presign → notify_update(coll)
            → _try_execute_aio() → TX2 broadcast
```

---

## 5. Gate Chain — `_try_execute_aio()`

`_try_execute_aio()` вызывается из Пути A и D. Все гейты — in-memory, нет await.

```
═══════════════════════════════════════════════════════════════════════════════
GATE 0 — EXEC GUARDS                                              ~0ms
═══════════════════════════════════════════════════════════════════════════════

  ① is_executing(borrower) → SKIP "executing"

  ①b SWEEPER PRE-CHECK (FIX-2.1 slow-sweeper, 2026-06-10):
      _sweep_ok = _sweeper_confirmed(pos):
        SWEEPER_ENABLED AND pos.onchain_hf < 1.0
        AND age(onchain_hf_at) ≤ SWEEPER_HF_MAX_AGE_SEC=15s
        AND now − onchain_hf_sub1_since ≥ SWEEPER_MIN_SUB1_AGE_SEC=0.5s (≥2 блока)
      Источники onchain_hf (record_onchain_hf, position_cache): attack_refresh
      (getUserAccountData, цикл ≤10s), breakdown (+перенос sub1_since между
      объектами), _try_direct_hf_update, REVERT_STILL_LIQ re-verify (FIX-2.3).
      _sweep_ok=True → обход ВСЕХ oracle-гейтов (10/11/12/12b/13/15/16,
      corr ws/HTTP-confirm, debt-side margin, borderline) + inclusion<0 блока.
      Экономические гейты (profit/dust/pool/Balancer/Gate 9 stale liq_price)
      сохраняются. exec path = path_s, trigger_reason = onchain_sweep.
      Режим «добивания»: 73% рынка 06-05 взято конкурентами на Δ≥6 блоков;
      решает и слепоту LST-фидов без собственных AnswerUpdated (rETH 4.5 мин
      hf<1 без выстрела).

  ①c SAME-ASSET GATE (FIX-5.1, 2026-06-10): coll == debt
      (WETH/WETH, USDT/USDT, USDC/USDC — SAME_ASSET_SYMBOLS):
      HF пары price-инвариантен → liq_price/oracle-прокси невалидны.
      not _sweep_ok → SKIP "same_asset_needs_onchain" + add_target(ttl=30)
      (attack_refresh подсеет onchain_hf и разбудит). Fire ТОЛЬКО path_s.

  ② is_contract_revert_blocked(borrower):
      3 contract reverts / 30min → 30min block
      swap_oog → 24h block
      4 not_liquidatable / 60s → 5min block
      3 not_liquidatable / 24h → 6h block (zombie)
      2 not_liquidatable с inclusion<0 / 90s → 60s block (landing-too-early)
      DEEP_LIQ_OVERRIDE: при глубоком underwater + высокой прибыли — escape hatch
      inclusion<0 блок: bypass при oracle_confirmed ИЛИ _sweep_ok (FIX-2.1 —
        on-chain состояние подтверждено, «landing before oracle» неприменимо)
      FIX-2.3 REVERT_STILL_LIQ (receipt_collector): реверт not_liquidatable →
        _reverify_onchain_hf (одиночный getUserAccountData); HF<1 → 2s cooldown
        + HOT requeue + add_target(ttl=30) + seed onchain_hf (следующий выстрел
        идёт path_s), БЕЗ record_not_liquidatable_revert; кап 3 re-arm/60s.
        HF≥1 / RPC-fail → прежний blacklist-путь

  ③ _cooldowns[borrower] → per-borrower cooldown после revert:
      not_liquidatable normal: 10s | corr pair lag: 30s | force_fetch-recovery: 5s
      pool_no_liquidity: 120s

═══════════════════════════════════════════════════════════════════════════════
GATE 1 — AVAILABILITY (collateral-side liquidity)                 ~0ms
═══════════════════════════════════════════════════════════════════════════════

Источник: availability_cache ← aave_utilization_monitor (Multicall3 каждые 5s).

  expected_withdraw = debt_to_cover_USD × (1 + liq_bonus) / coll_price
  (availableLiquidity − reserved) < expected × SAFETY_MARGIN → SKIP "avail_insufficient"

  thin reserve assets (weETH/tBTC/rETH/rsETH/cbETH): margin × 10
  soft-reservation: reserve expected_withdraw на claim (TTL=AVAILABILITY_RESERVATION_TTL_SEC=8s)
  reactive block: _asset_pool_exhausted[asset] = 6h после pool_no_liquidity revert
  stale/missing cache + THIN: skip+requeue; deep (WETH/WBTC): fall-through

═══════════════════════════════════════════════════════════════════════════════
GATE 2 — POOL_PRE_FIRE depth check                                ~0ms
═══════════════════════════════════════════════════════════════════════════════

Положение: ПОСЛЕ gates 6/7 (stale/no precompute), использует _partial_fresh.

  Bypass window (full liq): 120s норм / 30s при cascade/aggression (FIX-A 2026-06-04)
  Partial liq: ВСЕГДА проверяется (игнорирует bypass)

  LST/correlated:  profit_simulator.fire_swap_capacity_usd(coll, debt)
                   — live Camelot+Fluid ёмкость
  plain deep:      swap_usd > get_pool_tvl(coll, debt) × 0.5 × 0.20
                   (FIX-C 2026-06-04: было × POOL_PRE_FIRE_FRACTION 0.15/0.05;
                    теперь зеркалит simulate_profit tvl×0.5×0.20=tvl×0.10)
                   + alt fee tier fallback если primary shallow (mirrors BOTTLENECK-POST-6)

  SKIP "pool_pre_fire" + HOT-requeue борровера

═══════════════════════════════════════════════════════════════════════════════
GATE 4 — SIZE FILTER                                              ~0ms
═══════════════════════════════════════════════════════════════════════════════

  debt < MIN_DEBT_USD=0.1    → SKIP "size"
  debt > SKIP_DEBT_USD=10M   → SKIP "size"
    Corr-pair exempt (flash loan ≤ MAX_DEBT_USD=$2M независимо от total_debt)

═══════════════════════════════════════════════════════════════════════════════
GATE 6 — STALE_PRECOMPUTE                             ~0ms / ~1ms inline
═══════════════════════════════════════════════════════════════════════════════

  BUG-GATE5-GATE6-ORDER (2026-06-05): Gate 6 теперь выполняется ДО Gate 5.
  До фикса: pre_profit=-999999 (pool_too_shallow) блокировал на Gate 5 даже после
  восстановления пула — Gate 6 inline refresh никогда не достигался.

  pre_computed_at > 0 && age > PRE_COMPUTE_TTL=180s:
    hf < HF_ATTACK_WINDOW=1.10 → inline _precompute_position(on_chain_hf=_gate67_onchain_hf()) + re-check profit/dust + _try_presign
      Inline profit re-check: после inline precompute повторно проверяем
        pre_profit < effective_min_profit → SKIP "stale_refresh_low_profit"
        и dust: pre_profit < gas_cost × 3.0 → SKIP "stale_refresh_dust"
      on_chain_hf=_gate67_onchain_hf() (FIX-4.4, 2026-06-10): pos.onchain_hf
        (свежесть ≤ SWEEPER_HF_MAX_AGE_SEC=15s) → _borderline_hf_cache (TTL 5s)
        → None + фоновый getUserAccountData при hf ∈ 0.95±0.02.
        CEX-прокси (hf = price/liq_price) больше НЕ передаётся как on_chain_hf —
        неверный 50%/100% close factor на границе 0.95 давал MustNotLeaveDust (C10)
    иначе / failed → SKIP "stale_precompute" + HOT urgent requeue
  HOT requeue при failed: hf < HF_ATTACK_WINDOW=1.10 (было < 1.005 — gap [1.005, 1.10))
  Presign ошибки: логируются через [SNIPER] GATE6_PRESIGN_ERR (throttled)

═══════════════════════════════════════════════════════════════════════════════
GATE 5 — PROFIT / DUST FILTER                                     ~0ms
═══════════════════════════════════════════════════════════════════════════════

  Выполняется ПОСЛЕ Gate 6. Для stale позиций profit re-check происходит внутри
  Gate 6 (inline precompute), Gate 5 проверяет оставшиеся (не-stale или Gate 6 прошёл).

  ① pre_profit < effective_min_profit → SKIP "low_profit"
     effective_min_profit = 0.0 (normal) / 2.0 (cascade, pressure ≥ $1M)

  ② DUST_FILTER: pre_profit (net, after FL fee+swap+slippage+gas) < gas_cost × DUST_FILTER_PROFIT_GAS_RATIO=3.0
     → SKIP "dust_unprofitable"
     Applies only when pre_computed_at > 0 (skips positions not yet precomputed — handled by GATE 7)

═══════════════════════════════════════════════════════════════════════════════
GATE 7 — NO_PRECOMPUTE recovery                                   ~9ms
═══════════════════════════════════════════════════════════════════════════════

  pre_computed_at == 0 + hf < HF_ATTACK_WINDOW=1.10 → inline precompute(on_chain_hf=_gate67_onchain_hf()) + presign
  pre_computed_at == 0 после inline → SKIP "no_precompute"

═══════════════════════════════════════════════════════════════════════════════
BALANCER DEPTH RE-CHECK (fire-time, 2026-06-03)                   ~0ms
═══════════════════════════════════════════════════════════════════════════════

Применяется: позиции с pos.pre_use_balancer=True (OP=15 liquidateManyBalancer).
Причина: precompute проверяет Balancer глубину один раз при breakdown. Во время
каскадов конкуренты дренируют Balancer между breakdown и fire → BAL#528 revert.
Этот чек повторяет has_sufficient(debt_symbol, pos.pre_dtc_usd, margin=0.90)
непосредственно перед fire на данных из balancer_depth cache (0ms, in-memory).

  pos.pre_use_balancer == True AND pos.pre_dtc_usd > 0:
    has_sufficient(debt_symbol, pre_dtc_usd, safety_margin=0.90) == False
      → SKIP "balancer_depth_insufficient" (fall back: следующий precompute выберет Aave FL)

Источник данных: balancer_depth cache ← aave_utilization_monitor (Multicall3 5s).
Поля Position: pre_use_balancer (bool), pre_dtc_usd (float) — установлены в breakdown.

═══════════════════════════════════════════════════════════════════════════════
BATCH GATE CHAIN — `_try_execute_batch_aio()`       (2026-06-09 Phase 1)
═══════════════════════════════════════════════════════════════════════════════

Вызывается из _scan_loop ДО single-fire loop. Одна группа = N кандидатов с одним
debt_symbol и pre_use_balancer=True. Один TX = liquidateManyBalancer(OP=15).
Constraint: все члены batch разделяют один debt_asset (Balancer FL ограничение).

  B-0  Входные условия (2026-06-10):
         same-asset пары (coll==debt) → return False (FIX-5.1)
         corr-пары: ОБЕ ноги HTTP-confirmed (ws_lead coll ≤ 0 И debt ≤ 0),
           иначе return False — у batch нет pre-event/sweeper исключений
           доктрины FIX-2.2; corr_ws_prefire_block + BUG-WETH-REVERSE parity
           (FIX-5.4, заменяет временный FIX-1.1 «corr → return False»)
         is_batch_pair_blocked(coll, debt) → return False (FIX-1.4 pair-guard:
           3 batch-реверта пары за 10 мин → batch-пауза пары 10 мин;
           single-fire для тех же позиций продолжает работать с полным gate chain)

  B-1  Фильтр precompute + Balancer FL:
         для каждого кандидата из группы (до BATCH_MAX_SIZE×2):
           pre_use_balancer=True, pre_dtc_wei>0, pre_swap_path≠None
           collateral_asset и debt_asset не None
           age(pre_computed_at) ≤ PRE_COMPUTE_TTL → valid
           age(liq_price_updated_at) ≤ LIQ_PRICE_MAX_AGE_SEC=120s (FIX-1.2:
             Gate 9 parity — stale-позиция из BUG-STALE-CAP сценария роняла
             бы весь batch TX по устаревшему liq_price)
         len(valid) ≥ BATCH_MIN_SIZE → продолжаем

  B-2  Trim до BATCH_MAX_SIZE:  valid = valid[:BATCH_MAX_SIZE]

  B-3  Gas cap trim:
         est_gas = 100_000 + len(valid) × 500_000  (поднято с 380k: weETH/LST large-amount V3 swaps cross many ticks)
         если est_gas > BATCH_GAS_LIMIT (4_000_000):
           n_fit = max(BATCH_MIN_SIZE, (BATCH_GAS_LIMIT − 100_000) // 500_000)
           valid = valid[:n_fit]
         if len(valid) < BATCH_MIN_SIZE → return False

  B-4  Balancer pool depth (trim loop):
         total_dtc_usd = Σ pos.pre_dtc_usd
         while len(valid) ≥ BATCH_MIN_SIZE:
           has_sufficient(debt_symbol, total_dtc_usd, margin=BALANCER_DEPTH_SAFETY_MARGIN=0.90) → break
           valid.pop() → пересчитать total_dtc_usd
         if len(valid) < BATCH_MIN_SIZE → return False

  B-5  Oracle depth guard:
         corr-пары (FIX-5.4): per-member _batch_corr_member_ok() — ratio-логика
           Gate 11 вместо USD-ratio (C1: USD-gate для corr = полный обход Gate 11,
           источник класса BUG-CROSS-LST):
           ① corr_ratio_liq > 0
           ② oracle ratio_hf < HF_EXECUTION_THRESHOLD=0.9997
           ③ вне borderline-band (ratio_hf ≥ CORR_BORDERLINE_RATIO_MIN=0.995 →
             дроп члена в single-fire — у batch нет async borderline-verify)
           ④ HTTP-confirmed ratio обеих ног < threshold (доктрина FIX-2.2)
           ⑤ on-chain ratio guard (stEthPerToken) + corr_usd_safety_guard 1.0005
             только forward-пары (FIX-4.7)
         не-corr (oracle_p = get_oracle_price(coll) или get_price(coll), > 0):
           oracle_confirmed=True  → valid = [(b,p) if oracle_p/p.liq_price < HF_EXECUTION_THRESHOLD=0.9997]
             (ранее gate пропускался целиком → borderline позиции входили в batch → revert)
           oracle_confirmed=False → valid = [(b,p) if oracle_p/p.liq_price < BATCH_ORACLE_DEPTH_THRESHOLD=0.980]
         if len(valid) < BATCH_MIN_SIZE → return False

  B-6  Atomic claim:
         for borrower, pos in valid: try_claim(borrower) → claimed
         if len(claimed) < BATCH_MIN_SIZE: clear_execution(cb) для всех → return False

  После claim:
    BUILD: encode_liquidate_many_balancer(borrowers, colls, debt_asset, dtc_list,
             swap_paths, total_min_profit_wei=Σ×max($1, profit×0.10), deadline=now+TX_DEADLINE_SEC)
             (поднято с 0.5→0.10: 50% gross превышал net profit для крупных позиций с slippage)
    SIGN:  live sign (нет presigned cache для batch TX)
    GAS:   100_000 + len(claimed) × 500_000 (≤ BATCH_GAS_LIMIT=4_000_000)
    NONCE: allocate_nonce(1) — PRIMARY shared nonce
    FIRE:  _fire_batch_async_coro → _do_broadcast_aio → Gattaca EL + HTTP fallbacks

  Post-fire claim lifecycle (FIX-1.3 + FIX-1.4, 2026-06-10):
    PendingTx.batch_borrowers = extras; claims живут до receipt.
    receipt_collector._finalize_batch_extras() на ВСЕХ терминальных путях:
      success      → cooldown + HOT requeue всем members (не стреляем в
                     собственноручно ликвидированные позиции до LiquidationCall-poll)
      revert       → 15s cooldown всем members + HOT requeue, БЕЗ NOT_LIQ_BLOCK /
                     contract_revert бана primary (вина в batch не атрибутируется);
                     record_batch_pair_revert → 3 за 10 мин → batch-пауза пары 10 мин
      timeout/fail → освобождение claims
    До фикса: extras освобождались сразу после broadcast (~0.85s) → двойной выстрел
    вторым nonce пока batch TX в полёте (C3), а вся вина batch-реверта падала на
    primary → серийный 6h-бан хороших позиций (C4).

  Log: [BATCH_FIRE] x{N} {coll}/{debt} nonce={n} profit=${total:.1f} EL={ms:.1f}ms
  path="batch_sniper_x{N}" для TG notification и DB attempt

═══════════════════════════════════════════════════════════════════════════════
GATE 8 — DRIFT GUARD (debt price drift)                           ~0ms
═══════════════════════════════════════════════════════════════════════════════

  abs(get_price(debt) - pos.pre_debt_price) / pos.pre_debt_price
    > effective_drift_max=0.02 → SKIP "price_drift"
      + HOT requeue (tier'd: HF<0.995→1s, HF<1.0→2s, else→5s)  [P1+P2 fix 2026-06-05]
  Cascade: effective_drift_max loosened до 0.05 через AggressionProfile (cascade_p>0.7)

  Exempt: stablecoins (USDC/USDT/DAI/GHO/FRAX/LUSD) — pre_debt_price=1.0 hardcoded
          в precompute; get_price() для стейблов ≈1.0 но формальное сравнение с 1.0
          даёт ложные блоки при GHO depeg. Calldata safe: over-repayment → Aave caps.
          [P5 fix 2026-06-05]
  Exempt: corr-pairs (ratio инвариантен к движению WETH/USD) — Gate 11 handles fire/no-fire.
          НО: anchor (WETH/WBTC) drift > 5% (_CORR_ANCHOR_DRIFT_REQUEUE) → HOT requeue
          (не блокирует, только обновляет precompute для свежих dtc_wei/mp_wei) [P4 fix 2026-06-05]

  get_price()==None при pre_debt_price>0: drift check bypassed + GATE8_NO_PRICE log  [P3 fix 2026-06-05]

═══════════════════════════════════════════════════════════════════════════════
GATE 9 — STALE_BLOCK (liq_price freshness)                        ~0ms
═══════════════════════════════════════════════════════════════════════════════

  safe_age(liq_price_updated_at, never=0.0) > LIQ_PRICE_MAX_AGE_SEC=120s → SKIP "stale_liq_price"
  never=0.0: ts=0 (позиция ещё без breakdown) → age=0 → гейт пропускает (gate 7 обработает).
  NTP backward step: safe_age clamped to 0 — не может дать ложный "свежий" возраст.

  Tier'd HOT requeue: HF<0.995 → 1s; HF<1.0 → 2s; HF<1.005 → 5s
  Emergency refresh: после _STALE_EMERGENCY_SEC=300s → _emergency_liq_refresh(background)
    Re-fire каждые _STALE_EMERGENCY_INTERVAL=120s пока stale.
    FIX-2026-06-05: oscillation guard — _stale_first_seen сбрасывается только если трекер
    моложе 60s; HF осцилляция вокруг 1.005 больше не сбрасывает долгосрочный счётчик.
  Exempt: corr-pairs (кроме borderline ratio_hf ∈ [0.997, 1.001))

  Два поля liq_price_* (разные роли):
    liq_price_updated_at   — "свежесть для gate 9" — ставят: breakdown, attack_refresh,
                             stable-debt touch (hf_worker). Gate 9 читает именно это.
    liq_price_breakdown_at — "последний реальный on-chain расчёт" — ставят: breakdown,
                             attack_refresh. НЕ ставит stable-debt touch. Используется
                             как guard (cap=300s) для stable-debt touch, чтобы touch
                             не длился вечно при устаревшем breakdown.

PRIMARY PREVENTION:
  1. Stable-debt touch (hf_worker, 0ms):
     if hf < 1.05 and debt ∈ STABLECOINS
            and safe_age(liq_price_breakdown_at) < STABLE_DEBT_TOUCH_MAX_AGE_SEC=300s:
         pos.liq_price_updated_at = now  ← только updated_at, не breakdown_at
     Защита: если liq_price_breakdown_at=0 (breakdown никогда не запускался) →
     safe_age(0.0, never=inf)=inf → inf < 300 = False → touch не срабатывает.

  2. attack_window_refresh_worker (event-driven, <300ms):
     Обновляет liq_price через getUserAccountData для всех HF<1.30 позиций.
     cap=60 per sweep (2026-06-05: 40→60 — логи показывали 40/40 cap saturation).
     Ставит оба поля: liq_price_updated_at И liq_price_breakdown_at.
     max liq_price_age ≈ 10s << 120s STALE_BLOCK

  3. _try_direct_hf_update (emergency path, bypass queue):
     FIX-2026-06-05: eff_lt fallback исправлен — было _pos.liq_threshold (AttributeError,
     Position не имеет этого поля) → теперь config.COLLATERAL_WHITELIST lookup, default=0.825.
     Логирует реальное исключение через except Exception as _e: print(...).

═══════════════════════════════════════════════════════════════════════════════
GATE 10 — ORACLE GATE debt-side                                   ~0ms
═══════════════════════════════════════════════════════════════════════════════

Применяется: только non-стейблкоин долг (WETH, WBTC).

  oracle_debt_p / pos.debt_liq_price < _gate_margin → SKIP "oracle_not_ready"

  _gate_margin (dynamic по ws_lead):
    ws_lead ≤  100ms → 1.0015 (tight)
    ws_lead ≤  400ms → 1.002
    ws_lead ≤  800ms → 1.004
    ws_lead >  800ms → 1.008 (loose)

  Debt WS-ahead race guard (2026-06-05, аналог gate 12b для rising-debt side):
    oracle_confirmed=False:
      _last_http_confirmed_price[debt] < debt_liq_price × _gate_margin
      → SKIP "oracle_debt_unconfirmed" + sniper_targets(ttl=60)
    FIX-2.2 (2026-06-10): позитивное подтверждение — confirmed-цена должна быть
      ВЫШЕ debt_liq × margin; незасеянная (0.0) теперь тоже блокирует
      (до фикса negative-only условие пропускало WS/CEX-wake без HTTP-подтверждения).
    Исключения: _pre_event_fire / oracle_confirmed / _sweep_ok.
    Логика: WS опережает on-chain confirmation ≤250ms; если Aave ещё на round N → revert.

  FIX-SVR-APPLY debt-side зеркало (2026-06-12): debt ∈ DUAL_AGGREGATOR_ASSETS
    (WETH/WBTC/LINK/ARB/AAVE) → требуется ПРИМЕНЁННАЯ цена долга:
    _get_applied_price(debt) is None → SKIP "svr_applied_unknown" (+async fetch, ttl=10)
    applied < debt_liq_price × _gate_margin → SKIP "svr_price_not_applied" (ttl=15)

═══════════════════════════════════════════════════════════════════════════════
GATE 11 — ORACLE GATE corr-pair (ratio-first)                     ~0ms
═══════════════════════════════════════════════════════════════════════════════

Применяется: correlated debt pairs (forward + reverse + cross-LST ориентации):
  forward:    wstETH/WETH, rETH/WETH, weETH/WETH, tBTC/WBTC
  reverse:    WETH/wstETH, WETH/weETH, WETH/rETH, WBTC/tBTC
  cross-LST:  weETH/wstETH, rETH/wstETH, weETH/rETH, rETH/weETH (2026-06-09 BUG-CROSS-LST)
              Обе ноги track WETH → USD HF ложно флипает при движении WETH/USD.
              anchor = WETH для всех LST cross-pairs (из DEBT_SIDE_ANCHORS). Aave FL 0.09%.

  corr_ratio_hf = (oracle_coll / oracle_anchor) / pos.corr_ratio_liq
  anchor = debt_symbol

  corr_ratio_hf ≥ 1.0 → SKIP "corr_ratio_gate" + presign refresh

  corr_ratio_hf < 1.0 — кандидат на fire:
    ① USD safety guard: oracle_coll / liq_price ≥ 1.0005 → SKIP
       FIX-4.7 (2026-06-10): применяется ТОЛЬКО к forward-парам
       (debt_symbol ∈ {WETH, WBTC}); reverse и cross-LST — ratio-driven,
       USD-логика для них невалидна (709 ложных блоков за 06-05)
    ② BORDERLINE ON-CHAIN VERIFY (если corr_ratio_hf ∈ [0.995, 1.0) + profit ≥ $5):
         getUserAccountData → HF<1.0 → fire; HF≥1.0 → SKIP; нет кэша → SKIP + background check
       FIX-BORDERLINE-FALLBACK (2026-06-12): подавляется только АВТОРИТЕТНЫМ пендингом
         (_authoritative_pending = is_oracle_pending AND NOT is_oracle_pending_fallback);
         fallback-пендинг от чужого фида (shared forwarder, P1-4) больше не отключает
         проверку (инцидент 0x4B98 20:41 06-11: $21k фантом, 2 ревёрта).
       (устаревшее «LST corr symbols exempt» удалено — _LST_CORR_SYMBOLS мёртвая константа)
    ③ ON-CHAIN RATIO CHECK (!pre_event_fire):
         FIX-CRL-DIVERGE (2026-06-12): перед проверкой corr_ratio_liq сверяется с
         инвариантом R_onchain/HF_onchain (pos.onchain_hf fresh <30s); расхождение
         >0.1% → самокоррекция pos.corr_ratio_liq (лог CRL_DIVERGE). Закрывает
         самоссылочность: заражённый stale-ценами crl (breakdown/fallback liq/anchor)
         нейтрализовал guard (инцидент 0x4B98: crl=1.097229 против честного 1.094577).
         _get_onchain_ratio(coll) / corr_ratio_liq ≥ 1.0
         AND (ws_lead is None OR ws_lead > 100ms) → SKIP "corr_onchain_not_liq"
         Логика: WS опередил on-chain keeper TX → oracle ratio не committed
    ④ corr_http_not_confirmed (FIX-2.2, позитивное подтверждение): HTTP-confirmed
         ratio обеих ног должен быть НИЖЕ liq × thr; незасеянная цена (0.0)
         блокирует. Phase 0 detection перенесена ПЕРЕД confirm-гейтом.
         Исключения: _pre_event_fire / oracle_confirmed / _sweep_ok
    ⑤ corr_debt_ws_unconfirmed (FIX-4.5): при oracle_confirmed debt-нога с
         ws_lead > 0 блокирует — зеркало coll-ноги (BUG-WETH-REVERSE parity, R3)

═══════════════════════════════════════════════════════════════════════════════
GATE 12 — ORACLE GATE USD (collateral-side)                       ~0ms
═══════════════════════════════════════════════════════════════════════════════

  oracle_p / pos.liq_price ≥ HF_EXECUTION_THRESHOLD=0.9997 → BLOCKED

  HF_EXECUTION_THRESHOLD=0.9997 (2026-06-09: 0.9995→0.9997 — шире quick-fire
  зона, меньше пропусков при ws_lead>0): margin покрывает ошибку liq_price
  approximation (~0.01–0.1%) на лезвии.

  FIX-GATE12-DUAL-BYPASS (2026-06-24): до блокировки для DUAL_AGGREGATOR_ASSETS
  проверяем applied-store (svr_applied_price). Сценарий: oracle_price_cache = раунд
  N+1 (отскочил ВЫШЕ liq_price), AaveOracle ещё читает раунд N (ниже liq_price) →
  Gate 12 блокировал, Gate 12s никогда не достигался. Кейс: WBTC 17:49 UTC 24-06-2026
  (round 123012 applied=$59039 < liq, round 123013 oracle=$59158 > liq — тот же блок;
  конкурент взял в apply-блоке, Gate 12 заблокировал по раунду N+1).
  Если applied/liq < HF_EXECUTION_THRESHOLD → bypass Gate 12, Gate 12s авторитетно.

  BUG-BORDERLINE-CONFIRMED (2026-06-05): ws_lead=0 bypass.
  ws_lead ≤ 0 → oracle HTTP confirmed → oracle_p = latestAnswer() = то что Aave читает →
    borderline check избыточен → PASS немедленно (0ms overhead).

  Borderline zone [0.9997, 1.005] + profit ≥ $5 + !_authoritative_pending + ws_lead > 0
  (FIX-BORDERLINE-FALLBACK 2026-06-12: fallback-пендинг не подавляет):
    → background getUserAccountData (cache TTL=5s)
    → on-chain HF < 1.0:
        BUG-BORDERLINE-WAKE (2026-06-05): notify_update(coll_symbol) вызывается из
        background thread → threading.Event → scan_loop просыпается за 5–10ms
        (Ohio RPC RTT 2ms, timeout=0.5s). До фикса: ждали следующего oracle update
        или SNIPER_POLL_MS=2000ms — конкурент выигрывал за это время.
        cache hit < 1.0 → clears cache → PASS
    → on-chain HF ≥ 1.0 → SKIP "oracle_not_ready"
  Hard block (ratio ≥ 1.005 или profit < $5): SKIP "oracle_not_ready"

  hf≥1.0 verify (oracle_ratio < 0.9997 но scan hf≥1.0 — цена успела восстановиться):
    profit < $5 → SKIP "hf_ge_1_skip"
    profit ≥ $5 → on-chain verify (reuse _borderline_hf_cache, same notify_update wake)

═══════════════════════════════════════════════════════════════════════════════
GATE 12s — SVR APPLIED PRICE (DualAggregator)        FIX-SVR-APPLY 2026-06-12
═══════════════════════════════════════════════════════════════════════════════

Применяется: non-debt-side, coll ∈ DUAL_AGGREGATOR_ASSETS = {WETH, WBTC, LINK,
ARB, AAVE} (аудит typeAndVersion() 2026-06-12; ratio-фиды LST / tBTC / GMX —
обычные OCR2). Выполняется ПЕРЕД Gate 12b. corr-пары не затронуты (_oracle_p=None
в corr-ветке; WETH-лаг ratio-нейтрален). _sweep_ok — обходит (как все oracle-гейты).
ПРЕ-ЕВЕНТ НЕ исключён намеренно: для Dual fire в pending-окно корректен только
когда ПРЕДЫДУЩАЯ применённая цена уже ниже liq (каскад дошёл).

  Открытие (форензика 0x4B98 06-11): DualAggregator применяет цену в AaveOracle
  на 2–31s+ ПОЗЖЕ AnswerUpdated (round 161542: event block 472492530, apply
  472492653, лаг 123 блока ≈31s; соседние ~2s и ~100s). «Подтверждённый раунд»
  (round_seen / sentinel / inclusion) ≠ «Aave видит цену».

  _get_applied_price(coll) — AaveOracle.getAssetPrice (то, что Aave читает при
  liquidationCall, включая адаптеры и SVR-задержку). Кэш per-asset, TTL=1.0s,
  async-fetch (паттерн borderline, requests timeout 0.5s, RPC_NATIVE).
  При СМЕНЕ applied-значения → notify_update(asset): scan_loop просыпается
  в момент ПРИМЕНЕНИЯ цены — стреляем в apply-блок, не в событие.

  applied is None      → SKIP "svr_applied_unknown"   + add_target(ttl=10) + fetch
  applied/liq ≥ 0.9997 → SKIP "svr_price_not_applied" + add_target(ttl=15) + fetch

  Механика ВСКРЫТА (2026-06-12, `2026-06-12_SVR_DUAL_AGGREGATOR_MECHANICS.md`):
  задержка — в view-логике DualAggregator для msg.sender == Aave-прокси (bd41 =
  i_secondaryProxy): primary-раунд виден Aave через cutoffTime=30s (owner менял
  10s→30s — слушать CutoffTimeSet). Apply-транзакции НЕ существует; apply-момент
  ДЕТЕРМИНИРОВАН: первый блок с ts > event_ts+30 (подтверждено на 3 раундах
  до секунды). Досрочный unlock (9% раундов, +1-3s) = SVR transmitSecondary через
  Atlas (0x8ad1aE9D, selector 4317ca01) → event SecondaryRoundIdUpdated
  (topic 0x8d530b9d).
  ⚠ ОПРОВЕРГНУТО (2026-06-16, форензика дашборда): солверы ДА бандлят ликвидации.
  Прежний вывод «0 LiquidationCall за 6.25h» был артефактом узкого окна. По БД
  дашборда: 693 ликв / 30 акторов идут через Atlas EntryPoint (entry_point=
  0x8ad1aE9D ИЛИ selector 4317ca01) — атомарный transmitSecondary+liquidate;
  цена «применяется» внутри их же tx. Кейсы 0xd176…04f5 (WETH, block 473950089,
  конкурент 0xd12810b1) и WBTC 0xCc01…8ab7 — Gate 12s заблокировал верно,
  reactive-пайплайн структурно не опережает атомарный OEV-бандл. Это отдельный
  сегмент (~7% досрочных unlock); решается только участием в Atlas-аукционе.
  Дашборд метит их is_atlas/atlas_actors и выносит из «конкурентов».
  Прямые чтения агрегатора (наши getLogs/receipt/latestRoundData) видят свежий
  раунд СРАЗУ — потому «подтверждённые» цены врали относительно Aave.
  TODO (predictive apply-fire): стрелять присайном точно в apply-блок по формуле
  + WS-подписка на SecondaryRoundIdUpdated + детект Atlas metacall в feed.
  → детект metacall в feed: J2 (30.09, `ARB_SVR_UNLOCK_FROM_FEED`, services/sequencer_feed →
    svr_apply_scheduler.note_feed_metacall), см. v4/docs/2026-09-29_V3_ARBITRUM_REVIEW_ROUND4.md §4.3.1.

═══════════════════════════════════════════════════════════════════════════════
GATE 12b — ORACLE_PRICE_UNCONFIRMED (ws_lead race)                ~0ms
═══════════════════════════════════════════════════════════════════════════════

Применяется: non-debt-side, после gate 12.

  FIX-2.2 (2026-06-10) — инверсия в ПОЗИТИВНОЕ подтверждение («доктрина
  подтверждённого выстрела»): confirmed-цена должна быть НИЖЕ liq × thr.

  _last_confirmed_p / liq_price ≥ HF_EXECUTION_THRESHOLD=0.9997
  ИЛИ _last_confirmed_p не засеяна (0.0)
  → SKIP "oracle_price_unconfirmed" + sniper_targets(ttl=60)
    + фоновый borderline-чек (будит scan_loop через notify_update при HF<1)

  До фикса гейт блокировал только при confirmed > oracle_p (negative-only) —
  CEX/WS-wake без HTTP-подтверждения проходил → 187/217 on-chain ревертов 06-05
  с inclusion<0 (медиана −403ms). Исключения из доктрины: _pre_event_fire /
  oracle_confirmed / _sweep_ok. Phase 0 detection перенесена ПЕРЕД
  confirm-гейтами в обеих ветках (non-corr и corr) — pre-event путь жив.

  БЕЗ обхода: ждём ≤250ms пока oracle_tx_worker HTTP-подтвердит новый round
    → notify_update(asset) → ws_lead=0 → Gate 12 ws_lead bypass → PASS.

  BUG-GATE12B-BORDERLINE-BYPASS (2026-06-05): если borderline_hf_cache[borrower]
  содержит hf < 1.0 возрастом < 1s (свежее getUserAccountData "latest") →
  getUserAccountData уже подтвердил on-chain ликвидабельность → Gate 12b PASS.
  Итог: при ws_lead > 0 (WS опережает HTTP) latency снижена с 250ms до ~10ms.

Источник: price_cache._last_http_confirmed_price[asset]
  — обновляется всеми HTTP-confirmed путями
  — инициализируется при старте oracle_tx_worker через latestRoundData()

  Логика: WS доставил round N+1 (~0ms после HTTP confirm round N) → oracle_price_cache
  обновился, но round N+1 ещё не подтверждён HTTP path → Chainlink AnswerUpdated
  WS fires когда TX уже замайнена → latestAnswer() актуален. Gate 12b защищает
  от edge-cases где WS может опередить on-chain (в т.ч. node reorg/fork).

═══════════════════════════════════════════════════════════════════════════════
GATE 13 — DEBT ORACLE STALE                                       ~0ms
═══════════════════════════════════════════════════════════════════════════════

  !is_debt_side AND !_is_corr AND pos.debt_price_at_breakdown > 0:
    abs(current_debt_oracle - debt_price_at_breakdown) / debt_price_at_breakdown
      > 0.001 (0.1%)
      → FIX-4.6 (2026-06-10): inline _precompute_position (паттерн Gate 6,
        с _gate67_onchain_hf) + сброс pos.debt_price_at_breakdown на текущую
        цену → fall through со свежими dtc_wei/mp_wei.
        На проливе WETH-долг дрейфует на 0.1% за секунды — старый skip держал
        все пары с WETH-долгом в вечном requeue-цикле.
      → при неудаче пересчёта (fallback): SKIP "debt_oracle_stale_liq" + HOT requeue

  Exempt: corr-pairs (USD-движение anchor-leg иррелевантно для ratio-gate).

═══════════════════════════════════════════════════════════════════════════════
GATE 10a — PRE_EVENT_FIRE (collateral) — Phase 0                  ~0ms
═══════════════════════════════════════════════════════════════════════════════

⏸ С 2026-06-10: PRE_EVENT_FIRE_FAST_LANE=False (A/B: predictive early-fire
0/15 wins vs reactive 3/3 — oracle-race not_liquidatable). Gate спит;
описание сохранено на случай реактивации. Backoff: _N_BAD 1→3 (FIX-2.4).
Вход (при включённом флаге): is_oracle_pending(coll_symbol) AND NOT oracle_confirmed.
  oracle_confirmed=True → gate полностью пропускается (вызов из Phase 2).

Условия для PRE_EVENT_FIRE:
  ① oracle_pending_price / liq_price < PRE_EVENT_FIRE_DEPTH_GUARD=0.999
       (flat guard из config, 2026-06-04: поднят с 0.995 после cascade-анализа.
        attack_refresh liq_price даёт ratio≈0.9987 при первом Chainlink-тике — 
        старый floor 0.995 блокировал, новый 0.999 пропускает.
        Убраны возрастные тиры 0.997/0.998/0.999 — были нелогичны при floor=0.999)
       oracle_pending_price=None → depth guard fail → skip (Phase 2 handles)
  ② cex_price / liq_price < HF_EXECUTION_THRESHOLD
  ③ presigned_tx_cache.has_any(borrower)
  ④ NOT oracle_going_up (oracle_pending_price < liq_price? = price dropping ✓)
  ⑤ NOT pre_event_disabled / NOT pre_event_borrower_blocked

→ _pre_event_fire = True → bypass GATES 12 / 12b / 15 / 16
→ fires at T=0ms via Gattaca EL → lands in block N (same as oracle TX)

Depth guard failures → SKIP "pre_event_depth_guard" (NOT return False —
  Phase 2 oracle_poll_and_fire handles borderline cases via receipt).
oracle_going_up → SKIP "pre_event_oracle_up" + return False.
pre_event_blocked → SKIP "pre_event_backoff" + return False.

═══════════════════════════════════════════════════════════════════════════════
GATE 14 — PRE_EVENT_FIRE (legacy path)                           DISABLED
═══════════════════════════════════════════════════════════════════════════════

EXECUTION_PATHS_SIMPLIFIED=True → legacy main-loop path B не используется.
Заменён: Phase 0 в _run_pre_event_fast_lane (см. GATE10a выше).

═══════════════════════════════════════════════════════════════════════════════
GATE 15 — ORACLE_FRESH_BLOCK                                      ~0ms
═══════════════════════════════════════════════════════════════════════════════

  time.time() - t_oracle_updated < _ORACLE_FRESH_MS=500ms
  → SKIP "oracle_fresh_block" (WS опередил keeper TX включение в блок)

  Bypass: is_oracle_pending() = True / ws_lead < 100ms

═══════════════════════════════════════════════════════════════════════════════
GATE 16 — SNIPER_GATE (ws_lead final check)                       ~0ms
═══════════════════════════════════════════════════════════════════════════════

  ws_lead = max(0, (t_oracle_updated - t_onchain_round_seen) × 1000) [мс]
  t_onchain_round_seen — ТОЛЬКО HTTP-confirmed пути (oracle_tx_worker, oracle_logs_loop,
                         _oracle_poll_and_fire/sentinel, force_fetch).
                         WS-arrival НЕ ставит.

  ws_lead > WS_LEAD_HARD_BLOCK_MS=1000ms → HARD BLOCK
  ws_lead ∈ (500, 1000] + is_oracle_pending → SKIP "oracle_ws_lead_pending"
  ws_lead ≤ 500ms → PASS

═══════════════════════════════════════════════════════════════════════════════
POST-GATE: CLAIM + NONCE + TX                                      <1ms
═══════════════════════════════════════════════════════════════════════════════

  try_claim(borrower) — atomic Lock; evict_stale_claims каждые 30s (90s TTL)

  allocate_nonce(1) — PRIMARY shared nonce
  Мульти-EOA round-robin (op1..4): fires #2..N раскладываются по операторам,
    у каждого независимая nonce-цепочка (allocate_nonce_for(operator))

  TX selection:
    1. presigned_tx_cache.get(borrower, nonce, gas_wei)
         TTL=25s, gas drift ≤ 10% → 0ms (ECDSA уже выполнен)
    2. live sign от pos.pre_calldata + текущий gas (~8ms ECDSA)
    3. pre_calldata == None → SKIP "no_calldata"

  SNIPER_DRY_RUN=True → print + return True (не отправляет TX)

═══════════════════════════════════════════════════════════════════════════════
GATE CHAIN SUMMARY
═══════════════════════════════════════════════════════════════════════════════

  ├─[0] EXEC GUARDS        → executing / revert_blocked / cooldown
  │       ①b _sweep_ok (FIX-2.1): on-chain HF<1 (≥2 блока) → path_s, обход
  │          гейтов 10/11/12/12b/13/15/16 + incl-блока; экономические сохранены
  │       ①c same-asset (FIX-5.1): not _sweep_ok → same_asset_needs_onchain
  │       FIX-2.3: not_liq реверт при re-verify HF<1 → re-fire, не NOT_LIQ_BLOCK
  ├─[1] AVAILABILITY       → avail_insufficient (GATE_ENABLED=True)
  ├─[2] POOL_PRE_FIRE      → pool_pre_fire (после gates 6/7)
  ├─[4] SIZE               → size
  ├─[6] STALE_PRECOMPUTE   → stale_precompute / stale_refresh_low_profit [2026-06-05: до Gate 5!]
  │       inline precompute + notify_update если pool восстановился → fall through
  ├─[5] PROFIT/DUST        → low_profit / dust_unprofitable [выполняется ПОСЛЕ Gate 6]
  ├─[7] NO_PRECOMPUTE      → inline precompute → fall through / no_precompute
  ├─[BAL] BALANCER DEPTH   → balancer_depth_insufficient [только pre_use_balancer=True; 2026-06-03]
  │
  │ ══ BATCH PATH: _try_execute_batch_aio (2026-06-09, ДО single-fire loop) ═══
  ├─[B-0] BATCH ENTRY       → same-asset запрещён (FIX-5.1); corr: обе ноги
  │                            ws_lead≤0 (FIX-5.4); is_batch_pair_blocked (FIX-1.4)
  ├─[B-1] BATCH B-FL FILTER → precompute+Balancer FL + liq_price freshness ≤120s (FIX-1.2)
  ├─[B-2] BATCH TRIM        → [:BATCH_MAX_SIZE]
  ├─[B-3] BATCH GAS CAP     → trim to fit BATCH_GAS_LIMIT=4_000_000 (500k/pos)
  ├─[B-4] BATCH DEPTH       → Balancer pool depth (trim loop, margin=0.90)
  ├─[B-5] BATCH ORACLE DEPTH→ corr: _batch_corr_member_ok per-member (FIX-5.4);
  │                            non-corr: confirmed HF_EXEC_THR=0.9997 / unconfirmed 0.980
  ├─[B-6] BATCH CLAIM       → atomic try_claim × N → fire liquidateManyBalancer
  │        post-fire: extras-claims до receipt (FIX-1.3); revert → 15s cooldown
  │        всем + pair-guard, без бана primary (FIX-1.4)
  │ ═════════════════════════════════════════════════════════════════════════════
  │
  ├─[8] DRIFT GUARD        → price_drift [exempt: corr-pairs]
  ├─[9] STALE_BLOCK        → stale_liq_price [exempt: corr; prevented: touch + attack_refresh]
  ├─[10a] PRE_EVENT_FIRE   → ⏸ PRE_EVENT_FIRE_FAST_LANE=False (2026-06-10, A/B)
  │        (при включении: fires at T=0ms, bypass 12/12b/15/16; backoff _N_BAD=3)
  ├─[10] ORACLE GATE debt  → oracle_not_ready / oracle_debt_unconfirmed
  │        [только non-stable debt; FIX-2.2: позитивное HTTP-подтверждение]
  ├─[11] ORACLE GATE corr  → corr_ratio_gate / corr_onchain_not_liq /
  │        corr_http_not_confirmed (FIX-2.2) / corr_debt_ws_unconfirmed (FIX-4.5)
  │        corr_usd_safety_guard только forward (FIX-4.7) [только corr-pairs]
  ├─[12] ORACLE GATE USD   → oracle_not_ready / borderline getUserAccountData
  ├─[12s] SVR APPLIED      → svr_applied_unknown / svr_price_not_applied
  │        Dual-фиды (WETH/WBTC/LINK/ARB/AAVE): fire только по ПРИМЕНЁННОЙ
  │        AaveOracle-цене (apply-lag 2-31s+ после AnswerUpdated) [2026-06-12]
  │        ws_lead=0: bypass borderline check (confirmed price) [2026-06-05]
  │        notify_update при hf<1.0: scan_loop wakes в 5–10ms [2026-06-05]
  ├─[12b] ORACLE_PRICE_UNCONFIRMED → oracle_price_unconfirmed
  │        FIX-2.2: позитивное подтверждение (confirmed < liq×thr; 0.0 блокирует)
  │        bypass если borderline_cache[borrower] hf<1.0, age<1s [2026-06-05]
  ├─[13] DEBT ORACLE STALE → inline recompute → fall through (FIX-4.6);
  │        fallback: debt_oracle_stale_liq [exempt: corr]
  ├─[14] PRE_EVENT_FIRE    → DISABLED (legacy main-loop path; заменён GATE10a Phase 0)
  ├─[15] ORACLE_FRESH_BLOCK → oracle_fresh_block [bypass: pending/ws_lead<100ms]
  ├─[16] SNIPER_GATE       → ws_lead > 1000ms HARD BLOCK
  ├─ try_claim → allocate_nonce → presign/sign → _fire_async_coro
```

---

## 6. RPC-топология

### 6.1 COLD PATH

| Воркер | RPC pool | Primary endpoint | Latency |
|--------|----------|-----------------|---------|
| `borrow_scanner` | Alchemy WSS | `zRhYf` | 50ms event |
| `hf_batch_worker` | `rpc_cold_pool` (3 req/s) | arb1 CDN | 200–800ms multicall |
| `position_breakdown_worker` × 4 | HOT: warm pool / non-HOT: aggregate3 | arb1 CDN → Ankr → Infura → Nodereal | 100–400ms |
| `position_refresh_worker` | `rpc_cold_pool` | arb1 CDN | 30s/90s/1800s/7200s |
| `attack_window_refresh_worker` | keep-alive HTTP arb1 CDN (~50ms); fallback: publicnode | `RPC_NATIVE` → `RPC_WARM` | <300ms (15-batch) |

Cold pool chain: arb1 → Pocket → publicnode → 1rpc → Ankr → QuickNode → Infura → Nodereal.

```
price_worker / cex_price_worker
  → notify_update(asset)
       ├── channel 1: _price_event.set()          → sniper hot path
       └── channel 2: _attack_refresh_event.set() → attack_window_refresh_worker
```

### 6.2 WARM PATH

| Канал | Endpoint | Latency |
|-------|----------|---------|
| Chainlink AnswerUpdated WS | `zRhYf` persistent WSS | 50–100ms (НЕ on-chain confirm) |
| CEX price | Binance aggTrade WSS | 10–30ms |
| Sequencer feed A+B | `wss://arb1.arbitrum.io/feed` FREE | ~250ms раньше inclusion |
| oracle_tx_worker poll | arb1 CDN (rpc_logs_pool HIGH) | **250ms** granularity, **toBlock=current_block-4** |

### 6.3 HOT PATH

**Loop 1 (hot_main)** — gate chain < 2ms. `_try_execute_aio()`: pure in-memory.
**Loop 2 (_aio_loop)** — broadcast: aiohttp sessions, send p50 ~15ms.
Phase 2: `_oracle_poll_and_fire` (asyncio.create_task в hot_main loop), getLogs toBlock=curr-4 каждые 15ms.
FIX-READ-RPC-ROTATE / FIX-READ-W3-SHARED (2026-06-10): sentinel/Phase-2 poll —
пул RPC с ротацией вместо одиночного arb1 + общий кэш тёплых AsyncWeb3
(лечит ложные slow/SENTINEL_LAG); oracle_logs_loop — пул 7 провайдеров,
Lava в PRIMARY; `_READ_ROTATE_SLOW_MS` 1000→2500 (slow-метрика ловила наш GIL,
а не RPC). Детали: `docs/RPC_MAP.md`.

### 6.4 BROADCAST

| Канал | URL | RTT Ohio | Роль |
|-------|-----|----------|------|
| Kairos EL | `rpc.kairos-timeboost.xyz` | **2.3ms** | Express Lane [EL] ★★ PRIMARY (profit ≥ $3, все fires включая pre_event — 2026-06-04) |
| arb1-sequencer | `arb1-sequencer.arbitrum.io/rpc` | 3.7ms | HTTP [1] FALLBACK (276ms RPC обработки) |
| Alchemy B0XYM HTTP | `arb-mainnet.g.alchemy.com/v2/B0XYM` (из WSS_EXEC_FALLBACK key) | 37ms | HTTP [2] FALLBACK |
| ~~arb1 CDN~~ | ~~`arb1.arbitrum.io/rpc`~~ | — | **убран** Canary F: "nonce too low" в parallel |
| ~~Chainstack WSS~~ | ~~`WSS_EXEC`~~ | — | **убран** Canary F: 153ms warm, медленнее Gattaca в 65x |
| ~~Alchemy B0XYM WSS~~ | ~~`WSS_EXEC_FALLBACK`~~ | — | **убран** Canary F: 85ms warm, медленнее в 37x |

FIX-1.10 (2026-06-10): победивший канал больше НЕ отменяет остальные — все HTTP-пути
доводятся до конца (`_drain_broadcast_tasks`); gattaca-only доставка логируется.
FIX-1.6: receipt_collector переведён с публичного `arb1.arbitrum.io/rpc` (11,409×429
за сутки 06-05, бот слеп к своим TX) на `RPC_RECEIPT` (env `ARB_RPC_RECEIPT`, Alchemy)
с fallback на NATIVE.

---

## 7. Latency profile

> ⏸ 2026-06-10: Phase 0 отключён (`PRE_EVENT_FIRE_FAST_LANE=False`, A/B 0/15 vs 3/3).
> Профиль Phase 0 ниже сохранён справочно; рабочий путь — Phase 2 (receipt-confirm).

```
T = 0ms     Chainlink keeper TX → Arbitrum sequencer (feed)
T ≈ 0ms     sequencer_feed_loop():
              → set_oracle_pending(asset)
              → _set_keeper_hash(asset, keccak256(raw_tx_bytes))
              → set_oracle_pending_price(asset, decoded_price)  ← из transmit() calldata
              → notify_oracle_event(asset)

T ≈ 1ms     _run_pre_event_fast_lane() просыпается

            ┌─ Phase 0 (PRE_EVENT_FIRE_FAST_LANE) ──────────────────────────┐
T ≈ 1ms     │ Phase 1: pre-select candidates (near-liq watchlist)           │
T ≈ 2ms     │ GATE10a: pending_price/liq_price < 0.999 (flat guard из config) │
            │   AND cex_confirms AND presigned AND oracle_not_going_up      │
T ≈ 2ms     │ _pre_event_fire=True → bypass gates 12/12b/15/16              │
T ≈ 4ms     │ Gattaca EL broadcast (~2ms RTT) → accepted by Kairos         │
            └────────────────────────────────────────────────────────────────┘

            ┌─ Phase 2 (receipt-confirmed, параллельно) ─────────────────────┐
T ≈ 2ms     │ asyncio.create_task(_oracle_poll_and_fire(keeper_tx_hash))    │
T = 2→631ms │   poll eth_getTransactionReceipt(hash) каждые 15ms            │
            │   каждый тик: receipt=None → sleep(15ms) → retry              │
T ≈ 631ms   │ Oracle TX lands on-chain (block N)                            │
T ≈ 646ms   │ receipt found (+15ms poll + 11ms RTT)                         │
            │   AnswerUpdated → confirmed_price → set_onchain_round_seen()  │
            │   via=receipt (NO curr-4 offset — provably committed)          │
T ≈ 648ms   │ _try_execute_aio(oracle_confirmed=True) → GATE10a SKIPPED     │
T ≈ 648ms   │ oracle gates pass → _fire_async_coro() → Gattaca ~2ms         │
            └────────────────────────────────────────────────────────────────┘

РЕЗУЛЬТАТ (Phase 0):
T ≈ 631ms   Oracle TX: block N
T ≈ 4ms     Наш TX via EL: в очереди Kairos → Kairos ставит ПОСЛЕ oracle TX
→ Block N: [oracle TX] → [наш TX] → same block → SUCCESS ✓

РЕЗУЛЬТАТ (Phase 2, fallback):
T ≈ 652ms   Broadcast → Gattaca
T ≈ 900ms   Block N+1 → Aave oracle обновлён → SUCCESS ✓

STALE_BLOCK (первый тик после тихого периода):
  T=0ms    price event → gate 9 STALE_BLOCK → requeue
           attack_refresh → aggregate3 (15-batch, <300ms)
  T<1s     notify_update → retry → gate 9 PASS → FIRE

toBlock=-4 timing (Phase 2 fallback):
  CDN block N, oracle TX в N-2 (soft) → safe_to=N-4 < N-2 → NOT FOUND → hold
  Oracle commits → CDN=N+2 → safe_to=N+2-4=N-2 → oracle TX ≤ N-2 → FOUND ✓
  Стоимость: +~500ms; sentinel_persist покрывает near-liq на 15ms
  NOTE: receipt path не использует curr-4 вообще — только fallback getLogs.
```

---

## 8. Определения метрик

### `ws_lead`

```
ws_lead = max(0, (t_oracle_updated - t_onchain_round_seen) × 1000) [мс]

t_oracle_updated    — любое обновление oracle_price_cache (WS, HTTP, force_fetch)
t_onchain_round_seen — ТОЛЬКО HTTP-confirmed: oracle_tx_worker / oracle_logs_loop /
                       _oracle_poll_and_fire / sentinel / force_fetch
```

| ws_lead | Интерпретация | Gate 16 |
|---------|---------------|---------|
| 0ms | HTTP подтвердил on-chain round | PASS |
| 1–500ms | WS немного опередил | PASS |
| 500–1000ms | WS значительно впереди | PASS_RISKY + pending check |
| >1000ms | HTTP не подтвердил → cache несинхронен | HARD BLOCK |

### `inclusion`

```
inclusion = (наш_block - oracle_round_block) × ~250ms [мс]
```

- `inclusion > 0` — наш TX лёг ПОСЛЕ oracle update → возможен success
- `inclusion < 0` — наш TX лёг ДО oracle update → revert `not_liquidatable`

---

## 9. Конфигурационные параметры

### HF пороги

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `HF_WATCHLIST_THRESHOLD` | 1.30 | граница watchlist |
| `HF_MAINTAIN_THRESHOLD` | **1.10** | < этого → liq_price поддерживается breakdown (поднят с 1.03, 2026-06-04) |
| `OBSERVATION_REVALIDATE_SEC` | 1800 | ревалид OBSERVATION через hf_batch |
| `HF_ATTACK_THRESHOLD` | 1.008 | attack mode (presign via decision_worker) |
| `HF_ATTACK_WINDOW` | **1.10** | граница precompute+presign в breakdown + inline (gates 6/7) (поднят с 1.03, 2026-06-04) |
| `HF_EXECUTION_THRESHOLD` | **0.9997** | gate 12: fire когда oracle/liq_price < 0.9997 (2026-06-09: 0.9995→0.9997) |
| `CORR_BORDERLINE_RATIO_MIN` | 0.995 | gate 11 borderline on-chain verify |
| `DEEP_ATTACK_HF_THRESHOLD` | 0.9999 | skip getUserAccountData pre-check |

### Oracle / ws_lead

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `WS_LEAD_HARD_BLOCK_MS` | 1000 | gate 16 HARD BLOCK |
| `ORACLE_PENDING_TTL` | 20.0s | TTL is_oracle_pending |
| `ORACLE_TX_SCAN_SEC` | **0.25** | oracle_tx_worker + oracle_logs_loop poll |
| `ORACLE_COMMITTED_BLOCK_OFFSET` | **-4** | toBlock=curr-4 (CDN 3–4 блока впереди) |
| `ORACLE_POLL_TIMEOUT_S` | 8.0 | Phase 2 max poll duration |
| `DEBT_ORACLE_GATE_MARGIN_TIERS` | dynamic | 1.0015→1.008 по ws_lead |
| `LIQ_PRICE_MAX_AGE_SEC` | 120 | gate 9 STALE_BLOCK |
| `_STALE_EMERGENCY_SEC` | 300 | gate 9 emergency refresh |
| `_STALE_EMERGENCY_INTERVAL` | 120 | re-fire emergency каждые 2 мин пока stale |
| `STABLE_DEBT_TOUCH_MAX_AGE_SEC` | **300** | cap для stable-debt touch |
| `attack_refresh _MAX_CANDIDATES` | **100** | cap per sweep (40→60→100; FIX 3b: cascade 100+ позиций насыщало 60) |
| `attack_refresh _STALE_PRIORITY_AGE_SEC` | **90** | BUG-STALE-CAP: порог резервных слотов (< Gate 9 120s) |
| `attack_refresh _STALE_PRIORITY_SLOTS` | **20** | BUG-STALE-CAP: зарезервировано из 100 для age>90s |
| `position_refresh _REFRESH_WARM_SEC` | **70** | MAINTAINED breakdown interval (2026-06-05: 90→70) |

### Economics

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `FLASH_LOAN_FEE_RATE` | 0.0009 | Aave FL fee (0.09%) |
| `CLOSE_FACTOR` | 0.5 | default (auto 100% для small/deep/dust) |
| `MIN_DEBT_USD` | 0.1 | gate 4 |
| `MAX_DEBT_USD` | 2_000_000 | cap debt_to_cover |
| `SKIP_DEBT_USD` | 10_000_000 | gate 4 hard skip |
| `MIN_PROFIT_USD` | 0.0 | DUST_FILTER вместо порога |
| `GATTACA_MIN_PROFIT_USD` | **$3.0** | порог Kairos EL (bid $2.30) |
| `DUST_FILTER_PROFIT_GAS_RATIO` | 3.0 | gate 5 |

### Gas

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `GAS_LIMIT_LIQUIDATION` | 1_200_000 | hardcap |
| `GAS_MULTIPLIER_ATTACK` | 1.02 | gas bump в attack mode |
| `ARBITRUM_MIN_GAS_PRICE_WEI` | 0.020 gwei | Arbitrum min |
| `TX_DEADLINE_SEC` | 30 | on-chain deadline |

### Presign

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `PRESIGN_TTL_SEC` | **25.0** | < TX_DEADLINE=30 (защита от FL:EXPIRED) |
| `PRESIGN_GAS_TOLERANCE` | 0.10 | 10% gas drift tolerance |

### Kill switch (FIX-2.5: per-категория, 2026-06-10)

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `MAX_CONSECUTIVE_REVERTS` | 10 (×2 на каскаде) | soft pause 5 мин; cascade_p>0.7 (aggression_state) → порог 20 |
| `MAX_DAILY_LOSS_USD` | $50 | soft pause 45 мин; **только технический loss** — категории not_liquidatable/competitor исключены (`get_daily_loss_usd(exclude_categories=...)`); race-loss > $50 → лог раз в 30 мин без паузы |
| `KILL_SWITCH_SOFT_PAUSE_MIN` | 45 | soft pause duration |
| `_NOT_LIQ_THRESHOLD` | 4 / 60s | per-borrower 5min block |
| `_NOT_LIQ_INCL_THRESHOLD` | 2 / 90s | inclusion<0 block (landing-too-early); bypass при oracle_confirmed/_sweep_ok |
| `_CONTRACT_REVERT_THRESHOLD` | 3 | 30min block |
| `REVERT_STILL_LIQ` re-arm cap | 3 / 60s | FIX-2.3: re-fire после not_liq реверта при on-chain HF<1 |
| pre-event `_N_BAD` | **3** | FIX-2.4: backoff после 3 ранних ревертов (было 1) |
| batch pair-guard | 3 / 10 мин → 10 мин | FIX-1.4: batch-пауза пары вместо бана primary |

### Sweeper / Crash promotion / Same-asset / Ops (2026-06-10)

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `SWEEPER_ENABLED` | True | path_s slow-sweeper (FIX-2.1) |
| `SWEEPER_HF_MAX_AGE_SEC` | 15.0 | свежесть onchain_hf (attack_refresh цикл ≤10s) |
| `SWEEPER_MIN_SUB1_AGE_SEC` | 0.5 | HF<1 держится ≥2 блока Arbitrum (2×0.25s) |
| `CRASH_PROMOTION_ENABLED` | True | crash_promotion_worker (FIX-3.1) |
| `CRASH_DROP_PCT_PER_MIN` | 0.02 | триггер: −2% от пика 60s-окна |
| `CRASH_PROMOTION_COOL_SEC` | 60.0 | per-asset cooldown bulk-прохода |
| `CRASH_PROMOTION_LIMIT` | 2000 | cap кандидатов из БД за проход (40 Multicall3-батчей) |
| `SAME_ASSET_PAIRS_ENABLED` | True | WETH/WETH, USDT/USDT, USDC/USDC (FIX-5.1) |
| `SAME_ASSET_SYMBOLS` | {WETH, USDT, USDC} | поддерживаемые same-asset активы |
| `SAME_ASSET_INTERMEDIATE_SYMBOL` | WETH→USDC, USDT→USDC, USDC→USDT | round-trip своп через intermediate |
| `GAS_FIRE_HEADROOM` | 1.30 | maxFee = base fee × 1.30 при подписи (FIX-1.8); gas poll 5s |
| `OPERATOR_LOW_ETH` | 0.001 | hourly TG-алерт баланса всех операторов (FIX-1.7) |
| `RPC_RECEIPT` | env `ARB_RPC_RECEIPT` (Alchemy) | receipt_collector вместо публичного arb1 (FIX-1.6) |

### Loop / polling

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `SNIPER_POLL_MS` | 2000 | main loop timeout |
| `MAX_TX_PER_TICK` | 3 (normal) / 6 (cascade) | |
| `MAX_CANDIDATES_PER_TICK` | 10 (normal) / 20 (cascade) | |

### Batch liquidations (2026-06-09)

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `BATCH_ENABLED` | True | включить batch path в _scan_loop |
| `BATCH_MIN_SIZE` | 2 | минимум позиций для batch TX |
| `BATCH_MAX_SIZE` | 5 | максимум позиций в одном batch TX |
| `BATCH_GAS_LIMIT` | 4_000_000 | hardcap gas для batch (поднят с 2.5M; 500k/pos × 7 + overhead) |
| `BATCH_ORACLE_DEPTH_THRESHOLD` | 0.980 | B-5: oracle_p/liq_price < 0.980 для unconfirmed fires; для confirmed — HF_EXECUTION_THRESHOLD=0.9997; corr-пары — `_batch_corr_member_ok` (FIX-5.4) |

### Флаги режима

| Параметр | Значение | Назначение |
|----------|----------|------------|
| `PAPER_MODE` | False | LIVE |
| `EXECUTION_PATHS_SIMPLIFIED` | True | только Path A + D (нет дубликатов из main loop) |
| `PRE_EVENT_FAST_LANE_ENABLED` | True | Phase 1+2+sentinel в fast_lane |
| `PRE_EVENT_FIRE_FAST_LANE` | **False** | **Phase 0 выключен 2026-06-10 (A/B: predictive 0/15 vs reactive 3/3)** |
| `PRE_EVENT_FIRE_DEPTH_GUARD` | **0.999** | **Phase 0: flat guard (поднят с 0.995, 2026-06-04: attack_refresh liq_price даёт ratio≈0.9987)** |
| `FAST_LANE_ENABLED` | False | execution_worker queue — отключён |
| `GATTACA_ENABLED` | True | Kairos EL |
| `DUST_FILTER_ENABLED` | True | gate 5 |
| `AVAILABILITY_GATE_ENABLED` | True | gate 1 |

---

## 10. Pre-computation: кто, когда, что

| Этап | Воркер | Когда | Latency | Что записывает |
|------|--------|-------|---------|----------------|
| breakdown | `position_breakdown_worker` × 4 | HF < 1.30 | 100–400ms | `pre_calldata, pre_profit, pre_dtc_wei, pre_trigger_price, pre_debt_price, pre_use_balancer, pre_dtc_usd` |
| presign | breakdown (после calldata) | HF < HF_ATTACK_WINDOW=**1.10** | ~8ms ECDSA | `presigned_tx_cache[borrower]` |
| inline (gate 6) | sniper gate 6 | stale + HF < **1.10** | ~1ms | те же поля |
| inline (gate 7) | sniper gate 7 | no precompute + HF < **1.10** | ~1ms | те же поля |

`pre_use_balancer` (bool) — OP=15 (Balancer 0% FL) vs OP=2 (Aave 0.09% FL).
`pre_dtc_usd` (float) — debt_to_cover в USD на момент precompute; используется BALANCER DEPTH gate для fire-time re-check.

---

## 11. Profit simulation и pool routing

```
_simulate_profit(liq_pair):
  debt_to_cover = compute_debt_to_cover_usd(total_debt, MAX_DEBT_USD=$2M, hf, coll_usd)
    Aave V3.3: HF<0.95 OR total_debt<$2000 → 100%; else → 50% × total_debt; cap $2M
  collateral_received = debt_to_cover × (1 + liq_bonus)

  Flash loan:
    debt ∈ BALANCER_LIQ_DEBT_V2_ASSETS AND balancer_depth sufficient → fee=0
    else → Aave FL fee = debt_to_cover × 0.0009
    Balancer доступность: has_sufficient(debt_sym, dtc_usd, margin=0.90) — in-memory

  Swap fee:
    path_info = get_swap_path_info(coll, debt)  ← UniV3 fee tier
    swap_fee_usd = collateral_received × fee_rate
    OVERRIDE для LST (weETH/wstETH/ezETH) когда venue=camelot/fluid/split:
      swap_fee_usd = collateral_received × _CAMELOT_LST_SWAP_FEE_RATE=0.0005 (0.05%)
      Было: 0.3% (fee=3000, UniV3 fallback) → прибыль для weETH занижена на ~$262 на $105k позиции

  Слиппедж (_pair_class, 2026-06-03 исправлено, 2026-06-09 cross-LST добавлены):
    correlated: wstETH/WETH, rETH/WETH, weETH/WETH, tBTC/WBTC
              + WETH/wstETH, WETH/rETH, WETH/weETH, WBTC/tBTC (reverse; было "volatile")
              + weETH/wstETH, rETH/wstETH, weETH/rETH, rETH/weETH (cross-LST; 2026-06-09 BUG-CROSS-LST)
    major:     WETH/USDC.e/USDT, WBTC/USDC.e/USDT/WETH
              + WETH/WBTC (было "volatile", $54M/day пул, симметрия с WBTC/WETH)
    multihop:  2-hop через WETH/WBTC intermediate
    volatile:  остальные

  Pool depth:
    non-LST: get_pool_tvl × 0.5 × depth_multiplier × 0.20
      correlated pairs: depth_multiplier=20.0 (низкий price-impact в corr пулах)
      прочие: depth_multiplier=1.0
      Alt fee tier fallback: BACKRUN_ALT_SELL_FEE (когда primary pool shallow)
    LST (weETH/wstETH/ezETH): live Camelot weth_available + Fluid liq_available
      split routing: Camelot ≤ _camelot_max, Fluid ≤ _fluid_max (×0.98 safety margin)
      FIX-5.2a (2026-06-10): UniV3-fallback LST-ветки (пустые Camelot/Fluid кэши)
      получил corr depth-множитель ×20 (зеркало fire_swap_capacity_usd) — кит
      weETH $40k profit блокировался при depth $47k вместо реальных ~$946k
    Same-asset пары (FIX-5.1): depth-чек первой ноги по intermediate-пулу
      (WETH/USDC ~$80M), а не по несуществующему coll/coll; своп round-trip
      coll→X→coll через MULTI_HOP_PATHS (WETH→USDC(500)→WETH ≈0.1%,
      USDT→USDC(100)→USDT / USDC→USDT(100)→USDC ≈0.02%) ≪ бонус ~5%

  Partial liquidation (pool_too_shallow) — FIX-5.2 (2026-06-10):
    Aave V3.3 guard: _est_hf ≥ 0.95 AND remaining_debt ≥ $1000
      (_est_hf = estimated_hf or health_factor — decision-путь передаёт только
       health_factor; дефолт 1.0 разрешал partial при HF<0.95 → revert)
    → partial_dtc, re-check Balancer, recompute swap_fee с правильным venue
    FIX-5.2b: partial из UniV3-fallback — venue="uniswap" + UniV3-fee в _p_swap
      (было: venue="split" с camelot_max=0 → невалидная calldata, fee Camelot 0.05%)
    pool_too_shallow → expected_profit = -999_999

  expected_profit = gross - fl_fee - swap_fee - slippage - gas_cost
  pre_use_balancer, pre_dtc_usd → пишутся в Position для fire-time Balancer depth re-check

Alt fee tiers: WETH/USDC 500→3000 | WBTC/USDC 3000→500 | ARB/USDC 500→3000

Flash loan routing (BALANCER_LIQ_DEBT_V2_ASSETS):
  WETH, USDC, USDC.e, USDT, DAI, WBTC → Balancer 0% FL (OP=15)
  wstETH (удалён B-1: только ~12 wstETH в Balancer) → Aave FL 0.09%
  GHO (удалён P2-6: BAL#528) → Aave FL 0.09%
  FRAX, LUSD, ARB, LINK → Aave FL 0.09%
```

---

## 12. Активные воркеры

```
COLD ─────────────────────────────────────────────────────────────
✅ borrow_scanner              Alchemy zRhYf WSS
✅ debt_burn_scanner           Alchemy zRhYf WSS — VariableDebtToken burns
                               + cooldown_pending_verify(30s) real-time +
                               LiquidationCall WSS subscribe (FIX-2.6)
✅ crash_promotion_worker      FIX-3.1: −2%/мин от пика 60s → bulk-промоушен из БД
                               (Multicall3 по 50, мимо hf_batch-очереди)
✅ hf_batch_worker             rpc_cold_pool (arb1 CDN, 3 req/s)
✅ position_breakdown × 4      HOT: warm pool; non-HOT: aggregate3 (batch_size=10)
✅ position_refresh_worker     HOT(<1.02) 30s / MAINTAINED(<1.10) 90s / OBSERVATION(<1.30) 30min / DEEP 7200s
✅ interest_accrual_scanner    NEAR 120s $50k+ / FAR 300s $1M+
✅ near_cascade_monitor        NEAR 60s / FAR 120s, bypass positions_queue
⏸ protocol_scanner_worker     DISABLED (SUPPORTED_PROTOCOLS=["aave"])
✅ watchlist_watchdog          120s, emergency refresh >900s
✅ attack_window_refresh_worker  event-driven, keep-alive CDN, 15-batch, _MAX_CANDIDATES=100
                               _HF_GATE=1.30 / cooldown 10s / dual-bucket (20 stale-prio + 80 urgency)
                               urgency = boundary-first abs(ratio−0.999), зомби в хвост (FIX-4.3)
                               _STALE_PRIORITY_AGE_SEC=90 / max liq_price_age ≈ 10s (HOT gate_stale>120s=0)
                               record_onchain_hf + HF<1 → add_target(ttl=15) — топливо path_s (FIX-2.1)
                               zombie: liq_price=0 + age>24h → mark_inactive + remove
✅ main.py bootstrap           FIX-3.2: bootstrap_watchlist первым (HF-оценка ASC —
                               критичные HF<1.05 в голове HOT-очереди) + DB-добор
                               last_hf<1.05 вне watchlist → borrowers_queue HOT

WARM ─────────────────────────────────────────────────────────────
✅ price_worker                Alchemy zRhYf WSS (10 Chainlink + 3 LST ratio feeds)
                               force_fetch LST-aware (throttle 2s/asset)
✅ cex_price_worker            Binance aggTrade WSS (presign trigger only)
✅ sequencer_feed_worker A+B   wss://arb1.arbitrum.io/feed FREE
                               FEED-B задержка 45s (десинхронизация disconnect)
                               _SILENCE_TIMEOUT=150s watchdog
✅ oracle_tx_worker            rpc_logs_pool HIGH (arb1 CDN), 250ms, toBlock=curr-4
                               10 aggregators (USD + LST ratio), startup bootstrap
                               _ws_lead_watchdog 30s: stuck>2мин → re-confirm + TG (FIX-1.5)
✅ hf_worker                   in-memory, near-scan, inline stable-debt touch, LST batches
                               + crash_promotion.record_price на каждом PRICE_UPDATE (FIX-3.1)
✅ decision_worker             ThreadPoolExecutor(4) → _process_hf_batch()
✅ aave_event_listener         rpc_logs_pool HIGH (30s Borrow/Repay/Supply/Withdraw)
✅ liquidation_call_monitor    fast inline (0 RPC) + analytics_worker (daemon, _SUPERVISED)
✅ worker_supervisor           30s is_alive() respawn + heartbeat
✅ dex_liquidity_worker        60s, Multicall3 aggregate3 batch (69→2 cold_pool, poll body <1s)
                               UniV3 slot0+TVL (primary+alt) + Camelot LST + Fluid getPoolReserves
✅ aave_utilization_monitor    Multicall3 5s → balancer_depth
✅ uniswap_ws_worker           Alchemy zRhYf WSS (19 Uniswap V3 pools)
✅ fragility_worker            cascade_probability → AggressionProfile
✅ dex_flow_worker, gmx_oracle_signal_worker, svr_oracle_worker+svr_event_worker
✅ aave_state_listener + aave_state_worker

HOT ──────────────────────────────────────────────────────────────
  v3: asyncio.run(hot_main()) — Loop 1 (hot) + Loop 2 (_aio_loop, broadcast)

✅ sniper_state.py             MAX_TX_PER_TICK, PRICE_DRIFT_MAX, LIQ_PRICE_MAX_AGE_SEC, …
✅ sniper_oracle.py            price_feed_loop (AsyncWeb3 WS)
                               oracle_logs_loop (async getLogs toBlock=curr-4, 250ms)
                               sequencer_feed_loop (aiohttp WS)
                               _oracle_poll_and_fire / sentinel (asyncio.create_task)
                               _run_pre_event_fast_lane (asyncio.to_thread event wait)
✅ sniper_gates.py             _try_execute_aio (async single-fire gate chain, 16 gates, < 2ms)
                               _sweeper_confirmed (path_s, FIX-2.1) / same_asset gate (FIX-5.1)
                               _gate67_onchain_hf (FIX-4.4)
                               _try_execute_batch_aio (batch gate chain B-0..B-6; 2026-06-09/10)
                               _batch_corr_member_ok (FIX-5.4)
                               sweep_gate_state_caches, _is_pre_event_disabled
✅ sniper_broadcast.py         _aio_loop (daemon), aiohttp sessions (TCPConnector keepalive=90s)
                               _do_broadcast_aio (FIRST_COMPLETED → _drain_broadcast_tasks;
                               FIX-1.10: победитель НЕ отменяет остальные пути)
                               _fire_async_coro (create_task forensics → return immediately)
                               _fire_batch_async_coro (batch: submit broadcast → create_task forensics; 2026-06-09)
                               _fire_batch_forensics_coro (batch: clears extra claims, logs, receipt primary; 2026-06-09)
                               _broadcast_keepalive_aio (async HTTP 10s)
                               _BROADCAST_COLLECT_TIMEOUT_SEC=0.85s (WSS убраны → было 2.05s)
✅ sniper_loop.py              hot_main(), _scan_loop, _maintenance_loop
                               кандидаты: get_nearest(ref_price) — boundary-first,
                               зомби в хвост; break→continue (FIX-4.3)
                               same-asset исключён из ценового candidate-пути;
                               targets-путь ведёт sweeper мимо прокси-фильтров (FIX-2.1/5.1)
                               batch grouping: group by debt_symbol (pre_use_balancer) → _try_execute_batch_aio (2026-06-09)
                               _batch_fired set: пропускает batch-участников в single-fire loop
                               hourly Kairos ETH balance check (TG alert < 0.005 ETH)
                               hourly баланс всех операторов (primary + op_pool),
                               TG при < OPERATOR_LOW_ETH=0.001 (FIX-1.7)
                               periodic_evict_revert_state() hourly
✅ execution_worker            ДОРМАНТ (FAST_LANE_ENABLED=False)
✅ adaptive_trigger_buffer_loop  auto-calibrate 30min

BROADCAST / RECEIPT ──────────────────────────────────────────────
✅ receipt_collector           RPC_RECEIPT (Alchemy, FIX-1.6) → NATIVE fallback (500ms poll)
                               gas-based revert classify (70-90% CU сбережение)
                               _finalize_batch_extras: batch-claims до receipt (FIX-1.3);
                               batch revert → 15s cooldown всем + pair-guard (FIX-1.4)
                               REVERT_STILL_LIQ: re-verify HF<1 → re-fire path_s (FIX-2.3)
✅ timeboost_worker            arb1 CDN (EL auction monitor 20s)
✅ gattaca_sender              Kairos EL (warmup probe, profit ≥ $3)
✅ raw_rpc_sender              pool_maxsize=16, keep-alive 10s

⏸ DISABLED ────────────────────────────────────────────────────────
   protocol_scanner_worker, compound/euler/morpho workers
   backrun_worker, oracle_arb_worker, cross_dex_arb_worker
   predictive_worker (paths B/C), uoe_worker
   sniper_worker (legacy polling)
```

---

## 13. Контрактный слой

| Контракт | Адрес | Операции |
|----------|-------|----------|
| FlashLiquidator v19 (АКТИВНЫЙ) | `0x4bb56F8D05fF653c630838505BCB093f06be853d` | OP=0 liquidate, OP=2 liquidateMany (Aave FL), OP=3..5 Camelot/Split/Fluid, OP=15 liquidateManyBalancer (0% FL) |
| Aave Pool | `0x794a61358D6845594F94dc1DB02A252b5b4814aD` | liquidationCall |
| Aave DataProvider | `0x69FA688f1Dc47d4B5d8029D5a35FB7a548310654` | getUserAccountData |
| Multicall3 | `0xcA11bde05977b3631167028862bE2a173976CA11` | batch HF queries |
| Uniswap SwapRouter02 | `0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45` | exactInput swap |

Операторы v19: Ohio + KEY1..KEY4 (5 lanes).
Flash loan: BALANCER_LIQ_DEBT_V2_ASSETS={WETH,USDC,USDC.e,USDT,DAI,WBTC} → 0%; остальное → Aave 0.09%.

---

## 14. Competitive assessment

### Сильные стороны

- Ohio us-east-2b — та же AZ что Arbitrum sequencer, RTT ~4ms.
- sequencer_feed → decode transmit() calldata → exact pending_price ~631ms ДО on-chain.
- **Slow-sweeper path_s (FIX-2.1, 2026-06-10)**: подтверждённый on-chain HF<1 (≥2 блока) →
  fire мимо всех oracle-гейтов. Режим «добивания», которым 06-05 жили 73% рынка (Δ≥6);
  решает и слепоту LST-фидов без собственных AnswerUpdated (rETH 4.5 мин hf<1 без выстрела).
- **Доктрина «подтверждённый выстрел» (FIX-2.2/2.3, 2026-06-10)**: вне pre-event/sweeper
  fire только по позитивному HTTP-подтверждению oracle (убирает 86% ревертов inclusion<0);
  реверт при on-chain HF<1 → немедленный re-fire вместо самобана NOT_LIQ_BLOCK.
- **Broadcast drain (FIX-1.10, 2026-06-10)**: каждый fire доводится до sequencer по всем
  HTTP-путям — закрыта «чёрная дыра» gattaca-only (41% fires испарялись на проливе 06-05).
- **Crash promotion (FIX-3.1)**: −2%/мин → bulk-промоушен позиций collateral'а из БД в
  watchlist мимо hf_batch-очереди ($90k категории «в БД, не в watchlist» 06-05).
- **Phase 0 (PRE_EVENT_FIRE_FAST_LANE)**: fire via Gattaca EL T≈3ms → same block as oracle.
  HF 1.03–1.10 теперь имеют presign (HF_ATTACK_WINDOW=1.10) → Phase 0 покрывает -9% дроп.
  ⏸ 2026-06-10: выключен по A/B (predictive 0/15 wins vs reactive 3/3).
- **Receipt-based oracle confirm**: `eth_getTransactionReceipt(keeper_tx_hash)` — no CDN offset.
- **Gattaca для всех fires включая pre_event** (2026-06-04): убрано `and not pre_event` →
  TX приходит в Kairos T≈3ms вместо HTTP T≈280ms → равная гонка с конкурентами.
- Gate chain < 2ms (asyncio, нет GIL), mechanical floor 2.6ms.
- Presigned TX (ECDSA ~0.7ms убран с горячего пути, TTL=25s).
- E-Mode aware liq_price (currentLiquidationThreshold от Aave).
- Balancer 0% flash loan для USDC/USDT/DAI/WBTC/WETH.
- oracle_confirmed=True routing: Phase 2 bypass GATE10a → no conflict между Phase 0 и Phase 2.
- **Batch liquidations Phase 1 (2026-06-09)**: N позиций × 1 TX `liquidateManyBalancer(OP=15)` —
  меньше gas per позицию, один Balancer FL на весь batch; каскадные пролив из 2–5 позиций
  с одним debt закрываются до того как конкурент успевает отреагировать на первый fire.
  Gates B-1..B-6 обеспечивают depth/oracle/claim safety без деградации latency.
- **BUG-CROSS-LST fix (2026-06-09)**: weETH/wstETH, rETH/wstETH, weETH/rETH, rETH/weETH
  теперь маршрутируются через Gate 11 (ratio_hf) вместо Gate 12 (USD) → устранены 100%
  not_liquidatable reverts для этих пар при движении WETH/USD.

### Оставшиеся ограничения

| # | Что | Статус |
|---|-----|--------|
| 1 | 3-hop пути для LST+GHO/FRAX/LUSD | ⬜ v20 контракт |
| 2 | LUSD debt (SWAP_OOG) | ⬜ v20 маршрут |
| 3 | _autosweep 14-token (~28k gas) | ⬜ v20 оптимизация |
| 4 | HF_EXECUTION_THRESHOLD=0.9997 (0.03% буфер) | Сознательный trade-off |
| 5 | PRE_EVENT_FIRE revert risk при depth_guard=0.999 (поднят с 0.995) | Backoff mechanism handles; незначительный рост reverts для borderline позиций |
| 6 | tBTC не в BALANCER_LIQ_DEBT_V2_ASSETS (WBTC/tBTC debt → Aave FL 0.09%) | ⬜ верифицировать Balancer tBTC пул на Arbitrum |

---

## 15. Pair Coverage Matrix

> ✅ = покрыто | ✅c = corr pair forward (ratio_hf gate, Balancer 0% FL) | ✅cr = corr pair reverse (ratio_hf gate) | ✅cl = cross-LST corr pair (ratio_hf gate, Aave FL 0.09%) | ✅s = same-asset (sweeper-only fire, FIX-5.1) | ❌ = пропущено (3-hop) | ⛔ = SWAP_OOG | — = нет

**Collateral → Debt (corr pairs выделены; все corr exempt от gate 8 drift, gate 9 stale)**

| Collateral \ Debt | USDC | USDT | DAI | WETH | WBTC | ARB | LINK | wstETH | GHO | FRAX | LUSD |
|---|---|---|---|---|---|---|---|---|---|---|---|
| **WETH** | ✅ | ✅ | ✅ | **✅s** | **✅c** | — | — | **✅cr** | ✅ | ✅ | ⛔ |
| **WBTC** | ✅ | ✅ | ✅ | ✅ | — | — | — | — | ✅ | ✅ | ⛔ |
| **wstETH** | ✅ | ✅ | ✅ | **✅c** | ✅ | — | — | — | ❌ | ❌ | ❌ |
| **rETH** | ✅ | ✅ | ✅ | **✅c** | ✅ | — | — | **✅cl** | ❌ | ❌ | ❌ |
| **weETH** | ✅ | ✅ | ✅ | **✅c** | ✅ | — | — | **✅cl** | ❌ | ❌ | ❌ |
| **tBTC** | ✅ | ✅ | ✅ | ✅ | **✅c** | — | — | — | ❌ | ❌ | ⛔ |
| **LINK** | ✅ | ✅ | ✅ | ✅ | ✅ | — | — | — | ✅ | ✅ | ⛔ |
| **ARB** | ✅ | ✅ | ✅ | ✅ | ✅ | — | — | — | ✅ | ✅ | ⛔ |
| **AAVE** | ✅ | ✅ | ✅ | ✅ | — | — | — | — | ✅ | — | ⛔ |
| **GMX** | ✅ | ✅ | ✅ | ✅ | — | — | — | — | — | — | ⛔ |
| **rsETH** | ✅ | ✅ | — | ✅ | — | — | — | — | — | — | ⛔ |
| **cbETH** | ✅ | ✅ | ✅ | ✅ | — | — | — | — | — | — | ⛔ |

**Reverse corr pairs (2026-06-03 добавлены в `_pair_class` как "correlated"):**

| Collateral \ Debt | wstETH | weETH | rETH | tBTC | WBTC |
|---|---|---|---|---|---|
| **WETH** | **✅cr** | **✅cr** | **✅cr** | — | **✅c** |
| **WBTC** | — | — | — | **✅cr** | — |

Примечание: WETH/wstETH, WETH/weETH, WETH/rETH: liquidation trigger — рост LST debt (стейкинг yield + depeg риск); Balancer FL недоступен для wstETH/weETH/rETH debt → Aave FL 0.09%. WETH/WBTC: Balancer FL (WBTC ∈ BALANCER_LIQ_DEBT_V2_ASSETS).

**Cross-LST corr pairs (2026-06-09 BUG-CROSS-LST, ✅cl = ratio_hf gate, Aave FL 0.09%):**

Обе ноги tracking WETH → USD HF ложно флипает при WETH/USD движении → Gate 12 давал 100% not_liquidatable reverts. Фикс: добавлены в CORRELATED_DEBT_SIDE → маршрутируются через Gate 11 (ratio_hf, anchor=WETH).

| Collateral \ Debt | wstETH | rETH | weETH |
|---|---|---|---|
| **weETH** | **✅cl** (main table выше) | **✅cl** | — |
| **rETH** | **✅cl** (main table выше) | — | **✅cl** |

Примечание: rETH/weETH и weETH/rETH: редкие позиции (E-Mode 2 — stablecoins), но покрыты.

**Same-asset пары (2026-06-10 FIX-5.1, ✅s):** WETH/WETH, USDT/USDT, USDC/USDC
($7.5k/144h по аудиту конкурентов; USDT/USDC как collateral в основную матрицу не входят).
HF price-инвариантен (обе ноги — один актив) → вся ценовая машинерия невалидна:
liq_price = P_conf/hf (снэпшот), fire ТОЛЬКО path_s по подтверждённому on-chain HF<1
(гейт `same_asset_needs_onchain`). Контракт v19 свопает безусловно → round-trip своп
coll→X→coll через MULTI_HOP_PATHS (цена ≈ 2×fee ≪ бонус ~5%). Batch запрещён.

**Покрытие:** ~87% реальных позиций по объёму (было ~85%, +cross-LST; 2026-06-10 +same-asset диагональ).

---

## 16. Тесты

```
tests/test_sniper_state.py      — константы sniper_state (6 тестов)
tests/test_sniper_broadcast.py  — broadcast: _pick_lane, _do_broadcast_aio,
                                   _fire_async, _fire_async_coro, keepalive (17 тестов)
tests/test_sniper_gates.py      — gate chain _try_execute: Gates 0/3/6/7/8/9/12/12b,
                                   size/profit фильтры, happy path, _candidate_score,
                                   sweep_gate_state_caches; + TestSweeperConfirmed /
                                   TestSweeperBypass / TestPreEventBackoffThreshold (Ф2)
tests/test_sniper_gates_aio.py  — async-гейты; Gate 6/7 переведены на
                                   _gate67_onchain_hf (FIX-4.4, 5 тестов)
tests/test_liquidation_index_ranking.py — get_nearest(ref_price): boundary-first,
                                   zombie-tail, DESC fallback (FIX-4.3, 6 тестов)
tests/test_phase5_fixes.py      — same-asset gate/routing, partial whale,
                                   _batch_corr_member_ok, batch leg-confirm (Ф5, 21 тест)
tests/conftest.py               — дефолт «все гейты открыты» сеет
                                   last_http_confirmed_price (доктрина FIX-2.2)

Статус 2026-06-10: 131 passed (2 падения TestHappyPath — pre-existing на master).
```

---

## 17. v3 архитектура — ключевые числа

| Метрика | v2 (факт) | v3 (цель) |
|---------|-----------|-----------|
| Gate chain latency | 222–409ms | < 2ms |
| send p50 | 343ms | **~4ms** (Phase 0 via EL) |
| GIL в hot path | ~330ms | ~0ms (один тред в Loop 1) |
| Строк в sniper_loop.py | 3506 | ~400 |
| toBlock CDN offset | -2 | **receipt** (primary) / **-4** (fallback) |
| Event loops | 1 (threaded) | 2 (hot_main + _aio_loop) |
| Threads в hot path | 5+ | 0 (все coroutines) |
| Конкурент min_ahead | 250ms | **0ms** (Phase 0: same block) |

**Canary F + G (2026-06-03, Ohio, все пробы, реальные TX):**

| Метрика | Canary F | Canary G | Источник |
|---------|----------|----------|----------|
| Mechanical floor v3 | **2.8ms** | **2.8ms** | Probe D (стабилен) |
| Gattaca RTT p50 | **2.34ms** | **2.39ms** | Probe A |
| arb1-sequencer send p50 | 277ms | 421ms | Probe A (structural RPC overhead) |
| Alchemy B0XYM HTTP send p50 | 276ms | 281ms | Probe A |
| WSS B0XYM warm p50 | 85ms* | 115ms | Probe A (*cold в F: 686ms) |
| Inclusion p50 | 120ms | 168ms | Probe B |
| Feed lead p50 (Probe C) | 2329ms | 1172ms | условия рынка разные |
| Feed lead min | 181ms | 165ms | Probe C — минимальное окно |
| Oracle receipt p50 (Probe E) | 616ms | 764ms | oracle in-block confirm |
| receipt wins vs getLogs | 8/8 (100%) | 5/5 (100%) | Probe E |
| getLogs p50 (curr-4) | 6652ms | 6318ms | Probe E — CDN lag |
| CDN lag (C − E разность) | ~1713ms | ~408ms | разные условия |

Вывод: Gattaca 2.4ms стабилен. WSS warm (115ms) в 48x медленнее → удаление подтверждено.  
В production с asyncio.wait(FIRST_COMPLETED): total_parallel_ms **721ms → ~3ms**.

**Архитектурные решения oracle timing (2026-06-03):**

| Проблема | Решение |
|----------|---------|
| CDN soft-block (curr-4 heuristic) | Receipt-based confirmation: `receipt != None` = provably committed, NO offset magic |
| Cluster 1 — 80% early fires | GATE12b + oracle_pending gate + receipt path |
| Cluster 2 — 15–20ms gap vs competitor | PRE_EVENT_FIRE_FAST_LANE Phase 0: fires T=0ms via Gattaca EL (same block as oracle) |
| oracle_confirmed routing | `oracle_confirmed=True` пропускает GATE10a для Phase 2 → нет conflict с Phase 0 |
