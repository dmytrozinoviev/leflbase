# Compound v3 (Comet) Pipeline — Full Schema

> Составлено: 2026-06-18 | Протокол-адаптер #2 поверх общего движка V3 (Phase B).
> Основано на: `core/adapters/compound_adapter.py`, `services/compound_*`, `workers/compound_*`,
> `core/gates/`, `services/rpc_protocol_pool.py`, `cache/comet_price_cache.py`.
> Парный документ: `AAVE_PIPELINE_FULL_SCHEMA.md` (адаптер #1). Инциденты/дизайн: `docs/miltiprotocols/`.

> **ИНВАРИАНТ #1 — Aave НЕ ТРОГАЕМ.** Compound — ИЗОЛИРОВАННЫЙ пайплайн: свои воркеры, кэши,
> RPC-инстанс, кошельки. Общий (протокол-агностичный) только хот-пасс исполнения: `sniper_broadcast`
> (`_fire_async_coro`), `operator_pool` (nonce), `kill_switch`, Timeboost/Kairos. Compound НИКОГДА
> не пишет в Aave `borrowers_queue`/`watchlist`/`breakdown`.

---

## 0. Быстрый справочник — слой → компонент → RPC

```
СЛОЙ          КОМПОНЕНТ                         RPC / ИСТОЧНИК
──────────────────────────────────────────────────────────────────────────────
DISCOVERY     compound_subgraph_sync (24h)      The Graph GraphQL (Messari), без RPC
              compound_discovery (poll 30s)     rpc_logs_pool HIGH (getLogs Withdraw/Absorb/Supply)
              compound_ws_discovery (push)       WS_ORACLE (Lava WSS) → eth_subscribe Withdraw
              compound_deep_backfill (one-off)   rpc_logs_pool LOW (история Comet, backstop)
              active_borrowers фильтр            rpc_protocol_pool (borrowBalanceOf>0)

COLD/REFRESH  compound_scan_worker (тиры)        rpc_protocol_pool (aggregate3 50/batch)
              compound_attack_refresh (8s)       get_attack_w3() — Lava keep-alive (ВНЕ throttle)
              comet price sampling (раз/loop)    rpc_protocol_pool (Comet.getPrice)

WARM          compound_hf_worker (price-driven)  IN-MEMORY (PRICE_UPDATE → compute_live_hf)
              price_worker (общий с Aave)         WS_ORACLE Lava → oracle_price_cache/price_cache

HOT GATE      compound_gate.try_execute_compound IN-MEMORY (compute_live_hf) + SafetyGateFloor
              B9 on-chain confirm (borderline)   get_confirm_fetcher → arb1 CDN (~34ms, timeout 250ms)

BROADCAST     _fire_async_coro (ОБЩИЙ с Aave)    RPC_EXEC_PRIMARY (arb1-секвенсор ~2ms) + Kairos EL ★
              цель TX                            FlashLiquidatorProtocol 0x605E4269… (OP=6/13)
```

---

## 1. Рынки и константы (Comet on Arbitrum)

| Рынок | Comet | База | Залоги | liquidationFactor |
|-------|-------|------|--------|-------------------|
| USDC  | `0x9c4ec768c28520B50860ea7a15bd7213a9fF58bf` | USDC (6 dec) | WETH, WBTC, ARB, GMX | 0.07 |
| WETH  | `0x6f7D514bbD4aFf3BcD1140B7344b32f063dEe486` | WETH (18 dec)| wstETH, rETH | 0.03 |

**liquidateCollateralFactor (LCF, on-chain verified 2026-04-16):** WETH 0.880, WBTC 0.850,
ARB 0.800, GMX 0.750, wstETH 0.930, rETH 0.930. **storeFrontPriceFactor:** per-market on-chain,
дефолт 0.5. Deploy-блоки: USDC 127101886, WETH 224809660 (USDC.e `0xa5ed…` блок 87335299 — НЕ наш).

Источник: `services/compound_positions_fetcher.py` (COMPOUND_MARKETS, COLLATERAL_ADDRESSES,
_LIQUIDATE_COLLATERAL_FACTORS). Контракт ликвидации: FlashLiquidatorProtocol
`0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70` (owner=Ohio, 4 compound-оператора, $10 ETH на _payKairos).

---

## 2. Модель HF и liq_price (нет нативного HF — Comet даёт isLiquidatable)

```
hf_equiv = Σ_i(coll_tokens_i × price_i × LCF_i) / (base_debt_tokens × base_price)
           — ликвидируем когда hf_equiv < 1.0 (структурно == Comet.isLiquidatable)

liq_price (multi-collateral, доминантный залог):
  others_lcf_value = Σ_{j≠dom}(coll_j_usd × LCF_j)
  required_dom_value = max(0, borrow_usd − others_lcf_value) / LCF_dom
  liq_price = required_dom_value / dom_tokens
```

`compute_live_hf(record, price_fn)` — пересчёт HF in-memory из кэшированного `colls_breakdown`
× свежих цен (без RPC). `_build_records` — гарды: bad-debt (нет залога), dust bad-debt, missing-price,
**on-chain isLiquidatable верификация для HF<1 кандидатов (fail-CLOSED — 2026-06-17)**.

### 2.1 B9-FIX — цена по фиду Comet, не Aave (2026-06-17)

Comet оценивает позицию СВОИМ priceFeed (`getAssetInfoByAddress(asset).priceFeed`), а не
Aave-агрегатором, что трекает движок (WETH в USDC-маркете: Comet `0xb2988bDA…` ≠ Aave `0xc1720A82…`).
Первый live-fire (HF=0.9998) ревертнул `Comet.NotLiquidatable()` (0xddeb79ba). Фикс (3 части):
- **порог** `COMPOUND_HF_EXECUTION_THRESHOLD=0.9997` (как Aave), не «< 1.0» впритык;
- **Comet-фид**: `cache/comet_price_cache.py` — basis-ratio (comet/наша цена), сэмплится
  `read_comet_prices` (Comet.getPrice, scale 1e8) раз/loop в scan-воркере; гейт берёт real-time
  oracle-цену и rebase'ит в Comet-базис. set_comet_price: comet-цена пишется всегда; ratio из нашей
  цены только если в 2× от comet (холодный $1 не травит basis);
- **on-chain confirm**: `Comet.isLiquidatable(borrower)` перед выстрелом (быстрый arb1 ~34ms,
  timeout 250ms, fail-open т.к. Kairos revert бесплатен; только в borderline-зоне HF∈(0.995, 0.9997)).

---

## 3. Discovery (3 слоя — паритет с Aave)

Census = таблица `protocol_borrowers` (protocol='compound'), которую сканирует scan-воркер.
Источник 4 механизма (idempotent upsert'ы → перекрытие безопасно):

### 3.1 compound_subgraph_sync (ГЛАВНЫЙ — ежедневный полный импорт)
`services/compound_subgraph_sync.py`. Messari "Compound V3 Arbitrum" subgraph
(`COMPOUND_THEGRAPH_SUBGRAPH_ID=5MjRndNW…Jt71SR`, верифицирован: индексирует до головы цепи).
Запрос: `positions(side:BORROWER, balance_gt:0, market_in:[наши 2 рынка])` → `account.id`,
пагинация по `id_gt`, dedupe. `market_in` выведен из COMPOUND_MARKETS (comet+base). Без RPC
(только HTTPS), reuse `THEGRAPH_API_KEY`. Интервал 24ч. Census самозалечивается (закрывает
деградацию покрытия). Прогон: 4185 заёмщиков/4.3с. State key `compound_subgraph_sync_last_run`.

### 3.2 compound_discovery (поллер 30s — baseline + eviction)
`services/compound_discovery.py`. `rpc_logs_pool` HIGH, оба Comet каждые 30с:
- **Withdraw** (= «занять» в Comet) → новые кандидаты, фильтр `active_borrowers` (borrowBalanceOf>0);
- **AbsorbDebt** → `mark_protocol_borrower_inactive` + `evict_borrower` (ликвидирован);
- **SupplyCollateral** → evict (HF улучшился).
Оглядка на старте ~1ч (14400 блоков).

### 3.3 compound_ws_discovery (real-time push)
`services/compound_ws_discovery.py`. `WS_ORACLE` (Lava WSS) → `eth_subscribe("logs")` на Withdraw
по обоим Comet → новые заёмщики мгновенно (вместо 30с лага). Debounced flush (буфер ≥20 или 10с)
→ `active_borrowers` фильтр + bulk upsert. HTTP-поллер остаётся baseline'ом.

### 3.4 compound_deep_backfill (one-off backstop)
`compound_discovery.compound_deep_backfill_worker`. Полный исторический Withdraw-скан от
deploy-блока до головы, chunked, progress-saved (`compound_deep_backfill_block`/`_done`), `rpc_logs_pool`
LOW. **Пропускается** когда subgraph активен И census≥500 (дорогой скан не нужен). Для no-API-key.

`db.upsert_protocol_borrowers_bulk` — bulk-вставка census одной транзакцией.

---

## 4. Refresh-пайплайн (паритет с Aave: тиры + attack + near-liq + emergency + WARM)

### 4.1 compound_scan_worker — тиринг + admission (COLD)
`workers/compound_scan_worker.py`, scheduler tick 5с. Тиры по onchain_hf (mirror Aave):
```
HOT        (hf < 1.02)         → 30s
MAINTAINED (1.02 ≤ hf < 1.10)  → 70s
OBSERVATION(1.10 ≤ hf < 1.30)  → 1800s
near-liq accel (hf < 1.005)    → 5s     (COMPOUND_NEAR_REFRESH_SEC)
emergency/watchdog (age>300s)  → форс-refresh независимо от тира (как Aave Gate-9)
admission  (census не в watchlist) → 300/loop ротирующий скан → публикует HF<1.30
```
Каждый refresh: `fetch_multi_user_positions` (rpc_protocol_pool, aggregate3 50/batch) → `_publish`
(Position в `compound_watchlist`, record в `compound_record_cache`, **precompute pre_calldata**,
`compound_asset_index` для не-доминантного залога) + `notify_update` при HF<1. Comet-цены сэмплятся
раз/loop (`_refresh_comet_prices` → comet_price_cache). **warmup-guard** `_prices_warm` (WETH sane) —
не строит записи на холодном кэше цен.

### 4.2 compound_attack_refresh — near-liq свежесть ~8с (ВНЕ throttle)
`services/compound_attack_refresh.py`. Аналог Aave `attack_window_refresh`. Каждые
`COMPOUND_ATTACK_REFRESH_SEC=8с` берёт near-liq из watchlist (onchain_hf<`COMPOUND_ATTACK_WINDOW=1.10`,
HF-ascending, cap 60), рефрешит on-chain через **выделенный keep-alive** `get_attack_w3()` (Lava→arb1,
НЕ throttled) → republish (onchain_hf/liq_price/colls/pre_calldata, liq_price_updated_at=now). Так
near-liq свежесть ~8с (vs 30с HOT тир) НЕ зависит от загрузки cold-ring админ-скана.

### 4.3 compound_hf_worker — WARM (price-driven wake)
`workers/compound_hf_worker.py`. Подписка `PRICE_UPDATE`: на тик любого Comet-актива пересчитывает
HF in-memory (`compute_live_hf`, <50ms) для затронутых позиций (через `compound_asset_index` — ловит
движение НЕ-доминантного залога) и будит снайпер (`notify_update`) при HF<`COMPOUND_WAKE_HF=1.005`.

---

## 5. Gate Chain — `compound_gate.try_execute_compound`

Вызывается из `sniper_loop._scan_loop` через `adapter.try_execute(...)` (диспетч по pos.protocol).
Все проверки in-memory кроме опц. on-chain confirm.

```
═══════════════════════════════════════════════════════════════════════════════
0. EXEC GUARDS
   is_executing(borrower) → skip
   _get_cooldowns()[borrower] > now → skip (per-borrower cooldown после revert)
   record = compound_record_cache.get(borrower); None → skip

1. ТРИГГЕР (две ветки)
   (ORACLE)  hf_oracle = compute_live_hf(record, comet_basis_price_fn)   ← B9 fix#2: фид Comet
             fire_oracle = hf_oracle < HF_EXECUTION_THRESHOLD(0.9997) AND ws_lead(dom) ≤ 0
   (SWEEPER) onchain_hf<1 AND age(onchain_hf_at) ≤ 35s AND hf_live_any < 1.01
   not (fire_oracle or fire_sweeper) → skip
   trigger_reason = compound_oracle | compound_sweeper

2. ── SafetyGateFloor.check (core/gates/) ── общий слой для НЕ-Aave (Инвариант #1)
   ① circuit_breaker (per-borrower not_liq 4/60s→5min, 6/6h→1h; contract_revert; swap_oog;
      revert 6/120s) + PROTOCOL-GLOBAL 10/60s→5min (кросс-заёмщиковый залп)
   ② warmup — engine_warm() (WETH comet-цена сэмплена) иначе skip
   ③ price-seeded/fresh — comet_price_cache свежий И is_sane(confirmed_price) (Gate 12b-аналог;
      холодный $1 / cold-start блокируется)
   ④ price-sanity — границы правдоподобия (WETH∉[100;100k], стейбл∉[0.5;2])
   ⑤ stale (не sweeper) — liq_price_updated_at age ≤ 120s (Gate 9-аналог)
   не ok → skip с логом причины

3. ЭКОНОМИКА
   est_profit = _estimate_profit_usd(record); < max(eff_min, COMPOUND_MIN_PROFIT_USD=3.0) → skip
   operator is None → skip

4. CALLDATA (presign)
   pre_calldata из record если age ≤ COMPOUND_PRECALLDATA_MAX_AGE_SEC(30s), иначе build_liquidation

5. ── B9 on-chain confirm (borderline only) ──
   if trigger_hf > COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR(0.995):
     get_confirm_fetcher().is_liquidatable_now(borrower)  ← arb1 CDN keep-alive ~34ms, timeout 250ms
     == False → skip (Comet сам решает → нет NotLiquidatable revert); None(RPC err)/timeout → fail-open

6. FIRE
   try_claim(borrower) → allocate_nonce_for(operator) → sign → _fire_async_coro (ОБЩИЙ broadcast)
   exec_path = protocol_compound, оператор = свой compound-кошелёк (op_pool lane)
```

`SafetyGateFloor` (`core/gates/safety_floor.py`) + seam `SafetyGateProvider` (реализует CompoundAdapter:
confirmed_price=comet-basis, price_is_fresh, engine_warm, position_fresh). `circuit_breaker.py` фидится
из `receipt_collector` compound-guarded хуком (`path.startswith("protocol_")` → Aave no-op).

---

## 6. Calldata — `compound_adapter.build_liquidation`

`liquidateCompoundMulti` (OP=13) когда ≥2 значимых залога (≥`COMPOUND_MULTI_MIN_PER_ASSET_USD=500$`),
иначе `liquidateCompound` (OP=6). Для каждого залога:
```
discount = storeFront × (1 − LCF);  flash_usd = coll_usd × (1 − discount) × 1.02
flash_raw = flash_usd / base_price × 10^base_dec;  min(flash, borrow×1.005)  ← не флешим больше долга
swap_path = profit_router.select_best_route(coll→base);  min_collateral_wei = 0.95 × expected
```
Цель TX = `adapter.contract_address` (FlashLiquidatorProtocol 0x605E4269). encode через
`analysis/calldata_encoder.encode_liquidate_compound[_multi]` (хардкод keccak-селекторы).

---

## 7. RPC-топология

### 7.1 rpc_protocol_pool — ТОЧНАЯ копия Aave rpc_cold_pool (отдельный инстанс)
`services/rpc_protocol_pool.py`. ИДЕНТИЧНАЯ конфигурация, но отдельный throttle-state («свой движок»
для провайдеров):
```
порядок (== rpc_cold_pool): arb1[1] PRIMARY → Lava → Tenderly → AllThatNode → publicnode →
  blastapi → nodies → QuickNode → dRPC-key → Nodereal → Infura → Dwellir → Dwellir-2 → Ankr (14)
throttle: 3 req/s (PROTOCOL_POOL_RPS); cooldown 60s / auth 1800s / arb1=120s
get_protocol_w3 / on_protocol_429 / acquire_protocol_slot  (API == rpc_cold_pool)
```
Использует: compound fetcher (refresh/admission aggregate3), comet price sampling, active_borrowers,
B9 confirm-фетчер (отдельный, skip_throttle, arb1 CDN keep-alive).

### 7.2 get_attack_w3 — выделенный keep-alive для attack-рефреша (ВНЕ throttle)
EXACT mirror `attack_window_refresh_worker`: PRIMARY Lava (`RPC_LAVA`, 163ms) → FALLBACK arb1 CDN
(`RPC_NATIVE`), timeout (3,4). Не дёргает throttle → near-liq свежесть не голодает при админ-бёрсте.

### 7.3 Discovery getLogs — rpc_logs_pool (общий, как Aave)
compound_discovery + deep_backfill используют `rpc_logs_pool` (HIGH для поллера, LOW для backfill).

### 7.4 Исполнение — ОБЩЕЕ с Aave (секвенсор-нативный)
`compound_gate` → `_fire_async_coro` (`workers/sniper_broadcast`) — тот же код, что у Aave:
`RPC_EXEC_PRIMARY` (arb1-секвенсор ~2ms RTT Ohio) + Kairos Express Lane (PRIMARY, pay-per-success,
revert бесплатен). Compound-fires идут `rpc=gattaca_el`.

---

## 8. Кошельки / nonce / кэши

- **Операторы:** 4 выделенных Compound-кошелька (`0x02b10d9F`/`0xf24a1bfF`/`0x16a8bF8c`/`0xa328cc63`),
  addOperator'нуты на FLP, в op_pool (nonce-изоляция). Compound НИКОГДА не использует Aave primary.
  ⚠ газ тонкий (~$0.88/кошелёк) — пополнять `scripts/fund_compound_wallets.py`.
- **Кэши (изолированы):** `compound_watchlist` (Position по collateral_symbol), `compound_record_cache`
  (fetcher-записи + pre_calldata), `compound_asset_index` (актив→заёмщики, не-доминантный залог),
  `comet_price_cache` (Comet-цены + basis-ratio).
- **DB:** `protocol_borrowers` (protocol='compound'); `execution_attempts.path='protocol_compound'`.

---

## 9. main.py — порядок запуска (gated на "compound" ∈ SUPPORTED_PROTOCOLS)

```
registry.init_adapters() → ADAPTERS registered 'compound' → 0x605E4269 (4 wallets в op_pool)
rpc_protocol_pool.log_provider_map()
discovery:  compound_discovery (poll) | compound_subgraph (24h) | compound_deep_backfill (one-off) | compound_ws (push)
refresh:    compound_refresh (тиры+near-liq+emergency) | compound_attack (8s keep-alive) | compound_hf (WARM)
```

---

## 10. Отличия от Aave (что НЕ переносим — протокол-специфика)

| Aave | Compound |
|------|----------|
| corr-pair LST ratio (Gate 11), Balancer 0% FL, SVR/DualAggregator applied-price (Gate 12s), availability/pool-depth | НЕ применимо / не реализовано (Comet — простая absorb-модель, Aave FL 0.09%) |
| 16-звенная `_try_execute_aio` | тонкий `compound_gate` + общий `SafetyGateFloor` (универсальные защиты) |
| liq_price freshness через attack_refresh (arb1 keep-alive) | то же (compound_attack_refresh, Lava keep-alive) |

---

## 11. История / инциденты

- **B9-FIX** (2026-06-17): NotLiquidatable borderline — порог 0.9997 + Comet-фид + on-chain confirm.
  `docs/miltiprotocols/2026-06-17_COMPOUND_COLDSTART_FALSE_FIRE_INCIDENT.md` (раздел B9).
- **Cold-start залп** (2026-06-17): WETH~$1 на прогреве → ложный HF≈0 → залп reverts. Лечится
  `SafetyGateFloor` (warmup/price-sanity/circuit-breaker) + fail-CLOSED verify + warmup-guard +
  фикс engine_warm (set_comet_price не травится холодной ценой).
  `docs/miltiprotocols/2026-06-17_SHARED_SAFETY_GATE_LAYER_DESIGN.md`.
- **Discovery + refresh + RPC паритет** (2026-06-18): этот документ. Commit `f8eb18a1`.
