# 2026-06-17 — Фаза B: CompoundAdapter (Comet v3) на мультипротокольном слое

> **Статус:** ✅ КОД ГОТОВ и проверен (suite 223/2, Aave байт-идентичен, Compound **dormant**).
> Остаётся go-live (gated на пользователя): seed census → `SUPPORTED_PROTOCOLS += compound` →
> газ на кошельки → деплой+restart.
> **Контекст:** `liquidator_market_analysis/arbitrum/STRATEGY_DECISION.md`, Фаза A
> (`2026-06-17_PHASE_A_PROTOCOL_ADAPTER_LAYER.md`).
> **Ветка:** `feat/phase-b-compound`.

Compound v3 (Comet) — второй протокол на едином движке через слой `ProtocolAdapter`.
В отличие от Aave (strangler-fig обёртка над боевым кодом), Compound реализован с нуля
против 4 швов адаптера, **переиспользуя протокол-агностичный хот-пасс** (sniper broadcast,
wallet/nonce, kill-switch, RPC-пулы, Timeboost). Решение по архитектуре: **изолированный
feeder + полный порт v2** (read-модель/calldata из боевого `liquidation_engine_v2/protocols/
compound_adapter.py` — берём как код, в рантайме v3 связей с v2 НЕТ).

---

## Что сделано (файлы — все additive)

### B1 — Comet read-model: `services/compound_positions_fetcher.py`
Порт read-side боевого v2-адаптера, интерфейс 1:1 с `AavePositionsFetcher`
(`fetch_user_positions` / `fetch_multi_user_positions`, raise на отказе aggregate3 → ротация RPC):
- 2 Comet-рынка: **cUSDCv3** `0x9c4ec768…`, **cWETHv3** `0x6f7D514b…`.
- HF-эквивалент `Σ(coll_i × price_i × LCF_i) / (borrow × basePrice)` через Multicall3
  (`borrowBalanceOf` + `collateralBalanceOf×M`, 50 заёмщиков/aggregate3).
- **Корректная multi-collateral liq_price** (изоляция доминантного залога — наивная
  `coll_price/hf` стреляет слишком рано).
- Гарды: bad-debt (нет залога), dust bad-debt (liq_price > price×100), missing-price
  (HF занижен → пропуск ложного liq), **on-chain `isLiquidatable()`-верификация** HF<1
  кандидатов (cold-pool колл-балансы бывают устаревшими → ложный HF<1).
- LCF (`WETH=0.88, WBTC=0.85, ARB=0.80, GMX=0.75, wstETH/rETH=0.93`) и
  `storeFrontPriceFactor` — сверены on-chain (из v2, 2026-04-16).
- `active_borrowers(addresses)` — фильтр `borrowBalanceOf>0` для discovery (отсев поставщиков).

### B2 — `core/adapters/compound_adapter.py` + регистрация
4 шва `ProtocolAdapter`; `build_calldata` = порт v2 `build_liquidation_tx`:
- **single** `liquidateCompound` (OP) + **multi-bundle** `liquidateCompoundMulti` (≥2 залога —
  absorb тянет ВЕСЬ залог в резервы, single-entry оставил бы N-1 активов).
- Per-asset flash-sizing (`discount=SFP×(1−LCF)`, +2% буфер, cap по borrow) и slippage-гарды
  (`minCollateral` = 95% ожидаемого).
- Регистрируется в `registry._FACTORIES`; **строится только если `compound` ∈
  `SUPPORTED_PROTOCOLS`** → дефолт `["aave"]` не меняет рантайм.
- Compound-константы в `config.py` (`COMPOUND_WATCHLIST_HF_THRESHOLD=1.30`,
  `COMPOUND_MIN_DEBT_USD=200`, `COMPOUND_MIN_PROFIT_USD=3.0`, `COMPOUND_MULTI_*`,
  `COMPOUND_SCAN_INTERVAL_SEC=3`).

### B3 — изолированный feeder + discovery (Aave-safe)
- `cache/compound_record_cache.py` — изолированный store Comet-записи по заёмщику
  (у `Position` `__slots__` → данные для calldata-гейта нельзя положить на Position;
  **0 правок общего `Position`, 0 связи с Aave-путём**).
- `workers/compound_scan_worker.py` — feeder: census (DB `protocol_borrowers`) →
  `fetch_multi_user_positions` → `Position(protocol="compound")` в **изолированный
  `compound_watchlist`** (см. B6, + record-cache). Восстановившихся/закрытых evict'ит,
  при liquidatable будит снайпер `notify_update(coll_symbol)`. **Aave watchlist/queue/breakdown
  НЕ трогает.**
- `services/compound_discovery.py` — один daemon на оба Comet через `rpc_logs_pool`:
  `Withdraw(base)` (акт займа, фильтр `borrowBalanceOf>0`) → census; `AbsorbDebt`
  (ликвидирован) → mark_inactive + evict; `SupplyCollateral` (добавил залог) → evict.
  Стартовый lookback ≈1ч.

### B4 — per-protocol contract routing + fire-lanes
**Свёрнут в B5**: обеспечено Фазой A. Compound TX идёт на `adapter.contract_address`
(`0x605E4269…` FlashLiquidatorProtocol, OP=6/13), подписывается **выделенным**
op_pool-кошельком (`_pick_protocol_lane` → 4 compound-кошелька, **никогда не Aave primary** →
раздельный nonce). `hot_main` регистрирует их в op_pool при enable.

### B5 — Compound trigger-gate: `workers/compound_gate.py`
Шов 3 (`CompoundAdapter.try_execute` → `try_execute_compound`):
- **Триггер (MVP):** свежее on-chain `isLiquidatable`-подтверждение от feeder
  (`pos.onchain_hf<1`, возраст ≤ `COMPOUND_SCAN_INTERVAL×3≈9с`) — авторитетный сигнал Comet.
- Гарды: `is_executing`, per-borrower cooldown (общий `receipt_collector`), наличие record,
  cheap profit-estimate ≥ `COMPOUND_MIN_PROFIT_USD` (хард-бэкстоп — `min_profit_wei` в calldata).
- Fire: `try_claim` → op_pool nonce выделенного кошелька → подпись на `self.contract_address` →
  общий `_fire_async_coro` (multi-path broadcast). Путь `protocol_compound`.
- Gas: 800k single / +250k за доп. залог, cap 2.5M.
- Подключён в `main.py` под `if "compound" in SUPPORTED_PROTOCOLS` (dormant по умолчанию).

---

## Проверка
- Локальный venv: `import main` OK, pytest **223 passed / 2 failed** (те же pre-existing
  TestHappyPath DRY_RUN — Aave не тронут).
- Регистрация: `[ADAPTERS] registered 'compound' → contract 0x605E4269…`, 4 выделенных кошелька,
  `primary=—` (только op_pool).
- Calldata: single `42868ffa`/388B, multi `74eb1436`/932B.
- **Сквозной гейт (DRY_RUN):** `[DRY_RUN] FIRE compound … onchain_hf=0.9500 est_profit=$297
  → 0x605E4269… [protocol_compound]` → True; устаревшее подтверждение → False (триггер-гард).

### B6 — полная изоляция watchlist (Опция B)
**Проблема (найдена до go-live):** тёплые/холодные Aave-воркеры **не протокол-aware** (0 проверок
`protocol`). Если Compound-позиции класть в **общий** `watchlist_cache`, то:
- `position_refresh_worker` (итерирует сырой watchlist) гонит compound-заёмщика в Aave-breakdown →
  `AavePositionsFetcher` → `[]` → `mark_inactive` → **evict** → война евикций с feeder;
- `attack_window_refresh_worker` зовёт Aave `getUserAccountData` на не-Aave заёмщике → мусор/zombie-evict.

**Решение (Опция B — полная изоляция, 0 правок Aave-воркеров):**
- `cache/compound_watchlist.py` — **отдельный** watchlist (структура/локинг зеркалят `watchlist_cache`).
  Feeder — единственный писатель, владеет всем refresh'ем Compound. Aave-воркеры его не видят.
- `sniper_loop._scan_loop` дополнительно итерирует `compound_watchlist` по разбуженному активу →
  `get_adapter_for(pos).try_execute` (тот же протокол-aware диспетч). Блок под флагом
  `_COMPOUND_ACTIVE = "compound" in SUPPORTED_PROTOCOLS` → при Aave-only **0 overhead, Aave байт-идентичен**.
- Feeder будит снайпер `notify_update(coll_symbol)` только при свежем liquidatable (не спамит).

### B7 — тиринг COLD-рефреша + admission (паритет с Aave position_refresh_worker)
`compound_scan_worker.py` переписан с плоского скана на **HF-тиры** (вместо ≈60с/весь census):
- HOT (`hf<1.02`) → 30с · MAINTAINED (`1.02–1.10`) → 70с · OBSERVATION (`1.10–1.30`) → 1800с;
- **admission**: ротационный дешёвый скан непривотчленного census → новые at-risk в watchlist;
- каждый рефреш: свежие liq_price/colls/`base_debt_tokens`/`onchain_hf` + **presign calldata** в record
  + asset→borrowers индекс. Нагрузка на общий cold-pool ограничена (cap+тиры), near-liq всегда свежий.

### B8 — WARM `compound_hf_worker` (price-trigger in-memory HF, паритет с Aave hf_worker)
`subscribe(PRICE_UPDATE)` → на тик любого Comet-актива пересчитывает Comet HF **в памяти**
(`compute_live_hf`: Σ coll×price×LCF / borrow из record-cache, без RPC) для затронутых позиций по
`compound_asset_index` (покрывает и НЕ-доминантный залог, который dominant-bucket снайпера пропустил бы)
→ будит снайпер `notify_update` при `hf<1.005`. Латентность <50мс.

### B9 — продакшн `compound_gate` (oracle-confirmed + presign)
Триггер как у Aave-oracle-gate (Comet читает тот же Chainlink):
- **(1) ORACLE** — oracle-confirmed live HF<1.0 (`compute_live_hf(get_oracle_price)` + `ws_lead≤0` через
  oracle_tx_worker) — real-time, без per-fire RPC;
- **(2) SWEEPER** — свежий on-chain `isLiquidatable` от refresh-воркера (`pos.onchain_hf<1`, age≤35с) с
  live-HF sanity-чеком (восстановившаяся цена не выстрелит по устаревшему флагу);
- **presign**: использует precomputed calldata из record (rebuild только если устарел) → fire только подписывает.
Оба пути проверены DRY_RUN-fire (`compound_oracle` и `compound_sweeper`).

## Серверная валидация (DRY_RUN, без трат, без рестарта прод-движка)
Additive-файлы задеплоены в `/opt/radar` (radar НЕ перезапускался — LIVE Aave непрерывен,
uptime подтверждён). Census засеян из v2-БД: **3959 compound-строк** в v3 `protocol_borrowers`.
Изолированный харнесс `scripts/dryrun_compound_demo.py` (отдельный процесс):
- цены 10/10 фидов; census 3959; скан 600 заёмщиков за **9.2с** → **41 at-risk (HF<1.3)**, 0 liquidatable.
- корректные HF/liq_price/пары на реальных позициях: WBTC/USDC (HF=1.0235, $16.6k), wstETH/WETH,
  WETH/USDC, до $82k долга.
- 0 live-fire (норма: HF<1 позиции живут секунды; one-shot скан их не ловит — нужен непрерывный
  feeder каждые 3с). Сам fire подтверждён синтетическим DRY_RUN (`[DRY_RUN] FIRE compound … → True`).
- `SUPPORTED_PROTOCOLS` на сервере = `["aave"]` (Compound dormant; прод не затронут).
Скрипты: `scripts/seed_compound_census_from_v2.py`, `scripts/dryrun_compound_demo.py`.

## Связей с v2 в рантайме — НЕТ
Все импорты — модули v3 (`config`, `cache`, `services`, `analysis`, `web3`). Единственные
упоминания v2 — провенанс-комментарии (откуда взята модель). Код из v2 скопирован/портирован,
рабочий движок — только v3.

---

## 🔎 Находка по сбору заёмщиков (ответ на «не пропустили ли»)
- **В v3 механизма сбора Compound НЕ было** — таблица `protocol_borrowers` в активной
  `liquidation_engine_v3.db` пуста; никакой воркер её не наполнял. `protocol_state_worker` —
  только Aave. Мы корректно построили discovery, ничего не пропустив.
- **Готовый census эпохи v2** на сервере (`/opt/radar/db/liquidation_engine_v2.db` +
  `_recovered.db`): **compound 5324 (3959 активных)**, morpho 1743 (1738), euler 287.
  → **Seed v3-census из v2-БД** (одноразовая миграция данных, не рантайм-связь) даёт мгновенный
  тёплый старт вместо медленного передискаверинга; фетчер при скане валидирует/прунит устаревших.

---

## Осталось — go-live (gated на пользователя)
1. **Seed census:** импорт compound-активных из v2-БД → v3 `protocol_borrowers`.
2. **Enable:** `SUPPORTED_PROTOCOLS = ["aave","compound"]` в `config.py`.
3. **Газ:** ~0 ETH на 4 compound-кошельках (`0x02b10d9F`, `0xf24a1bfF`, `0x16a8bF8c`, `0xa328cc63`).
4. **Деплой** на Ohio + `restart` (маркер `[MAIN] Compound v3 feeder + discovery started`).
   Рекомендация: сперва прогон с `SNIPER_DRY_RUN` — увидеть реальный discovery/scan и
   `[DRY_RUN] FIRE compound …` без трат.

Далее: Фаза C (Morpho, OP=8 — census 1738 уже в v2-БД), D (Fluid feasibility-спайк), E (Fluid).
