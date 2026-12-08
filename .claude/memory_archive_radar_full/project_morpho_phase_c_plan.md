---
name: project-morpho-phase-c-plan
description: План подключения Morpho Blue (Фаза C) + критический блокер мёртвого MORPHO-адреса в контракте
metadata: 
  node_type: memory
  type: project
  originSessionId: 0d498d47-d0b5-413d-a1d6-6252b62abf92
  modified: 2026-07-20T14:20:25.868Z
---

**Morpho Blue = 3-й протокол на движке (Фаза C), план готов 2026-07-19.**
План: `liquidation_engine_v3/docs/miltiprotocols/2026-07-19_PHASE_C_MORPHO_BLUE_PLAN.md`.
Вердикт рынка: 🟡 CONDITIONAL GO — единственный оставшийся Go после аудита всего Arbitrum
(остальные NO-GO/SKIP: Euler/Dolomite/Silo/Fluid/Abracadabra/Venus-форки/RWA). Поток stable
$1.03M/90д (> Compound), конкуренция фрагментирована. См. `strategy_expansion/arbitrum/a3_morpho_arbitrum/FINDINGS.md`.

**✅✅ MORPHO LIVE с 2026-07-20 — вся Фаза C закрыта (S0–S5 + SR-C + SR-GO).**
SR-GO go-live: `SUPPORTED_PROTOCOLS=["aave","compound","morpho"]`, точечный rsync без `--delete` на Ohio,
restart → маркеры `[MAIN] Morpho v3 pipeline started` + `[ADAPTERS] registered 'morpho' → 0x807e357f…`
+ `[MORPHO_DISCOVERY] polling core 0x6c247b1F…` + `[MORPHO_CENSUS] 1579 fetched` (blue-api seed; серверная
v2-БД оказалась пустой 0б — НЕ понадобилась, discovery авторитетен по on-chain Borrow-скану). Газ KEY_3
долит (0.0006). NRestarts=0, 0 трейсбеков, Aave+Compound не задеты. DRY_RUN на сервере пропущен (решение
юзера — сразу live). **Осталось наблюдать:** первый реальный Morpho-fire (§3.7 seized/flash на боевом
underwater-тикете, econ-guard, latency, kill-switch/receipt path `protocol_morpho`).

**✅ SR-TG (Telegram, 2026-07-20):** Morpho подключён к боту `tg/bot.py` — `/morpho` (watchlist-тиры/census/
refresh/fires/топ-5 по `onchain_hf`, НЕ по общему Chainlink §3.1), строка Morpho в `/status`+`/stats`,
реальные счётчики в `/db_stats` (заодно починены хардкод-нули Compound/Euler), меню+footer. Всё под
`_morpho_enabled()`. Notifier не трогали — он протокол-агностичен (`[MORPHO]`-чип на fire/revert работал сразу).

**✅ SR-FIX1 (post-go-live coverage fix, 2026-07-20):** после go-live `/status` показывал `Morpho ↓: 0`,
`admitted=0` при `census=1579`. Корень: вселенная кандидатов feeder'а = discovery scoping-map `{market_id→
borrowers}` (market-scoped, §3.9), а blue-api-census тянул плоский список адресов БЕЗ рынка → оседал в БД,
в карту не попадал (в БД привязки заёмщик→рынок нет). Фикс (только `services/morpho_census_api.py` +
`morpho_discovery.py`): запрос тянет `market { marketId }` (⚠️ НЕ `uniqueKey` — того нет в схеме blue-api;
дал HTTP 400), `_fetch_market_borrowers()`→`{market_id→borrowers}`, новый `discovery.ingest_census_markets()`
гоняет тот же авторитетный путь (resolve+whitelist→active-filter→`_map_borrowers`), + `seed_scoping_map_once()`
на старте воркера (карта in-memory, DB-census спит 24ч → иначе пусто до рестарта). Verify Ohio: `startup seed:
536 active across 94 markets`, watchlist 0→13, admitted=300, 0 ошибок, Aave+Compound не задеты. deep-backfill
(`MORPHO_DEPLOY_BLOCK`) НЕ понадобился (census-seed закрыл старт+рестарт). Детали §10–§11 плана.

**История SR-C (контракт):**
Был: старый `FlashLiquidatorProtocol` `0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70` хардкодил мёртвый
Morpho core `0xBBBB…` (code_len=0). Фикс C1: `MORPHO` в `.sol` из `constant`→`public immutable` (3-й арг
конструктора), перевыпущен → новый **`0x807e357fB00114E6506B456D5edE89a506124813`**, `MORPHO()`==
`0x6c247b1F6182318877311737BaC0844bAa518F5e` (core, verified on-chain). Деплой-скрипт
`contracts/scripts/deploy_protocol_morpho.js`. **+ Вариант Б:** Compound переведён на тот же новый
контракт (единый не-Aave №2, как задумано изначально: Aave=`0xFEC4F310…`=№1); старый `0x605E4269…`
выведен из эксплуатации (ETH возвращён на Ohio). См. [[reference_addresses]]. 4 Morpho + 4 Compound
кошелька — operators на новом; env COMPOUND_/MORPHO_CONTRACT_ADDRESS=0x807e357f (local+Ohio, рестарт ок).

**Осталось для go-live (SR-GO):** долить газ Morpho-KEY_3 (=0); опц. DRY_RUN на сервере; census morpho
1738 активных в серверной v2-БД (seed есть, `services/morpho_seed.py`); `SUPPORTED_PROTOCOLS += "morpho"`
+ деплой Ohio + restart + health-check. `SUPPORTED_PROTOCOLS = ["aave","compound"]` — Morpho ещё off.

**Морфо-специфика (не копировать Compound слепо):** оракул ПЕР-МАРКЕТ (`oracle.price()`×1e36, не общий
Chainlink) → свой триггер-гейт; рынки = кортежи по marketId (матч coll+loan); нет `isLiquidatable()` view
→ confirm = пересчёт HF через position+market+oracle; экзотический коллатераль (PT/GLV/thBILL/sUSDai) часто
без swap-route → гейт коллатераля skip; LIF из LLTV; изоляция Опция B (свой morpho_watchlist, как Compound).

Порт read-модели/calldata: `liquidation_engine_v2/protocols/morpho_adapter.py` +
`services/morpho_borrower_scanner.py` + `morpho_subgraph_sync.py`. Шаблон интеграции = Фаза B (Compound):
[[project_v3_adapter_layer]]. Инварианты: Aave и Compound НЕ трогаем.
</content>
