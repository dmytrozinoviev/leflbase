---
name: project-v3-adapter-layer
description: "Phase A — слой ProtocolAdapter в v3 (мульти-протокол: Compound/Morpho/Fluid поверх Aave-движка)"
metadata: 
  node_type: memory
  type: project
  originSessionId: bb410794-069b-4850-b009-02b02834ab86
---

Пивот на DIRECT-рынки (план: liquidator_market_analysis/arbitrum/STRATEGY_DECISION.md).
Один движок + слой адаптеров; хот-пасс (sniper/broadcast/wallet/kill-switch/RPC/Timeboost)
протокол-агностичен и переиспользуется 100%. Протокол-специфика — 4 шва за `ProtocolAdapter`.

**Сделано (2026-06-17):**
- **A0** — `core/adapters/` (`base.ProtocolAdapter` ABC, `AaveAdapter` strangler-fig делегирует
  в существующий код, `registry`). Слот `Position.protocol` (default "aave"). Config:
  `SUPPORTED_PROTOCOLS`, `PROTOCOL_CONTRACTS`, `PROTOCOL_OPERATOR_KEYS`.
- **Кошельки** — у каждого протокола СВОИ ключи (env `<PROTO>_OPERATOR_KEY_N`), nonce-изоляция.
  Aave = PRIVATE_KEY + OPERATOR_KEY_1..4 (без изменений). Compound/Morpho → общий контракт
  `PROTOCOL_CONTRACT_ADDRESS=0x605E4269…` (НЕ 0xc0f5EB из старой памяти — .env авторитетен),
  Fluid → отдельный контракт. Плейсхолдеры дописаны в `.env` (строки ~142-171, пустые).
- **A1** — fetch+calldata через адаптер: 4 calldata-site → `get_adapter_for(pos).build_calldata`
  (1:1 делегат в `decision_worker._build_liq_calldata`); 3 fetcher-конструктора в breakdown →
  `get_adapter("aave").make_fetcher` (хардкод "aave" до protocol-tagged discovery в Фазе B).
  `main.py` зовёт `registry.init_adapters()` на старте. Aave БАЙТ-ИДЕНТИЧЕН.

- **A2** — per-protocol trigger-gate ДИСПЕТЧЕР (не перенос кода: oracle-гейты 10-16 в
  `_try_execute_aio` 2164 стр. переплетены ~40 ранними return, вырезать рискованно без
  2-го протокола). Абстракт `adapter.try_execute(borrower,pos,*a,**kw)`; AaveAdapter
  делегирует verbatim в `sniper_gates._try_execute_aio` (fn-ref кэширован). 4 call-site
  в `sniper_loop._scan_loop` → `get_adapter_for(pos).try_execute(...)`. ГРАНИЦА: `_scan_loop`
  = протокол-агностичная точка диспетча; `sniper_oracle` (pre_event/oracle-poll/CEX-fire,
  oracle_confirmed) оставлен прямым = Aave-Chainlink-домен (не-Aave туда не попадает);
  батч `liquidateManyBalancer` не тронут. Aave БАЙТ-ИДЕНТИЧЕН.

- **A3** — per-protocol fire-lanes. Адаптер: `primary_account` (shared-execution_state,
  только Aave = PRIVATE_KEY) + `pool_operators` (op_pool-линии = все кошельки минус primary).
  `registry.assign_operators` детектит primary по адресу PRIVATE_KEY. Новый
  `sniper_loop._pick_protocol_lane(pos, idx)`: Aave idx0→None(primary)/idx>0→KEY1..4 RR
  (БАЙТ-ИДЕНТИЧНО legacy `_pick_lane`, проверено idx0..6); не-Aave → только свои op_pool
  кошельки (никогда не Aave primary). hot_main регистрирует non-aave pool_operators в
  op_pool (no-op пока .env пуст). 3 call-site в _scan_loop переведены.

**Проверка:** локальный venv [[reference-v3-local-venv]], `import main` ОК, suite 223 passed
(2 pre-existing fail). **ФАЗА A ЗАДЕПЛОЕНА на Ohio 2026-06-17** (rsync + restart; лог
`[ADAPTERS] registered 'aave' pool_lanes=[KEY1..4]`, NRestarts=0, sniper здоров). Рантайм
Aave байт-идентичен. ⚠ при деплое: `systemctl start` на уже-активном сервисе = no-op —
нужен `restart` (иначе крутится старый main.py без init_adapters; проверять `[ADAPTERS]` в логе).

**On-chain провижининг сделан 2026-06-17:** 8 кошельков Compound-1..4/Morpho-1..4
`addOperator()`'нуты на `0x605E4269…` (owner-tx с Ohio при stop radar; verified operators()=True).
Ключи дописаны в СЕРВЕРНЫЙ `.env` (append-блоком, НЕ scp — scp затёр бы server-only
`ARB_RPC_RECEIPT`; бэкап `/opt/radar/.env.bak-20260617`). Остаётся только ГАЗ на 8 кошельков
(≈0 ETH) перед Фазой B.

**Контракты (проверено on-chain 2026-06-17):** активный main = **v19 `0x4bb56F8D…`** (Aave,
liquidate/Camelot/Fluid/Split/ManyBalancer; Compound/Morpho в нём НЕТ). Compound/Morpho =
отдельный **FlashLiquidatorProtocol `0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70`** (OP=6/13
liquidateCompound[Multi], OP=8 liquidateMorpho, OP=7 Euler) — задеплоен, owner=Ohio. Это
PROTOCOL_CONTRACT_ADDRESS в .env (старый `0xc0f5EB89…` из памяти/OHIO.md — более ранний
деплой, тоже наш). `abi/FlashLiquidator.json` (6 мая) УСТАРЕЛ, но hot-path кодирует
хардкод-keccak-селекторами (`analysis/calldata_encoder.py`), а json грузит только
`tg/bot.py` для `withdrawETH` (стабильна) → безвредно.

**Кошельки Compound/Morpho вставлены в ЛОКАЛЬНЫЙ .env (2026-06-17):** Compound-1..4
(0x02b10d9F/0xf24a1bfF/0x16a8bF8c/0xa328cc63), Morpho-1..4 (0x1C137093/0x3F41272b/
0xEdbd00e5/0x1cD78507). Ключи→адреса сверены. ⚠ .env ИСКЛЮЧЁН из деплоя → на сервере их НЕТ
(для Фазы A не нужны). Перед firing (Фаза B): (1) добавить в СЕРВЕРНЫЙ .env; (2) `addOperator()`
8 адресов на `0x605E4269…` (owner-tx); (3) газ — сейчас баланс ≈0 ETH. SUPPORTED_PROTOCOLS пока
["aave"] → эти ключи в рантайме ещё не используются (нет CompoundAdapter/MorphoAdapter-фабрики).

**Дальше — Фаза B (Compound).** Перед реальным firing не-Aave в `_scan_loop` нужно
дотянуть: (1) per-protocol `contract_addr` (сейчас в _scan_loop хардкод Aave-контракта —
TX не-Aave должна идти на adapter.contract_address); (2) protocol-tagged discovery →
borrowers_queue тег протокола → breakdown `get_adapter(borrower.protocol).make_fetcher`
(сейчас хардкод "aave"); (3) CompoundAdapter: fetch (Comet), gate (Comet feed), calldata
(absorb+buyCollateral OP=6/13). Контракт `0x605E4269…` (PROTOCOL_CONTRACT_ADDRESS).
Затем Фаза B (Compound), C (Morpho), D/E (Fluid). См. [[project-arbitrum-strategy-decision]].

---

**ФАЗА B (Compound) — LIVE на Ohio 2026-06-17.** `SUPPORTED_PROTOCOLS=["aave","compound"]`.
Полный пайплайн-паритет с Aave: discovery (`compound_discovery`: Withdraw→census /
AbsorbDebt+SupplyCollateral→evict) → тиринг-refresh (`compound_scan_worker` HOT30/MAINT70/
OBS1800 + admission 300/loop) → WARM HF (`compound_hf_worker` + `compound_asset_index`,
покрывает не-доминантный залог) → gate (`compound_gate`: ORACLE live-HF<1 при ws_lead≤0 +
SWEEPER on-chain isLiquidatable) → общий broadcast. ПОЛНАЯ изоляция: свой `compound_watchlist`/
`compound_record_cache` (Position имеет __slots__), 0 правок Aave-воркеров. Census 3959 (seed из
v2-БД). Read-модель `compound_positions_fetcher` (Comet HF=Σcoll×price×LCF/borrow, multi-coll
liq_price, isLiquidatable-верификация). Calldata: `liquidateCompound`(OP6)/`liquidateCompoundMulti`(OP13).

**🎯 ПЕРВЫЙ live-fire 2026-06-17 14:40**: borrower 0x879B3270 HF=0.9998 profit=$682 via Kairos
EL на 0x605E4269, op=0x02b10d9F → **REVERT**. РЕАЛЬНАЯ причина (реплей eth_call на parent-блоке):
revert data `0xddeb79ba` = **`Comet.NotLiquidatable()`** — `isLiquidatable()` вернул false в момент
absorb (НЕ конкурент/откат). Корень: гейт стрелял по `compute_live_hf < 1.0` ВПРИТЫК (без буфера)
по HF, реконструированному из **Aave-агрегаторов**, а Comet считает своим **отдельным** priceFeed
(USDC-маркет: WETH `0xb2988bDA…db406` ≠ движковый `0xc1720A82…879B1`). На HF=0.9998 (2 bps) расхождение
фидов переворачивает вердикт. Это Compound-аналог до-Plan-14 Aave-проблемы.

**B9-FIX (2026-06-17, эта сессия) — 3 фикса, провалидированы вживую:**
- **(1) порог-маржа:** `config.COMPOUND_HF_EXECUTION_THRESHOLD=0.9997` (как Aave), гейт стреляет при
  `hf_oracle < 0.9997`, не `< 1.0`.
- **(2) Comet-фид вместо Aave:** `cache/comet_price_cache.py` (basis-ratio comet/ours) +
  фетчер `_ensure_price_feeds`/`read_comet_prices` (getAssetInfoByAddress.priceFeed →
  `Comet.getPrice`, scale 1e8); `compound_scan_worker._refresh_comet_prices` сэмплит раз/цикл.
  Гейт: `hf_oracle = compute_live_hf(record, _comet_basis_price_fn)` — real-time oracle reading,
  rebased в Comet-базис.
- **(3) on-chain confirm:** `fetcher.is_liquidatable_now()` (изолир. protocol-pool, skip_throttle) —
  eth_call `Comet.isLiquidatable` ПЕРЕД `try_claim`; False→skip. Fail-OPEN на RPC-ошибке (Kairos
  pay-per-success → revert бесплатен). `config.COMPOUND_ONCHAIN_CONFIRM=True`.
  Валидация: `isLiquidatable(0x879B…)` сейчас=False, Comet WETH=$1752.6 vs движок $1751.55 → fix#3
  отсёк бы fire, fix#2 не разбудил бы. baseline 223/2, Aave не тронут. **✅ ЗАДЕПЛОЕНО на Ohio
  2026-06-17 15:15 UTC** (rsync+restart, NRestarts=0, чистый boot, ADAPTERS aave+compound, COMPOUND_REFRESH
  крутится watchlist 19→64, 0 traceback/import-ошибок, Aave/sniper здоровы).
- **B9-FIX latency-доводка (та же сессия, задеплоено 15:29):** замер показал, что confirm через
  protocol cold-пул (Tenderly) = **med ~1000ms** — недопустимо в hot-path. Перенацелен на **arb1 CDN
  = ~34ms** (sequencer/exec_primary reads запрещены MethodUnavailable; rpc_warm 54-180ms). Confirm-фетчер
  теперь строит свой Web3 на `config.RPC_NATIVE` с timeout `COMPOUND_CONFIRM_TIMEOUT_MS=250` (fail-open).
  + **borderline-only:** confirm зовётся ТОЛЬКО при `trigger_hf > COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR=0.995`
  (пограничная зона, где расхождение фидов может перевернуть); глубоко-sub-1 стреляет на полной скорости
  без RPC. Итог latency: deep-fire = как был (~14-60ms send), borderline-fire = +~34ms (cap 250ms).
  Init confirm-фетчера 133ms одноразово на 1-м fire.

**Контракт FLP `0x605E4269` (верифицирован on-chain 2026-06-17):** 12357 байт, селекторы OK,
owner=Ohio, наши 4 compound-кошелька = operators, kairosMinBidWei=0.001 ETH. Архитектурно
идентичен Aave v19 (модификаторы/_payKairos/autosweep/slippage-гарды; BUG-C8 minCollateral
исправлен). Сохранён локально: `liquidation_engine_v3/contracts/src/FlashLiquidatorProtocol.sol`
+ `contracts/abi/` (contracts/ ИСКЛЮЧЁН из rsync). **🔴 ОТКРЫТЫЙ ВОПРОС (юзер разберётся
позже):** контракт имеет **0 ETH** → `_payKairos` (платит ставку Timeboost ИЗ баланса контракта,
после успеха FL) не сработает → успешные fire'ы не выиграют Express Lane. Aave-контракт имеет
0.006 ETH. Также FLP НЕ имеет Balancer 0% FL (платит 0.09% Aave FL). Апгрейд — позже.
**✅ ПОПОЛНЕНО 2026-06-17:** owner-tx с Ohio (`scripts/fund_compound_contract.py`, локально, ключ из
local .env) отправил **$10 ≈ 0.005704 ETH** на `0x605E4269` (tx `0xfb2458f1…3ab071`, status=1, баланс
0→0.005704 ETH). Aave-движок не задет (Aave мёртв, compound юзает отдельные кошельки 0x02b10d9F…).

**Сессия 2026-06-17 (доработки):**
- **RPC изоляция (Вариант A):** `services/rpc_protocol_pool.py` — ОТДЕЛЬНЫЙ cold-pool для не-Aave
  (свой 3 req/s, провайдеры Tenderly/Lava/Nodereal/AllThatNode/dRPC-key, arb1 только last-resort).
  Compound fetcher/scan/discovery/adapter переведены (alias-импорт). Compound-сканы больше НЕ
  едят Aave cold-pool 3 req/s. Лог `[RPC_PROTOCOL_POOL]`.
- **Observability:** периодический `[COMPOUND_REFRESH] watchlist=N hot/maint/obs/liquidatable |
  records/census | refreshed/admitted/evicted/errors` каждые 50с (`_watchlist_tiers`).
- **TG протокол-разделение:** `notifier.protocol_from_exec_path()` + `_proto_tag`; `notify_sniper_fired`/
  `notify_sniper_revert` получили `exec_path=` → тег `[COMPOUND]`; `notify_liquidation_executed`
  получает protocol из `item.path`. Новая команда `/compound` (watchlist-тиры/census/fires/позиции);
  строка Compound в `/status`; Compound fires в `/stats`. Источник протокола — `execution_attempts.path`
  (`protocol_compound`), схему БД не меняли.
- Задеплоено+рестарт 14:54 UTC, baseline 223/2, 0 ошибок на boot, Aave байт-идентичен.

**🔴 COMPOUND ОСТАНОВЛЕН 2026-06-17 15:34** (`SUPPORTED_PROTOCOLS=["aave"]`, локаль+сервер). Причина —
массовый залп ложных fire/revert после рестартов. Полный разбор: `docs/miltiprotocols/2026-06-17_COMPOUND_COLDSTART_FALSE_FIRE_INCIDENT.md`.
- **Корень — НЕ зомби/НЕ устаревшая БД, а ошибка расчёта HF от ХОЛОДНЫХ цен (cold-start).** Проверка 10
  заёмщиков on-chain: все живые/здоровые (isLiquidatable=False, HF_real 1.0–1.3). Census 3959 валиден.
  Зафайренный HF=0.0006/0.0007 арифметически = WETH оценён ~**$1** вместо $1752 (точное совпадение). HF-спред
  в залпе 0.0006→0.99 = градиент прогрева кэша цен. Модель НЕ санитизирует цену (`get_price(sym) or 0.0`/
  `comet_basis_price` пропускают мусор), нет гейта свежести.
- **Усилители:** (1) `_build_records` fail-OPEN на cold-start RPC → публикует ложные записи; (2) borderline-floor
  0.995 из B9-FIX → HF≈0 проскочил on-chain confirm (сборка 15:15 confirm-всегда их ловила).
- **⭐ ГЛАВНОЕ (ответ «работают ли гейты Aave здесь?»): НЕТ.** Compound идёт через СВОЙ тонкий
  `try_execute_compound` (~6 проверок), НЕ через 16-звенную `_try_execute_aio`. Отсутствуют ключевые защиты:
  **Gate 12b/FIX-2.2** (незасеянная цена блокирует = cold-start protection), **Gate 9** (stale liq_price),
  **Gate 8** (drift), **Gate 0②** (circuit-breaker N not_liq→zombie; у compound лишь per-borrower cooldown →
  25 заёмщиков прошли). «Решено в пайплайне» верно ТОЛЬКО для Aave (решения в Aave-спец-коде, не унаследованы).
  TODO: вынести защитные гейты в протокол-агностичный слой (иначе Morpho/Fluid повторят).
- **Перед повторным go-live:** price-freshness/sanity gate + warmup-guard + verify fail-CLOSED + circuit-breaker
  + пересмотр floor + газ на 4 операторов (~$0.88 осталось). FLP контракт $10 цел.
- **✅ СОГЛАСОВАН ДИЗАЙН (юзер, 2026-06-17):** `docs/miltiprotocols/2026-06-17_SHARED_SAFETY_GATE_LAYER_DESIGN.md`
  — общий `SafetyGateFloor` (core/gates/) для НЕ-Aave протоколов: универсальные 🟢 (circuit-breaker, price-seeded/
  freshness=Gate12b, stale=Gate9, warmup, sanity, profit/dust) + параметризуемые 🟡 (oracle-порог, on-chain confirm,
  sweeper) через seam'ы адаптера; 🔴 Aave-специфика (corr/Balancer/SVR/availability) остаётся в адаптере.
  **ИНВАРИАНТ #1: Aave-путь (`_try_execute_aio`, AaveAdapter) НЕ ТРОГАЕМ ВООБЩЕ** — строим слой рядом, кодируя
  уроки Aave; новый слой не импортирует sniper_gates. Compound = 1-й потребитель, потом Morpho/Fluid бесплатно.
- **✅ РЕАЛИЗОВАН SafetyGateFloor (2026-06-17, эта сессия) — НЕ задеплоен, Compound остаётся OFF.** Новый пакет
  `core/gates/`: `circuit_breaker.py` (per-borrower not_liq 4/60s→5min + 6/6h→1h, contract_revert, swap_oog, revert
  6/120s + **protocol-global 10/60s→5min** — ловит кросс-заёмщиковый залп как в инциденте), `price_sanity.py`
  (границы правдоподобия: WETH∉[100;100k], стейбл∉[0.5;2] → ловит $1), `safety_floor.py` (`SafetyGateProvider`
  seam + `SafetyGateFloor.check`: circuit-breaker→warmup→price-seeded/fresh→sane→stale→profit). `CompoundAdapter`
  реализует seam (confirmed_price=comet-basis, price_is_fresh=comet-кэш свежий+sane, engine_warm=WETH/USDC сэмплены,
  position_fresh=liq_price age≤120s). Проводка: `compound_gate` зовёт `check()` перед экономикой; `receipt_collector`
  фидит circuit-breaker **compound-guarded** (`path.startswith("protocol_")` — Aave-ветка no-op); fetcher
  `_build_records` **fail-CLOSED** (публикует только on-chain-подтверждённые isLiquidatable); scan-worker
  **warmup-guard** (`_prices_warm`: WETH sane). Тесты `tests/test_safety_floor.py` 16/16; полный suite **239 passed**/
  2 known-fail; `import main` OK; Aave байт-идентичен. Smoke на реальном адаптере: cold-start→warmup, $1→блок,
  залп→protocol_burst, warm+sane→ok.
- **✅ COMPOUND СНОВА LIVE 2026-06-17 ~20:22** (`SUPPORTED_PROTOCOLS=["aave","compound"]`, задеплоено+рестарт).
  **Боевое доказательство слоя:** на 1-м рестарте те же заёмщики 0x88CA6940/0xD7408E08/0xF5C63369 с тем же ложным
  HF=0.0007 (что устроили залп 15:31) → `[COMPOUND_GATE] safety floor blocked (warmup)` ×137, **0 fire, 0 газа сожжено.**
  **Баг engine_warm (пойман и пофикшен сразу):** `set_comet_price` отвергал запись при `our_price<=0` → USDC (стейбл,
  get_price=None) никогда не кэшировался → `engine_warm` (требовал WETH+USDC) вечно False → ВСЁ блокировалось warmup
  (и легит тоже). Фикс: (1) `set_comet_price` всегда пишет comet-цену, ratio берёт our_price ТОЛЬКО если в 2× от comet
  (иначе 1.0 — не травит холодным $1); (2) `_WARM_ASSETS=("WETH",)` без USDC. После фикса: comet-кэш прогревается
  (read_comet_prices работает: WETH=$1739/USDC=$0.9997/…), `engine_warm`=True, ложных кандидатов 0.0007 НЕ возникает,
  0 fire/0 блоков, COMPOUND_REFRESH watchlist 20→65 errors=0. Aave байт-идентичен.
  ⚠ **Газ операторов тонкий (~$0.88 каждый)** — хватит на несколько ликвидаций; пополнить перед нагрузкой
  (`scripts/fund_compound_wallets.py`). FLP контракт $10 цел. liquidatable=0 сейчас → ждём реальную ликвидацию.
- **✅ DISCOVERY-ПАРИТЕТ С AAVE (2026-06-17, LIVE ~20:45).** Было: только `compound_discovery` (eth_getLogs
  поллинг 30с Withdraw/AbsorbDebt/SupplyCollateral + ~1ч оглядки) + разовый seed из v2-БД → деградация покрытия.
  Стало 3-слойно (как Aave): **(1) `services/compound_subgraph_sync.py`** — ежедневный полный импорт census через
  **Messari Compound V3 Arbitrum subgraph `5MjRndNWGhqvNX7chUYLQDnvEgc8DaH8eisEkcJt71SR`** (ВЕРИФИЦИРОВАН live:
  индексирует до головы, hasIndexingErrors=false; query `positions(side:BORROWER,balance_gt:0,market_in:[наши 2])`
  → account.id; reuse THEGRAPH_API_KEY; market_in выведен из COMPOUND_MARKETS). Первый прогон: **4185 заёмщиков/4.3с**,
  census 3960→4263 (+~300, пробел закрыт). **(2)** deep eth_getLogs backfill (`compound_deep_backfill_worker`,
  one-off история Comet от deploy-блока, progress-saved, LOW prio) — backstop; **пропускается** когда subgraph
  здоров (census≥500). Deploy-блоки verified: USDC 127101886, WETH 224809660. **(3) `compound_ws_discovery.py`** —
  WS eth_subscribe на Withdraw (real-time push вместо 30с лага), debounced flush, HTTP-поллер остаётся baseline'ом.
  Новое в БД: `db.upsert_protocol_borrowers_bulk` (executemany, 1 транзакция). Все gated в main.py на "compound"∈SUPPORTED.
  Config: COMPOUND_THEGRAPH_SUBGRAPH_ID/SUBGRAPH_SYNC_INTERVAL_SEC=24h/DEEP_BACKFILL_*/WS_DISCOVERY_ENABLED. Aave
  байт-идентичен (49 строк/40с), 0 ложных fire, NRestarts=0.
- **✅ REFRESH/RPC ПАРИТЕТ С AAVE (2026-06-18, LIVE 21:08).** Compound-рефреш догнан до Aave:
  **(RPC)** `rpc_protocol_pool` расширен 6→**14 провайдеров** (как Aave cold), бюджет **3→6 req/s**
  (`PROTOCOL_POOL_RPS`), приоритет — no-quota (Tenderly/Lava/Nodereal) первыми, **arb1 ТОЛЬКО last** (изоляция
  «разных движков»: разный primary, отдельный throttle, никогда не голодит Aave). Новый `get_attack_w3()` —
  выделенный keep-alive (Tenderly, НЕ throttled) для attack-рефреша.
  **(B) `services/compound_attack_refresh.py`** — паритет Aave `attack_window_refresh`: event/poll каждые
  `COMPOUND_ATTACK_REFRESH_SEC=8s` рефрешит near-liq (HF<`COMPOUND_ATTACK_WINDOW=1.10`, cap 60) on-chain через
  keep-alive (вне throttle) → onchain_hf/liq_price/colls/pre_calldata свежие ~8s (было 30s HOT). Реюзает
  `_publish/_evict` scan-воркера. **(C) near-liq акселерация** в `_tier_due`: HF<`COMPOUND_NEAR_HF=1.005` →
  каданс `COMPOUND_NEAR_REFRESH_SEC=5s`. **(D) emergency/watchdog**: age>`COMPOUND_EMERGENCY_AGE_SEC=300s` →
  форс-refresh независимо от тира (как Aave Gate-9 emergency). Проводка в main.py (`compound_attack` тред).
  Boot чистый, `[RPC_PROTOCOL_POOL] slot=6req/s providers=14`, `[COMPOUND_ATTACK] started`, 0 ошибок/429,
  Aave cold-pool остался 3req/s (не тронут). baseline 239/2. ⚠ наблюдать: watchlist должен дорасти до at-risk
  пула (выборка ~61% живых HF<1.30, но admission находит мало — проверить, не занижает ли sample/цены).
- **🔧 RPC = ТОЧНАЯ КОПИЯ AAVE (правка 2026-06-18, юзер отверг импровизацию):** `rpc_protocol_pool` —
  отдельный ИНСТАНС с ИДЕНТИЧНОЙ Aave конфигурацией: порядок провайдеров == `rpc_cold_pool`
  (arb1[1] PRIMARY→Lava→Tenderly→…→Ankr, 14 шт.), 3 req/s (не 6), cooldowns совпадают. `get_attack_w3`
  = Lava primary→arb1 fallback keep-alive (как `attack_window_refresh`). Исполнение уже общее с Aave
  (`_fire_async_coro`→RPC_EXEC_PRIMARY секвенсор+Kairos). Изоляция = отдельный throttle-state, конфиг идентичен.
- **📄 ДОКУМЕНТ:** `docs/COMPOUND_PIPELINE_FULL_SCHEMA.md` (парный к AAVE_PIPELINE_FULL_SCHEMA.md) — полная схема
  Compound-пайплайна. Коммиты: `f8eb18a1` (discovery+refresh+RPC), `5b5dd45f` (doc). Запушены в feat/phase-b-compound.
- **✅ ОНБОРДИНГ-ФИКС (2026-06-18, паритет Aave hf_batch, LIVE, НЕ закоммичен):** был пробел — новый заёмщик ждал
  admission-ротацию (1–3 мин) до 1-го HF-чека. Добавлена приоритетная очередь: `compound_scan_worker.enqueue_priority_admit`
  + `_drain_priority` (дренится ПЕРВОЙ в цикле), discovery (поллер+WS) фидит её `priority=True` в `_filter_and_upsert_borrowers`
  (backfill/subgraph — нет, чтобы не флудить). Новый заёмщик теперь HF-чек за ~1 loop (секунды). Heartbeat: поле `priority=N`.
- **ℹ️ LAVA (price-wake) — проверено .env:** `ARB_WS_ORACLE=wss://arbitrum.lava.build` (primary) + `wss://arb-mainnet.g.alchemy.com`
  (fallback). Это ОБЩИЙ Aave price_worker (Lava+Alchemy) — идентично Aave, НЕ выбор Compound; менять = трогать Aave (Инвариант #1).
  «Нативного WSS» для oracle-логов нет (arb1 даёт только sequencer feed — другой протокол). Единственный Compound-специфичный
  Lava-primary = `get_attack_w3` (зеркалит Aave attack_window_refresh; arb1-fallback). Compound own критич. пути (refresh/sampling/
  confirm) уже на arb1-native primary.

## CONFIRM-ALWAYS — 2-й live NotLiquidatable revert (2026-06-22)
**Выстрел 01:26:41 UTC по `0x879B3270…5C01` (WETH/USDC), 3 попытки → все revert `0xddeb79ba` = `Comet.NotLiquidatable()`.**
- **КОРЕНЬ (уточнён 2026-06-22 после проверки паритета с Aave): НЕ staleness, а НЕТОЧНОСТЬ МОДЕЛИ HF (~80bps).**
  Запись была свежей И корректного размера: модель HF=0.9941 / profit=$683; реальность (БД `protocol_borrowers`,
  refresh +1.5мин): HF≈1.0023 / coll $8417 / debt $8436 / is_liq=0. Profit $683 = 8.75% gross на $8k Comet-ликвид —
  СОГЛАСУЕТСЯ с $8k позицией (ранняя гипотеза «усохшая стейл-запись» была ОШИБОЧНА — арифметика profit это опровергла).
  Compound считает `health_factor`/`onchain_hf` из ENGINE-цен (`get_price`) + config LCF (`_LIQUIDATE_COLLATERAL_FACTORS`),
  а гейт ORACLE-путь — из `comet_basis`-rebased oracle; всё это расходится с авторитетным `Comet.isLiquidatable()` на ~80bps.
- Почему прошёл мимо защиты: on-chain confirm (B9-FIX #3) гонялся только при `trigger_hf > _CONFIRM_HF_FLOOR (0.997)`.
  0.9941 < 0.997 → confirm ПРОПУЩЕН. В ТОМ ЖЕ тике сосед `0xa97Cae6A` (hf_model=0.9976 ∈ полосе) корректно отменён confirm'ом.
- **ФИКС (LIVE, деплой+рестарт 07:11 UTC):** `workers/compound_gate.py` — confirm на КАЖДЫЙ fire (`if _ONCHAIN_CONFIRM:`,
  убрал `> _CONFIRM_HF_FLOOR`). Comet — единственный авторитет; ~34мс fail-open arb1, Kairos pay-per-success →
  confirmed-skip бесплатен, false-fire = впустую revert. `COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR` помечен DEPRECATED. baseline 90 passed (+2 known DRY_RUN).

## Паритет Compound ↔ Aave gate-chain — ПОЛНЫЙ (проверено 2026-06-22)
Проверка по запросу юзера «реализовать Gate-9 как в Aave». Итог: **Gate 9 уже реализован, дублировать НЕ нужно.**
- **Gate 9 (stale liq_price)** = `CompoundAdapter.position_fresh` (core/adapters/compound_adapter.py:92, `COMPOUND_LIQ_PRICE_MAX_AGE_SEC`=120s),
  вызывается из `SafetyGateFloor.check` (core/gates/safety_floor.py:108, `if not is_sweeper and not position_fresh → "stale"`).
  Зеркалит Aave `sniper_gates` stale_liq_price (`LIQ_PRICE_MAX_AGE_SEC`=120, sniper_state.py). В инциденте НЕ сработал бы (запись свежая).
- Gate 0②/warmup/12b (price seeded+fresh+sane) — тоже в SafetyGateFloor (engine_warm / price_is_fresh / price_sane).
- Gate 12b confirmed-price-below = Compound `_oracle_onchain = ws_lead<=0` в ORACLE-условии fire.
- on-chain ground-truth confirm: Aave делает `debt_deep_unverified`/`corr_deep_unverified` (требует on-chain HF<1 до deep-fire);
  Compound после CONFIRM-ALWAYS confirm'ит КАЖДЫЙ fire → **строже** Aave borderline-verify (тот band-limited ±0.5% и пропускает deep).
## HF-модель по Comet-basis + on-chain LCF (2026-06-22, LIVE)
Реализовано опц. улучшение (сузить ~80bps gap модель↔isLiquidatable). `services/compound_positions_fetcher.py`:
- `_batch_compute_hf` теперь цены берёт из `comet_price_cache` (Comet OWN getPrice, сэмплится `_refresh_comet_prices`
  в начале каждого scan-loop, <1с skew) с fallback на engine `get_price`; LCF — on-chain `liquidateCollateralFactor`
  (info[5]/1e18) из `_ensure_price_feeds` (тот же `getAssetInfoByAddress`, что даёт priceFeed → **0 лишних RPC**),
  кэш `_ONCHAIN_LCF[market][sym]`, config `_LIQUIDATE_COLLATERAL_FACTORS` = только cold-start fallback.
- Модульный хелпер `_comet_or_engine_price(sym)`; применён и в `_build_records` (coll_tokens / base_debt_tokens /
  debt_price_at_breakdown / dust-check / `_liq_price` fallback) → весь record в Comet-basis.
- Гейт `_estimate_profit_usd` теперь префер `info["lcf"]` (on-chain) над config-константой.
- Эффект: scan-HF (тиринг, `onchain_hf` sweeper-триггер, liq_price) и gate live-HF (`compute_live_hf` уже юзал
  comet_basis + info["lcf"]) выровнены с авторитетным Comet.isLiquidatable → меньше впустую confirm-RPC / borderline.
  Это оптимизация, НЕ замена CONFIRM-ALWAYS (он остаётся hard-backstop). Тесты 239 passed (+2 known DRY_RUN).
  Задеплоено+рестарт 08:18 UTC, refresh-loop чистый (errors=0).
