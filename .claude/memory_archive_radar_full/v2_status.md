# V2 Implementation Status
Last updated: 2026-03-06 (session 6)

---

## ROADMAP — Стадии развития

| Stage | Название | Статус |
|-------|----------|--------|
| 1 | Borrow Scanner | ✅ ГОТОВО |
| 2 | Position Monitor + Profit Engine + Execution | ✅ ГОТОВО |
| 3 | Event-Driven Engine (WebSocket AnswerUpdated) | ✅ ГОТОВО |
| 4 | HF Predictor + Attack Mode + Batching | ✅ ГОТОВО |
| 5 | Oracle Prediction (mempool decode) | ⬜ НЕ НАЧАТО |
| 6 | Mempool Liquidation Detection (front-run) | ⬜ НЕ НАЧАТО |
| 7 | MEV Bundles (private relay) | ⬜ НЕ НАЧАТО |

**Текущий уровень: Stage 4. Бот конкурентен на уровне реактивной ликвидации.**
После Stage 3–4: 1–5 ликвидаций/день
После Stage 5–7: 5–50 ликвидаций/день

---

## ЧТО РЕАЛИЗОВАНО (Stage 1–3 + часть 4)

- `config.py` — всё: COLLATERAL_WHITELIST, DEBT_TOKENS, CHAINLINK_FEEDS, MULTI_HOP_PATHS, get_swap_path_info(), HF_ATTACK_THRESHOLD=1.01, GAS_MULTIPLIER_NORMAL=1.2, GAS_MULTIPLIER_ATTACK=3.0, WS_RPC_URL, POSITION_REFRESH_INTERVAL=300
- `cache/` — price_cache (из CHAINLINK_FEEDS, 5 активов), watchlist_cache, position_cache (attack_mode slot), liquidation_index (heapq+dict), gas_cache, execution_state
- `queues/` — borrowers_queue, positions_queue, opportunity_queue (PriorityQueue + timeout)
- `analysis/` — liquidation_math, profit_simulator (multi-hop aware), candidate_pruner, calldata_encoder (`encode_liquidate()` pure Python), opportunity (attack_mode + calldata), scorer (6-comp)
- `services/aave_hf_fetcher.py` — Multicall3 batch getUserAccountData × N → 1 RPC
- `services/aave_positions_fetcher.py` — Multicall3 batch: 1 getUserAccountData + 11 getUserReserveData → 1 RPC (было 12 sequential)
- `services/borrow_scanner.py` — Borrow events, персистирует last_block
- `workers/price_worker.py` — WebSocket AnswerUpdated push (~50ms) + HTTP polling fallback + reconnect loop
- `workers/gas_worker.py` — w3.eth.gas_price каждые 15 сек
- `workers/hf_worker.py` — HF = price / liq_price (O(1), без RPC) → HF_BATCH event
- `workers/hf_batch_worker.py` — Multicall3 batch HF → watchlist + positions_queue
- `workers/position_breakdown_worker.py` — 1 multicall/borrower → Position → watchlist + index + DB
- `workers/decision_worker.py` — profit sim, scorer, single/multi-hop swap path, attack_mode flag, DB persist
- `workers/execution_worker.py` — on-chain pre-check + dynamic gas (live w3.eth.gas_price) + attack mode gas×3 + _withdraw()
- `workers/position_refresh_worker.py` — re-queue watchlist заёмщиков каждые 5 мин
- `core/` — event_bus, event_types, kill_switch (KILL_EVENT + KillSwitch)
- `db/` — schema.sql (6 таблиц), database.py (полный CRUD)
- `contracts/src/FlashLiquidator.sol` + `abi/FlashLiquidator.json`
- `main.py` — validate_config → db.init_db → bootstrap_watchlist() → 9 воркеров
- **Контракт: `0x6c338Ad0E0A51bE302bcC993859767a36b7B5Df5` (Arbitrum One)**

---

## ОСТАЁТСЯ СДЕЛАТЬ

### Stage 4 — ГОТОВО ✅
- [x] Prebuilt calldata: `encode_liquidate()` в decision_worker → `Opportunity.calldata`; execution_worker строит raw tx dict (nonce → sign → send)

### Stage 5 (FUTURE)
- [ ] Mempool oracle prediction: pending tx → decode calldata → extract new price → recompute HF заранее

### Stage 6 (FUTURE)
- [ ] Mempool liquidation detection → front-run чужой liquidationCall

### Stage 7 (FUTURE)
- [ ] MEV bundles: Flashbots, bloXroute, builder0x69, Titan, Beaverbuild (multi-relay, bundle sim, gas ×2/×3/×4)

### Infrastructure (FUTURE)
- [ ] Multi-RPC (execution + event + mempool), failover
- [ ] Bare metal сервер Frankfurt/Amsterdam
- [ ] Мониторинг + Telegram alerts

---

## КОНТРАКТ
- Address: `0x6c338Ad0E0A51bE302bcC993859767a36b7B5Df5` (Arbitrum One)
- ABI: `liquidation_engine_v2/abi/FlashLiquidator.json`
- Функция: `liquidate(borrower, collateral, debt, debtAmount, swapPath, minProfitWei)`

## ЗАПУСК
```bash
cd liquidation_engine_v2 && cp .env.example .env && python main.py
```
