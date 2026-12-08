# SVR / DualAggregator: полная механика применения цены (подтверждено кодом и чейном)

**Дата:** 2026-06-12
**Источники:** верифицированный исходник `DualAggregator` (Arbiscan, `src/DualAggregator.sol`),
on-chain замеры (Alchemy archive), статистика 6.25h (247 раундов WETH).
**Затронутые фиды:** WETH, WBTC, LINK, ARB, AAVE (`DUAL_AGGREGATOR_ASSETS`).

---

## TL;DR — все три вопроса закрыты

1. **Что переключает цену для Aave:** НИЧЕГО не переключает — задержка зашита в
   view-логику чтения. `_getLatestRound()` для вызова **от Aave-прокси** (`bd41…` =
   `i_secondaryProxy` агрегатора!) отдаёт primary-раунд только когда
   `recordedTimestamp + s_cutoffTime < block.timestamp`. **cutoffTime = 30s**
   (события `CutoffTimeSet`: 10s при деплое → 30s с блока 446261114; owner может
   менять — слушать событие).
2. **Apply-момент детерминирован:** первый блок с `ts > event_ts + 30`.
   Подтверждено до секунды на инцидентном раунде 161542 (event ts 1781210457,
   flip ровно на блоке с ts 1781210488) и на независимых 161545/161546 (+31s оба).
   **Никакой apply-транзакции не существует** — подписаться не на что, но и не
   нужно: момент вычисляется заранее из таймстемпа event-блока.
3. **Досрочный unlock = SVR-ветка:** `transmitSecondary()` через **Atlas**
   (FastLane OEV, контракт `0x8ad1aE9D…`, селектор `4317ca01` = metacall,
   calldata ~3.4KB с OCR-репортом). Эмитит `SecondaryRoundIdUpdated(uint32)`
   (topic0 `0x8d530b9d…`) — Aave-прокси видит цену немедленно.
   Статистика 6.25h: **22 из 247 раундов (9%)**, задержка unlock **+1–3s** после
   primary AnswerUpdated.

## Кто что видит (ключевая асимметрия)

`latestRoundData` на агрегаторе зависит от `msg.sender`:

| Читатель | Что видит |
|---|---|
| Aave-прокси `bd41…` (= i_secondaryProxy) → AaveOracle → liquidationCall | primary-раунды с задержкой 30s; SVR-раунды сразу |
| Все остальные (мы, конкуренты, читающие агрегатор/прокси напрямую) | свежий primary сразу |

Проверка: `latestRoundData @472492600 from=bd41 → round 161541 ($1667.29)`,
`from=0x0 → round 161542 ($1668.45)`. **Поэтому все наши «подтверждённые» чтения
(getLogs/receipt/latestRoundData) выглядели честно, а Aave ревертил
not_liquidatable: мы читали не от имени Aave-прокси.** Единственное честное
чтение — `AaveOracle.getAssetPrice` (идёт через bd41) — ровно то, что делает
Gate 12s (FIX-SVR-APPLY).

## SVR-аукцион: фактические наблюдения (6.25h, WETH)

- Unlock-транзакции (Atlas metacall) **не содержат ликвидаций** (0 LiquidationCall
  в самих tx и в их блоках). Отправители разные (solver'ы), цель одна (Atlas).
- То есть на выборке солверы НЕ забирали ликвидации атомарно с unlock'ом —
  пост-unlock гонка ликвидаций открыта всем, наши 2ms RTT решают.
- Участвовать в аукционе для взятия ликвидаций НЕ обязательно: 91% раундов
  применяются пассивно по формуле +30s, где побеждает тот, кто знает формулу.

## Операционные выводы (edge без аукциона)

1. **Predictive apply-fire (главный edge):** на primary AnswerUpdated (мы видим
   его в WS/feed мгновенно, calldata-декод — ещё до инклюжена) вычислять
   `apply_ts = ts(event_block) + cutoff + 1` и стрелять присайном точно в первый
   блок apply-окна. Конкуренты, читающие агрегатор напрямую, считают цену уже
   применённой → стреляют на 30s раньше → not_liquidatable + кулдауны (ровно наш
   вчерашний паттерн). Кто поллит getAssetPrice — опаздывает на TTL поллинга.
2. **Подписка на unlock:** WS-подписка на `SecondaryRoundIdUpdated`
   (topic0 `0x8d530b9d…`) по всем Dual-агрегаторам + детект Atlas metacall
   (`to=0x8ad1aE9D…`, селектор `4317ca01`) в sequencer feed → реакция на
   досрочный unlock в +1 блок (9% случаев).
3. **Слушать `CutoffTimeSet`** — owner уже менял 10s→30s; хардкод запрещён.
4. **Gate 12s остаётся** как страховочная сетка (getAssetPrice = ground truth),
   predictive-механика — поверх него (точное первенство).

## Адреса (WETH; остальные Dual-фиды собрать на старте по той же схеме)

| Что | Адрес |
|---|---|
| Aave-прокси / secondaryProxy | `0xbD41b1548a5A06544cBcf87c0c54864312842C00` |
| DualAggregator (WETH) | `0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83` |
| Atlas (FastLane OEV) | `0x8ad1aE9D97C79aA68A0a151E83ff3942f68F86C1` |
| SecondaryRoundIdUpdated topic0 | `0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b` |
| Atlas metacall selector | `0x4317ca01` |

## Верификация (повторяемая)

- Источник: Etherscan v2 API `getsourcecode` chainid=42161 → `DualAggregator`;
  логика: `_getLatestRound()` / `_getSyncPrimaryRound()` (строки ~528-578).
- cutoff: события `CutoffTimeSet` по адресу агрегатора с блока 0.
- Асимметрия чтения: `eth_call latestRoundData {from: bd41}` vs `{from: 0x0}`
  на блоке внутри 30s-окна.
- Формула apply: binary search `AaveOracle.getAssetPrice` по блокам vs
  `ts(event)+30` — раунды 161542 (инцидент), 161545, 161546.
