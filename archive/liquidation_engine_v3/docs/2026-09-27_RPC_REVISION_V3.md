# RPC-ревизия v3 (Arbitrum, Ohio) — находки и план по сессиям

> Составлено: 2026-09-27. По образцу ревизии le-base
> (`liquidation_engine_base/docs/2026-09-27_RPC_REVISION.md`, R0–R8).
> Предыдущая работа по RPC на v3 — S26 (receipt-путь, платные вне политики), S27 (второй путь
> broadcast), S28 (атрибуция ошибок в пулах), S29 (длинные кулдауны), S32 (warm-пул, сканер WS):
> `liquidation_engine_v4/docs/15–18`. Эта ревизия их **не переоткрывает** — она про то, что осталось.
> Карта `docs/RPC_MAP.md`: §14–15 (24.09) актуальны, **§0–13 устарели** (Lava PRIMARY и т.п.) — переписываем в A6.
> 🔴 Платные RPC не используем (решение 24.09, политика `_PAID_RPC_HOSTS`).

---

## Статус

| | |
|---|---|
| ✅ A0 | Ревизия кода (этот документ) + `scripts/rpc_probe_prod.py` |
| ✅ A0b | Замер с прода Ohio 27.09 ~16:00 UTC — §1b; состояние «до» у каждой сессии записано |
| ✅ A1 | `oracle_logs_loop` слеп с 06.06 — выключен флагом (🔴 P0; решение пользователя 27.09) — на проде с 27.09 16:53, принято §2.3 |
| ✅ A2 | Карантин мёртвых провайдеров по хосту во всех списках (🔴 P0) — на проде с 27.09 16:53, принято §2.3 |
| ✅ A3 | `eth_chainId` (44% запросов) снят, attack_window с Tenderly на ротацию publicnode → blastapi → dRPC-key, warm-пул и SVR с живым резервом (🔴 P0) — на проде с 27.09 16:53, принято §2.3 |
| ✅ A4 | Статические цепочки `X or Y` на горячих чтениях → список с ротацией (🟡 P1) — на проде с 27.09 16:53, принято §2.3 |
| ✅ A5 | WS: ротация кандидатов у SVR newHeads / burn / uni / borrow (🟡 P1) — на проде с 27.09 16:53, принято §2.3 |
| ✅ A6 | Гигиена: маска ключей на выходе в лог, строка `[RPC]`, новая `RPC_MAP.md` §0 из кода (🟢 P2) — на проде с 27.09 16:53, принято §2.3 |
| ✅ Д | **Деплой A1–A6 на Ohio 27.09 16:53:47** (`7001e69b`) — **принято 28.09 05:15** (окно 12.3 ч, §2.3); хотфикс 28.09 05:21:06 (`545266f6`, §2.4) |

**Порядок:** A0b → A1 → A2 → A3 → A4 → A5 → A6. A3 — только после A1 и A2: сначала убрать холостой
луп и мёртвых, потом мерить, сколько на `arb1` остаётся на самом деле. A4/A5 правят те же списки, что A2.

**Деплой** — предложение: как в le-base, **один** по итогу A1–A6, поэтому состояние «до» каждой сессии
снимается в A0b, а приёмка — по метрикам с тегом сессии, не по общим счётчикам
([[feedback-metric-only-exists-in-the-state-it-judges]]). Решение — за пользователем.

**Правила для всех сессий**
- Перед правкой — свежий `scripts/rpc_probe_prod.py` с прода (провайдеры меняются за дни).
- Проверять **методом самого пути, с прод-машины и на его каденции**: для постоянного опроса — soak
  `--soak VAR --hz N --sec 600` (стоп после 10 ошибок); одиночный probe выбирает кандидатов, но не голову.
- Деплой — только `deploy.sh` (сухой прогон читается построчно), рестарт не чаще раза в 2 ч,
  замер — steady state ≥2 ч. Прод LIVE на деньгах — каждый деплой по явному «да».
- Запись/чтение прода из Claude Code в auto mode блокируется — выйти из auto mode (Shift+Tab).

---

## 1. Что нашли (A0 — по коду; ⚠️ = требует подтверждения замером A0b)

### 1.1 Живые и мёртвые провайдеры — локальный прогон `rpc_probe_prod.py` 27.09

Прогон **с Mac, не с Ohio**: статус «жив/мёртв» (401/402/403/429-квота) от IP не зависит, латентность —
зависит, её здесь не приводим. Повторить с прода в A0b.

| Переменная | Хост | receipt | aggregate3 ×100 | getLogs 40 / 500 | Вывод |
|---|---|---|---|---|---|
| `RPC_NATIVE` | arb1.arbitrum.io | ✓ | ✓ | ✓ / ✓ | универсальный — и поэтому на нём всё (1.3) |
| `RPC_TENDERLY` | tenderly gateway | ✓ | ✓ | ✓ / ✓ | универсальный; 429 под серией (S26, Base soak) |
| `RPC_POCKET` | pocket.network | ✓ | ✓ | ✓ / ✓ | 🆕 живой универсальный, нигде не стоит |
| `RPC_INFURA` | infura | ✓ | ✓ | ✓ / ✓ | ключ общий с le-base, дневной лимит |
| `RPC_ZAN` | zan.top | ✓ | ✓ | ✓ / ✓ | медленный — только хвост |
| `RPC_CHAINSTACK` | chainstack | ✓ | ✓ | 403 / 403 | чтения да, логи нет |
| `RPC_DRPC_KEY` / `RPC_DRPC` | drpc | ✓ | ✓ | ✓ / 400 | окно логов узкое; `eth_call` на блоке — `Unknown state` (S26) |
| `RPC_BLASTAPI` | blastapi | ✓ | ✓ | 400 / 400 | потолок 10 блоков |
| `RPC_NODIES` / `RPC_POKT_NODIES` | nodies | ✓ | ✓ / **403** | ✓ / ✗ | pokt: тяжёлый multicall — 403; годен для receipt/отправки |
| `RPC_PUBLICNODE` | publicnode | **403** | ✓ | 403 / 403 | только `eth_call`/отправка (S26 §14.2) |
| `RPC_1RPC` | 1rpc | ✓ | ✓ (2.9 с) | ✗ | не нужен |
| `RPC_EXEC_PRIMARY` | **arb1-sequencer** | ✗ | ✗ | ✗ | `-32601` на **любое** чтение — send-only |
| `RPC_TATUM` | tatum | 429 | 429 | 429 | мёртв для нас |
| **`RPC_ALLTHATNODE`** | allthatnode | — | — | — | ❌ 429 квота |
| **`RPC_ANKR`** | ankr | — | — | — | ❌ 401 |
| **`RPC_BLOCKREQ`** | blockreq | — | — | — | ❌ 403 |
| **`RPC_DWELLIR` ×2** | dwellir | — | — | — | ❌ 403 |
| **`RPC_GETBLOCK`** | getblock | — | — | — | ❌ 402 |
| **`RPC_NODEREAL`** | nodereal | — | — | — | ❌ 429 квота |
| **`RPC_THIRDWEB_KEYED`** | thirdweb | — | — | — | ❌ 401 |

**Те же восемь мертвы, что и 24.09 (S26 §6)** — перевыпуск ключей был шагом пользователя и не случился.
Три дня они получают трафик в пулах; в v3 карантин только по **точному URL** (Lava), по хосту — нет.

### 1.2 🔴 `oracle_logs_loop` слеп с первого коммита v3 (06.06)

`workers/sniper_oracle.py:955–967` строит список адресов для `getLogs` из **прокси**
`CHAINLINK_FEEDS`. Комментарий там же: «AnswerUpdated is emitted by aggregator, not proxy — but some RPCs
also index by proxy». Второе неверно: событие в логах лежит под адресом того контракта, который его
эмитит. Соседний `oracle_tx_worker.py:352` делает правильно — резолвит `proxy.aggregator()`.

Проверка 27.09 (`arb1`, последние 20 000 блоков ≈ 83 мин, все 10 фидов):

| адреса | `AnswerUpdated` |
|---|---|
| прокси (как в `oracle_logs_loop`) | **0** |
| агрегаторы (как в `oracle_tx_worker`) | **214** |

Следствия:
- «async oracle confirmation — replaces oracle_tx_worker hot path» (докстринг, RPC_MAP §2.2) **не работала
  никогда**; подтверждения раундов всё это время шли только от `oracle_tx_worker` (тред, logs-пул) и WS.
- Луп при этом жжёт **~8 req/s** (4 Гц × `blockNumber` + `getLogs`) — голова пула `Lava` пуста с 28.08,
  значит с тех пор **в `arb1`**; на 429 уходит по кругу через Tenderly в мёртвых AllThatNode/GetBlock/
  Nodereal без кулдауна (тот же дефект, что у le-base до R2).
- Git: `git log -S "_proxy_map.get(addr_lower)"` → `1c33a423` (06.06, «Первые 5 успешных ликвидаций»).

Почему **выключить, а не починить**: починенный луп стал бы вторым 4-Гц поллером того же
`AnswerUpdated` с тем же `toBlock = head − 4`, что и `oracle_tx_worker` — ровно то, что в le-base
пришлось разводить в R8. Выигрыша по времени нет (оба ждут 4 блока), а включение нового источника
`set_onchain_round_seen`/`update_oracle_price` в горячем цикле меняет поведение гейтов 12b/16 —
это решение режима верификации, а не RPC-правка.

### 1.3 🟡 `arb1` CDN — единая точка почти всех путей (аналог base.org)

> 🔺 **Поправка A0b:** `arb1` держит **29.1 req/s** с редкими 429 (журнал: ~5 эпизодов за 22 ч в logs-пуле,
> профиль — 14 ошибок на 2.3 млн вызовов). Это риск коррелированного отказа, а не текущий отказ, как
> base.org на Base. Перегружен другой узел — **Tenderly** (§1b.2). Приоритет понижен до 🟡.

Кто стоит на `RPC_NATIVE` первым или единственным (по коду):

| Путь | Каденция | Как выбирается |
|---|---|---|
| `oracle_logs_loop` (1.2) | 4 Гц × 2 вызова | голова пула (Lava пуст) |
| `oracle_tx_worker` | до 4 Гц × 2 (слот HIGH logs-пула, делит с `aave_event_listener`) | logs-пул по score, `arb1` [0] |
| `svr_apply_scheduler` | 2 Гц × 2 + `getAssetPrice` 6.7 Гц в окне apply | `[arb1, Tenderly, Tenderly]` — дубль, Lava пуст |
| cold-пул (breakdown non-HOT, hf_batch, util_monitor, dex_liquidity…) | до 3 req/s | priority-first с индекса 0 → `arb1` |
| breakdown HOT warm-пул | по событию | `[arb1, Tenderly, Nodereal✗, Ankr✗]` |
| sentinel / poll_fire | 15 мс (≈66 req/s) в окне раунда | `_ONCHAIN_READ_URL = arb1` первым |
| receipt | 500 мс на файр | `arb1` [1] |
| гейты 11/12 borderline | по кандидату | **только** `arb1` (1.5) |
| attack_window, nonce, hot_main | редко | фолбэк / старт |

Фон без событий по коду — **≈15–20 req/s с одного IP**. История: FIX-1.6 (10.06) — 11 409 строк 429 от
`arb1` в сутки; `_EXTENDED_COOLDOWN = {"arb1": 120}` в трёх пулах — след того же. Когда `arb1` уходит в
кулдаун, туда же одновременно уходит всё перечисленное.
⚠️ **Факт нагрузки и частота 429 на проде — не измерены.** Есть готовый источник: `RPC_PROFILE_ENABLED=true`
на проде → `logs/rpc_profile.json` (вызовы по воркерам и эндпоинтам с рестарта). Снять в A0b.

### 1.4 🔴 Мёртвые провайдеры сидят в ротациях

| Список | Мёртвые внутри |
|---|---|
| `rpc_cold_pool._PROVIDER_DEFS` | AllThatNode [4], Ankr [7], BlockReq [10], Dwellir ×2, Thirdweb, Nodereal |
| `rpc_logs_pool._PROVIDER_DEFS` | AllThatNode [4], BlockReq, GetBlock, Thirdweb, Nodereal |
| `sniper_oracle._ORACLE_LOGS_URL_POOL` (read-пул sentinel/poll_fire) | AllThatNode, GetBlock, Nodereal — каждый стоит 120 с кулдауна и строку `read-rpc slow` |
| `position_breakdown._WARM_POOL_URLS` + список в `:871` | Nodereal, Ankr |
| `borrow_scanner` WS | `WSS_DWELLIR` **первым** (S32 `ARB_SCANNER_WS_FIX` уводит с него, но стартует всё равно с него) |
| `debt_burn_scanner` WS | `WSS_DWELLIR_2` **первым**; фикса S32 здесь нет ⚠️ проверить |
| `rpc_protocol_pool` | Ankr, Nodereal, QuickNode… — но Compound/Morpho выключены, пул холодный |

Длинные кулдауны S29 (`ARB_COLD_POOL_QUOTA_CD`, `POOL_LONG_COOLDOWN_STICKY`) — ⚠️ включены ли в
серверном `.env`, в OHIO.md не записано. Даже включённые, они лечат симптом: мёртвый адрес раз в
30 мин снова получает запрос и снова остывает.

### 1.5 🟡 Гейты 11/12 borderline: один URL, без сессии, ошибки глотаются

`sniper_gates._fetch_borderline_hf` / `_fetch_corr_borderline_hf` (`:444`, `:486`):
- `rpc_url = config.RPC_NATIVE or config.RPC_WARM` — проверка на **пустоту**, не на жизнь (класс
  receipt-бага S26);
- `requests.post(..., timeout=0.5)` без `Session` — новое TCP+TLS на **каждый** вызов;
- `except Exception: pass` — 429/таймаут от `arb1` неотличим от «HF ≥ 1», счётчиков нет.
Это фоновая проверка, но от неё зависит, выстрелит ли borderline-кандидат (и два флага
borderline-fallback 21.08 опираются на неё же).

### 1.6 🟡 Прочие статические цепочки

- `attack_window_refresh_worker:69` — `_PRIMARY_URL = RPC_LAVA or RPC_TENDERLY or RPC_NATIVE` → Tenderly
  (429 под серией), каденция до 0.3 с у границы; фолбэк — `arb1`.
- `price_worker:264/342/474` — HTTP-кандидаты `[RPC_WARM, RPC_COLD, RPC_EXEC_PRIMARY]` =
  Tenderly → `arb1` → **`arb1-sequencer`, который не отдаёт чтений** (1.1). Третий кандидат фиктивный.
- `svr_apply_scheduler:463` — `[arb1, RPC_WARM=Tenderly, RPC_TENDERLY]` — Tenderly дважды.
- `oracle_tx_worker` — клиент берётся из logs-пула один раз и меняется только на ошибке; к голове не
  возвращается (как le-base до R2 п.3).

### 1.7 🟡 WS-ростер

- `WS_ORACLE` = publicnode — единственный кандидат у `price_feed_loop`/`price_worker` (фолбэк —
  Chainstack), у SVR newHeads (без ротации вовсе), у Compound/Morpho WS (выключены).
- `uniswap_ws_worker` — Chainstack → dRPC-key → Dwellir✗.
- ⚠️ Сколько одновременных WSS держит publicnode с одного IP и были ли разрывы — по журналу в A0b.

### 1.8 🟢 Ключи в журнале и телеметрия

- **11 мест** печатают URL срезом `[:40]`–`[:60]` — у ключевых URL в срез попадает начало ключа:
  `sniper_oracle:952,1291`, `price_worker:1377,1522`, `svr_apply_scheduler:355,561`,
  `position_breakdown_worker:204`, `uniswap_ws_worker:443`, `borrow_scanner:316`, `debt_burn_scanner:473`,
  `main.py:724`. Плюс ~22 места печатают сырое исключение (`aiohttp`/`requests` кладут туда полный URL).
- Здоровье пулов видно только по TG-команде `/rpc` (S28); в журнале строки нет — деградацию
  пулов нельзя восстановить задним числом.

---

## 1b. A0b — замер с прода Ohio, 27.09 ~16:00 UTC

Прод: код `b15466f8` (= HEAD по `liquidation_engine_v3/`, кроме документов), работает с **26.09 18:11:17**,
`NRestarts=0` — окно 22 ч, steady state. Флаги в `.env`: `ARB_PROTOCOL_POOL_G7`, `ARB_COLD_POOL_G7`,
`ARB_COLD_POOL_QUOTA_CD`, `ARB_POOL_LONG_CD_STICKY`, `ARB_WARM_POOL_G7`, `ARB_SCANNER_WS_FIX`,
`ARB_FWD_DISCOVERY_RETRY`, `ARB_BROADCAST_DUP_DELIVERY`, `RPC_PROFILE_ENABLED` — **все `true`**.
В `.env` на месте все мёртвые ключевые (Ankr, AllThatNode, BlockReq, Dwellir ×2, GetBlock, Nodereal,
Thirdweb, Tatum) и три Alchemy (гасит политика S26).

### 1b.1 Профиль RPC (`logs/rpc_profile.json`, 78 845 с с рестарта)

**41.1 req/s, 3.24 млн вызовов.** По хостам:

| хост | req/s | ошибок | КБ/с |
|---|---|---|---|
| `arb1.arbitrum.io` | **29.11** | 14 | 71.2 |
| `arbitrum.gateway.tenderly.co` | **11.78** | 71 | 58.4 |
| allthatnode | 0.16 | 3 | — |
| getblock / infura / nodereal / ankr | ≤0.03 | 16 / 5 / 13 / 8 | — |

`arb1` по воркерам: `svr_apply` 8.24 · `sniper_loop` 5.65 · `oracle_tx` 3.62 · breakdown ×4 по ~1.9 ·
`price-http` 0.68 · `near_cascade` 0.60 · `price-onchain-ratio` 0.60 · `util_monitor` 0.47 · `hf_batch` 0.41.

- `sniper_loop` на `arb1` = `eth_blockNumber` **3.52** + `eth_getLogs` **1.69** → это `oracle_logs_loop`
  (единственный поллер в этом потоке), **~5.2 req/s холостых** → «до» для A1.
- 🆕 **`eth_chainId` = 18.24 req/s, 44% всех запросов.** Идёт парой к полезному вызову: `same_asset_seed`
  4.09 chainId на 2.05 `eth_call`, `attack_sweep_0` 2.04 / 1.02, breakdown ~1.27 / 0.64, `svr_apply` 3.19 / 1.59.
  То есть **каждое чтение этих путей платит лишний сетевой обход** — и по latency (attack_window —
  свежесть near-liq), и по лимитам узла. S2a (24.09) видела те же 18.3 req/s как рычаг egress; здесь
  важнее, что это половина нагрузки на Tenderly и треть на `arb1`.

### 1b.2 🆕 Tenderly перегружен attack_window

На Tenderly 11.78 req/s: `same_asset_seed` 6.1, `attack_sweep_0` 3.1, `predictive_arm` 1.0, `util_monitor` 0.5,
ff_worker ×10. Это `attack_window_refresh_worker._PRIMARY_URL = RPC_LAVA or RPC_TENDERLY or RPC_NATIVE`
(§1.6): с 28.08 (Lava мёртв) весь attack-путь сел на Tenderly. Проба с прода в тот же час: Tenderly 429 уже
на 5-м `blockNumber` и на getLogs 500.

### 1b.3 Журнал за 22 ч (`engine_2026-09-26.log`, 419 333 строки)

| тег | строк |
|---|---|
| `oracle_logs_loop → rotating` | **30** — в Infura 402, AllThatNode 429, Nodereal 429, GetBlock 402/429, `arb1` 429 ×5 |
| `[RPC_LOGS_POOL] … →` | 9 — `arb1` 429 → Tenderly → 429 → AllThatNode (`oracle_tx_worker`) |
| `[POSITIONS] warm pool … cooldown` | 20 |
| `[POSITIONS_FETCH] multicall error` | 20 — Nodereal 429 ×8, **Ankr 401 ×8**, Tenderly/`arb1` 429 |
| `read-rpc slow` / `READ_POOL_DEGRADED` | 3 / 0 |
| `[SVR_SCHED] rotate` | 3 |
| `QUOTA:` / `AUTH ERROR` | 0 / 0 (длинные кулдауны S29 работают) |
| receipt 429/timeout · Traceback | 0 · 0 |
| **ключи в журнале** | GetBlock ×16 (`[ORACLE_AIO]`), Ankr ×8 (`[POSITIONS_FETCH]`), Chainstack ×1 |

🔴 **Эпизод 27.09 13:00:29–13:01:11** — момент SVR-apply WBTC (`APPLIED WBTC $84 731`): logs-пул `arb1`
429 → Tenderly 429; warm-пул HOT-позиций (`aave_positions_fetcher`) прошёл **всю** цепочку —
`arb1` 429 → Tenderly 429 → Nodereal 429 → Ankr 401. В ту минуту, когда свежесть позиций важнее всего,
живых кандидатов в пуле не осталось: два живых перегружены нами же, два мёртвы.

### 1b.4 Проба `rpc_probe_prod.py` с Ohio

| переменная | p50 | receipt | mc×100 | logs 40 / 500 | burst 10 |
|---|---|---|---|---|---|
| `RPC_NATIVE` (arb1) | **11** | ✓ | ✓ 29 мс | ✓ / ✓ | 10/10 |
| `RPC_DRPC_KEY` | 14 | ✓ | ✓ 146 | ✓ / 400 | 10/10 |
| `RPC_INFURA` | 23 | ✓ | ✓ 50 | ✓ / ✓ | **8/10** |
| `RPC_CHAINSTACK` | 24 | ✓ | ✓ 82 | ✓ / 403 | 10/10 |
| `RPC_PUBLICNODE` | 26 | 403 | ✓ 64 | 403 / 403 | 10/10 |
| `RPC_POKT_NODIES` | 27 | ✓ | **403** | ✓ / ✗ | 10/10 |
| `RPC_NODIES` | 28 | ✓ | ✓ 78 | ✓ / ✗ | 10/10 |
| `RPC_BLASTAPI` | 30 | ✓ | ✓ 43 | 400 / 400 | 10/10 |
| `RPC_DRPC` | 30 | ✓ | ✓ 261 | ✓ / 400 | 10/10 |
| `RPC_TENDERLY` | 56 | ✓ | ✓ 165 | ✓ / **429** | 10/10, bn **4/5 (429)** |
| `RPC_POCKET` | 169 | ✓ | ✓ 696 | ✓ / ✓ | 10/10 |
| `RPC_ZAN` | 254 | ✓ | ✓ 756 | ✓ / ✓ | 10/10 |
| `RPC_1RPC` | 345 | ✓ | ✓ 523 | ✓ / ✗ | 10/10 |
| `RPC_EXEC_PRIMARY` (sequencer) | — | ✗ | ✗ | ✗ | `-32601` на всё |
| Tatum | — | 429 | 429 | 429 | 0/10 |
| AllThatNode | — | 429 | | | 0/10 (дневная квота — ночью отвечал) |
| Ankr 401 · BlockReq 403 · Dwellir ×2 403 · GetBlock 402 · Nodereal 429 · Thirdweb 401 | — | | | | 0/10 |

Soak на каденции (A0b п.2) не делался: `arb1` держит 29 req/s без системных 429, а голову для
attack_window/SVR выбирать в A3 — soak там, методом того пути (`eth_call`), а не oracle-паттерном.

### 1b.5 Состояние «до» по сессиям

| сессия | метрика «до» (22 ч, код `b15466f8`) |
|---|---|
| A1 | `sniper_loop` на `arb1`: blockNumber 3.52 + getLogs 1.69 req/s; `oracle_logs_loop → rotating` 30 за 22 ч |
| A2 | вызовы на мёртвые хосты ~0.2 req/s (allthatnode 0.16); `[POSITIONS_FETCH]` Ankr 401 ×8, Nodereal ×8; `rotating` в мёртвых 25 из 30 |
| A3 | `eth_chainId` 18.24 req/s (44%); Tenderly 11.78 req/s, 71 ошибка, 429 в пробе; `arb1` 29.11 req/s |
| A4 | borderline-гейты — счётчиков нет (строк не пишут) — «до» не измеримо, приёмка по новым счётчикам |
| A5 | `[SCANNER] WS` 3, `[UNI_WS]` ошибок 1, `price_feed_loop` сбоев 1 — WS стабилен |
| A6 | ключи: GetBlock 16, Ankr 8, Chainstack 1 строк за 22 ч |

---

### 1b.6 Infura — раздельные ключи (27.09, решение пользователя)

До 27.09 v3 и le-base ходили в Infura **одним ключом** (`4db6a5…` в обоих `.env`) — дневной лимит
кредитов делили, из-за чего Infura в обоих движках держали только в хвосте (le-base §2.3: «ключ общий с v3»).
27.09 пользователь выдал ключи с двух разных аккаунтов: v3 — `645b55…`, le-base — `2a575e…`.
Проверены живым `eth_chainId`/`eth_call` (0xa4b1 / 0x2105); **секрет проекта не требуется** — в `.env` не пишем.
Обновлены: локальные `.env` обоих движков; Ohio `/opt/radar/.env` (бэкап `backups/2026-09-27_infura_key/.env`);
le-base `.env`, `.env.live`, `.env.dryrun` (бэкапы `*.bak.<время>_pre_infura_key`). Рестартов не было —
подхватится при следующем деплое/рестарте. Infura теперь — кандидат в резервы (A3/A4), а не только хвост.

---

## 2. Сессии

### A0b · Замер с прода — состояние «до» ✅ 27.09 (результат — §1b)

Только чтение. Нужен выход из auto mode.
1. `rpc_probe_prod.py` с Ohio (таблица 1.1 с продовыми латентностями).
2. Soak на каденции путей: `--soak RPC_NATIVE --hz 4` **поверх живой нагрузки** (есть ли запас у `arb1`),
   `RPC_TENDERLY`, `RPC_POCKET`, `RPC_INFURA` — кандидаты разгрузки.
3. `logs/rpc_profile.json` → вызовы/с по воркерам и эндпоинтам (сколько на самом деле на `arb1`).
4. journald за 24 ч, счётчики по тегам: `429` от `arb1` по пулам, `[ORACLE_AIO] … rotating`,
   `[SNIPER_FAST] read-rpc slow`, `READ_POOL_DEGRADED`, `[POSITIONS] warm pool … cooldown`,
   `[SCANNER]/[BURN_SCAN] WS`, `QUOTA`/`AUTH ERROR`, ключевые хосты с путём (утечки).
5. Серверный `.env`: какие `ARB_RPC_*`/`ARB_WSS_*` заданы (только имена и хосты) и флаги S26/S29.
Выход: заполненные «до» у A1–A6 в этом документе.

### A1 · `oracle_logs_loop` — выключить 🔴 P0

Код: флаг `ARB_ORACLE_LOGS_LOOP` (дефолт — **выкл**, осознанное отступление от «как было», как S26 п.1:
выключенный по умолчанию фикс не снимает нагрузку), `sniper_loop.py:914` не ставит луп в `gather`.
Строка старта `[ORACLE_AIO] oracle_logs_loop disabled (blind since 06.06: proxy addresses)`.
Тест: при выключенном флаге луп не создаётся; при включённом — прежнее поведение.
Приёмка: в `rpc_profile.json` исчезают `blockNumber`/`getLogs` от лупа; 429 от `arb1` (A0b п.4) — снижение;
`[ORACLE_TX]` подтверждения раундов не меняются (они и так шли отсюда).
Откат: `ARB_ORACLE_LOGS_LOOP=true`.

**Сделано 27.09 (код, не задеплоено):**
- `config.ORACLE_LOGS_LOOP_ENABLED` ← `ARB_ORACLE_LOGS_LOOP`, дефолт `false`, причина и замер — в комментарии.
- `sniper_loop`: сборка корутин hot-цикла вынесена в `_hot_coroutines()`; луп добавляется только по флагу,
  иначе строка старта `[ORACLE_AIO] oracle_logs_loop disabled (A1: blind since 06.06 — proxy addresses; …)`.
  Остальные шесть корутин и их порядок — без изменений.
- Проверено, что от лупа никто не зависит: heartbeat/`[LIVENESS]` его не ждут, `_ORACLE_LOGS_URL_POOL`
  остаётся (им пользуются sentinel/poll_fire — не тронуты), событий луп не производил ни разу, значит
  гейтам нечего терять.
- Тесты `tests/test_rpc_a1_oracle_logs_loop_off_2026_09_27.py` (4): флаг выкл — лупа нет и строка старта;
  флаг вкл — прежний набор и порядок; дефолт — выкл; `hot_main` берёт корутины из сборщика.
  Весь набор **816 passed**, `import main` чисто.

Приёмка после деплоя (сравнение с §1b.5): в `rpc_profile.json` строк `sniper_loop|eth_blockNumber|*` и
`sniper_loop|eth_getLogs|*` нет (было 3.52 + 1.69 req/s на `arb1`, плюс Tenderly/AllThatNode); `rotating` — 0
(было 30 за 22 ч); на старте — строка `oracle_logs_loop disabled`; `[ORACLE_TX]` подтверждения и
`[LIVENESS]` N/N — как до деплоя.

### A2 · Карантин по хосту 🔴 P0

Как le-base R3: `config._DEAD_RPC_HOSTS` (хост → «причина, дата»), `_is_dead_rpc` проверяет и URL, и
хост; одна строка старта `[CONFIG] quarantined N: VAR(host→∅)…` без ключей. Все пулы берут URL из
`config.RPC_*` через `_rpc_env` → мёртвые выпадут без правки самих пулов. В карантин (по прогону 1.1,
перемерить в A0b): allthatnode, ankr, blockreq, dwellir, getblock, nodereal, thirdweb, tatum.
`WSS_DWELLIR*` — тоже через `_rpc_env`, значит сканеры стартуют сразу с publicnode.
Тест: ключевой URL на мёртвом хосте → пусто/живой дефолт; ни один пул не содержит карантинный хост.
Приёмка: карты пулов на старте без карантинных; `QUOTA`/`AUTH ERROR`/`read-rpc slow` на них — 0.
Откат: удалить строку карантина.

**Сделано 27.09 (код, не задеплоено):**
- `config._DEAD_RPC_HOSTS` (хост → «причина, дата»): ankr, blockreq, dwellir (HTTP+WSS, оба ключа), getblock,
  nodereal, thirdweb, tatum (+ хост дефолта `RPC_TATUM`). `_is_dead_rpc` проверяет URL и хост
  (регистр/порт не мешают). Все пулы берут URL из `config.RPC_*` через `_rpc_env` → мёртвые выпали из cold/
  logs/protocol-пулов, read-пула sentinel/poll_fire, warm-пула, `:871`-списка breakdown и WS сканеров
  **без правки самих пулов** (проверено: прямых адресов в модулях нет).
- 🆕 Отступление от плана: **AllThatNode не в карантине.** На проде за 22 ч отвечал (~12.6k вызовов,
  3 ошибки): дневная квота, а не мёртвый ключ; половину его трафика давал холостой луп (A1). Остаётся
  хвостом cold/logs/read-пулов под длинным кулдауном S29. Перемерить после деплоя.
- Строка старта — одна: `[CONFIG] quarantined N: VAR(host→host|∅[, paid]), …`. 🆕 Сюда же свёрнута печать
  политики платных S26: она выводила `_mask_rpc_key` — хост + первые 5 и последние 3 символа ключа Alchemy.
  Локально (`.env` с теми же ключами, что прод): `quarantined 17`.
- 🆕 `receipt_collector._receipt_urls`: env-список `ARB_RPC_RECEIPT_URLS` шёл мимо `_rpc_env` — фильтрует
  и мёртвых, и платных (иначе env-список обходил политику S26).
- Ростеры после карантина (локально): cold — arb1, Tenderly, AllThatNode, publicnode, blastapi, nodies,
  Infura, Zan, dRPC-key; logs — arb1, Tenderly, AllThatNode, Infura, Zan; read — arb1, Tenderly,
  AllThatNode, Infura; **warm — arb1, Tenderly** (⚠️ ровно те двое, что в 13:00 дали 429 — пополнить
  живыми в A3 п.3); WSS Dwellir пусты → `borrow_scanner`/`debt_burn_scanner` стартуют с publicnode.
- Тесты `tests/test_rpc_a2_host_quarantine_2026_09_27.py` (8): все 8 ключевых мёртвых URL ловятся по
  хосту; живые (в т.ч. AllThatNode) — нет; откат `_rpc_env` к живому дефолту; строка старта без ключа;
  ни один пул не держит карантинный хост; env-список receipt фильтруется. Весь набор **824 passed**.

Приёмка после деплоя (с §1b.5): строка `quarantined 17` на старте (или 16 без Lava-дубля — зависит от `.env`);
в `rpc_profile.json` нет хостов ankr/nodereal/getblock/blockreq/dwellir/thirdweb/tatum (было ~0.05 req/s и
42 ошибки); `[POSITIONS_FETCH] multicall error` на Ankr/Nodereal — 0 (было 16); ключи Ankr в журнале — 0 (было 8);
`[SCANNER]`/`[BURN_SCAN]` на старте — сразу publicnode, без попытки Dwellir.

### A3 · `eth_chainId` и Tenderly 🔴 P0 (пересобрана по A0b §1b)

1. **Найти источник пары `eth_chainId` + вызов** (18.24 req/s, 44%): вероятно, `Web3`/провайдер
   создаётся на каждый вызов или chainId не кэшируется middleware — проверить в `attack_window_refresh`
   (`same_asset_seed`, `attack_sweep`, `predictive_arm`), `svr_apply_scheduler._make_w3`, breakdown.
   Цель — один chainId на клиента за жизнь процесса. Это и latency attack-пути (минус обход на чтение),
   и половина нагрузки на Tenderly.
2. attack_window: `or`-цепочка → список `[dRPC-key, Chainstack, blastapi, arb1]`-подобный (голова — по
   soak `eth_call` на рабочей каденции с Ohio); Tenderly — в хвост. ⚠️ Квота Chainstack: если ключ общий
   с le-base (там 3M RU/мес на грани), Chainstack сюда не ставить.
3. Warm-пул HOT-позиций: после A2 в нём останутся `arb1` → Tenderly; добавить живых с `aggregate3` ✓
   (dRPC-key, blastapi, Infura), чтобы эпизод 13:00 (§1b.3) не оставлял пул пустым.
4. SVR: убрать дубль Tenderly, добавить живой третий.
Приёмка: `eth_chainId` req/s и Tenderly req/s/ошибки в `rpc_profile.json` — в обоих состояниях;
`[POSITIONS_FETCH] multicall error` на следующем движении цены — без полного каскада.

**Сделано 27.09 (код, не задеплоено):**

*Chainstack (вопрос к п. 2).* Platform API по ключу пользователя: в аккаунте (орг. LEFL) **один узел —
Arbitrum v3** (отпечаток пути совпадает с `.env` v3); узел le-base — в другом аккаунте. Квоту **не делят**.
HTTP-трафика v3 на Chainstack сейчас почти нет (только WSS). В голову attack_window всё равно не ставили:
Developer-план ≈ 1.1 req/s в среднем, attack-путь — ~3.4 req/s.

1. **`eth_chainId`** — источник найден точно: `ValidationMiddleware` web3 7.14.1 (`middleware/validation.py:140`)
   на каждый `eth_call` зовёт `w3.eth.chain_id` без кэша, **дважды** (запрос и ответ). Замер тем же web3:
   `contract.call()` = `[eth_chainId, eth_call, eth_chainId]`, без middleware — `[eth_call]`. Других
   источников нет (соотношение 2:1 у всех воркеров профиля).
   Фикс — `core/web3_no_chainid_validation.py`: убирает `"validation"` из `RequestManager.get_default_middleware`
   (Web3 и AsyncWeb3), ставится в `main.py`/`hot_main.py` сразу за FIX-WEB3-LOCK — до первого провайдера
   (пулы создают `Web3` при импорте; проверено, что и они собраны без него). Флаг `ARB_WEB3_SKIP_CHAINID_VALIDATION`
   (дефолт `true`, откат `false`), читается из env без `config`. Строка старта `[WEB3_CHAINID] ✅ …`.
   Что теряем: проверку `chainId` в параметрах tx — наши чтения его не передают, tx движок подписывает сам
   (`eth_sendRawTransaction` middleware не проверяет), цепь сверяется на старте в `main.py`.
2. **attack_window** — `or`-цепочка → `_PRIMARY_URLS` с ротацией для **всех четырёх** клиентов (sweep/seed/
   arm/evict), `_on_rpc_error` (счётчик по хосту, строка `[ATTACK_REFRESH] rpc error #N [tag] on <host> → <host>`
   первые 5, затем каждая 20-я), возврат к голове раз в 60 с, `get_attack_rpc_stats()`. 🆕 seed/arm/evict на
   отказе раньше **молча пропускали цикл** на том же узле (19 ошибок на Tenderly за 22 ч — ни строки в журнале).
   Порядок — soak с Ohio методом пути (aggregate3 ×15 `getUserAccountData`, 3.5 Гц, 10 мин, параллельно):

   | узел | ok | p50 | p95 |
   |---|---|---|---|
   | publicnode | 2099/2099 | **29 мс** | **40 мс** |
   | blastapi | 2099/2099 | 38 мс | 45 мс |
   | dRPC-key | 2088/2088 | 117 мс | 262 мс |
   | Tenderly | не гоняли (на пределе, 429 в пробе) | 56 (проба) | — |

   → **publicnode → blastapi → dRPC-key → Tenderly**; `arb1` — по-прежнему одноразовый фолбэк свипа
   (10.06 воркер увели с него из-за 429). ⚠️ publicnode на Base под 4 Гц `getLogs` давал 429 и расходящиеся
   реплики (le-base R2) — здесь `eth_call @latest` на 3.5 Гц 10 мин чисто; если после деплоя `rpc error`
   на publicnode станут частыми — поменять местами с blastapi (одна строка).
3. **warm-пул HOT** (`_WARM_POOL_URLS` и direct-список `:871`): после `arb1`, Tenderly — **blastapi, dRPC-key**
   (aggregate3 ✓ с Ohio). Порядок «сначала arb1» не менялся — это резерв на эпизод вида 13:00.
4. **SVR**: `list(dict.fromkeys(arb1, RPC_WARM, Tenderly, nodies))` — дубль Tenderly убран, третий живой —
   nodies (без ключа, 28 мс, getLogs 40 ✓). Infura не брали — на момент правки ключ был общий с le-base (§1b.6).
5. `scripts/rpc_probe_prod.py --soak-call VAR --hz N` — soak методом attack-пути.
6. Тесты `tests/test_rpc_a3_chainid_attack_warm_2026_09_27.py` (9): патч даёт ровно `[eth_call]`; флаг выкл —
   апстримные `[eth_chainId, eth_call, eth_chainId]` (он же сторож: если web3 перестанет так делать —
   тест скажет); патч стоит до первого провайдера; порядок attack и голова publicnode; ротация всех клиентов и
   счётчики; возврат к голове; нет молчаливых пропусков; warm-пул с живым резервом; SVR без дубля.
   Весь набор **833 passed** (в т.ч. в порядке «после `import main`»).

Приёмка после деплоя (с §1b.5): `eth_chainId` в `rpc_profile.json` ≈ 0 (было 18.24 req/s, 44%); общий
req/s движка ≈ 41 − 18 − 5 (A1) ≈ **18 req/s**; Tenderly ≤ 1 req/s (было 11.78, 71 ошибка); attack-воркеры в
профиле на publicnode; `[ATTACK_REFRESH] rpc error` — единичные с возвратом к голове; строка
`[WEB3_CHAINID] ✅` на старте. Побочно ждём падения egress (chainId — ~37 КБ/с накладных по S2a).

### A4 · Статические цепочки → список с ротацией 🟡 P1

1. Гейты 11/12: общий `requests.Session` (keep-alive), список `arb1 → Tenderly → Pocket`, второй URL
   при транспортном отказе, счётчики `ok/fail/by_host` и строка в heartbeat. Бюджет 0.5 с сохраняется.
2. ~~`attack_window_refresh`: список с ротацией вместо `or`-цепочки~~ — ✅ сделано в A3.
3. `price_worker` HTTP: убрать `RPC_EXEC_PRIMARY` (send-only) из кандидатов чтения.
4. `oracle_tx_worker`: возврат к голове logs-пула раз в 60 с.
Тесты: отказ первого URL → второй; sequencer не в кандидатах чтения.

**Сделано 27.09 (код, не задеплоено):**
1. **Гейты 11/12 + applied-фолбэк SVR** (`sniper_gates._fetch_borderline_hf`, `_fetch_corr_borderline_hf`,
   🆕 `_fetch_applied_price` — третий такой же вызов, в плане не значился): общий `_gate_eth_call()`.
   Список `_GATE_READ_URLS` = **arb1 → publicnode → blastapi → Tenderly** (arb1 первым — канонический `latest`
   для borderline; мёртвые отфильтрованы). `requests.Session` на поток (вызовы из пула `asyncio.to_thread`,
   общий Session не потокобезопасен). Общий бюджет прежний — 0.5 с, попытка ≤ 0.35 с. Ответ контракта
   (`result` или `execution reverted`) — финальный; транспорт/HTTP≠200/ошибка узла (429, -32005) — следующий
   узел, сбойный — в кулдаун 30 с. Счётчики `get_gate_rpc_stats()` (ok/fail по хостам, `exhausted`) и строка
   `[GATE_RPC] fail #N [tag] <host>: <причина>` (первые 5, затем каждая 20-я). Семантика «нет ответа → кэш не
   обновляется → гейт видит “не знаю”» сохранена — но теперь это после второго живого узла и видно в счётчике.
   Живая проверка (с Mac): 20/20 с arb1; тёплый сокет p50 190 мс против 295 у прежнего «соединение на вызов».
2. ✅ attack_window — сделано в A3.
3. **price_worker**: третий кандидат чтения (`RPC_EXEC_PRIMARY` = sequencer, `-32601` на любое чтение) →
   `RPC_READ_RESERVE` = blastapi; кандидаты собираются при вызове (`_read_rpc_candidates()`), чтобы подмена
   глобалов в тестах работала. Тест S32 переведён с `RPC_EXEC_PRIMARY` на `RPC_READ_RESERVE`.
4. **oracle_tx_worker**: раз в 60 с — повторный выбор клиента в logs-пуле (score вернёт arb1 после его кулдауна);
   строка `[ORACLE_TX] repick → <host> (было <host>)` только при смене.
5. Тесты `tests/test_rpc_a4_static_chains_2026_09_27.py` (8): отказ → следующий узел + кулдаун; 429/-32005 —
   не ответ; revert — финальный ответ без второго узла; бюджет; список гейтов (arb1 первым, живые);
   в трёх функциях нет одиночного `post`; price_worker без sequencer; repick в oracle_tx. Весь набор **841 passed**.

Приёмка после деплоя: `[GATE_RPC] fail` — единичные; `[ORACLE_TX] repick → arb1…` после эпизодов 429 (было:
9 цепочек за 22 ч без возврата); в `rpc_profile.json` строки гейтов (`asyncio_*`/`to_thread`) без `eth_chainId`
и без роста новых TCP-соединений (`new_tcp_conn_per_sec` было 10.4).

### A5 · WS 🟡 P1

1. SVR newHeads — список кандидатов и переподключение на следующий (сейчас один URL).
2. `debt_burn_scanner` — проверить, нужен ли ему фикс S32 (как `borrow_scanner`).
3. По A0b: если publicnode рвёт соединения — развести потребителей (price → publicnode, SVR/uni → Chainstack).

**Сделано 27.09 (код, не задеплоено):**

Состояние после A2: у **четырёх** WS-воркеров остался один кандидат (Dwellir выпал карантином).

| воркер | было | стало |
|---|---|---|
| SVR newHeads (+ `SecondaryRoundIdUpdated`, досрочный unlock Atlas) | 1 URL (`WS_ORACLE or WSS_EXEC or …`), `except: sleep 2` без строки, всегда тот же адрес | publicnode → Chainstack → dRPC-key, ротация, строка с хостом |
| `debt_burn_scanner` | `[Dwellir-2✗, publicnode]` + дефект S32 «отказ > 10 с = стабильно» | publicnode → Chainstack → dRPC-key, ротатор |
| `uniswap_ws` | `Chainstack or dRPC-key or Dwellir or WS_ORACLE` — один адрес на жизнь процесса | тот же порядок списком с ротацией |
| `borrow_scanner` | `[Dwellir✗, publicnode]` — S32-логике переключаться некуда | + Chainstack, dRPC-key (S32-логика не тронута) |

- `services/ws_rotator.py`: `ws_candidates()` (без дублей, карантин A2, политика платных) и `WsRotator` —
  «стабильно» только если подписка встала **и** соединение прожило ≥ 60 с (правило S32); иначе отказ,
  2 подряд — следующий; возврат к голове через 10 мин; в журнал — только хост
  (`[SVR_SCHED] WS fail #N (<host>, subscribed|not subscribed, Ns): …`, `WS switching → <host>`).
  🆕 SVR: пустой ответ на `eth_subscribe newHeads` теперь отказ (раньше «armed» печатался и при нём).
- Проверка кандидатов с Ohio **методом пути** (connect + `eth_subscribe newHeads` + `logs` + 5 заголовков):
  publicnode 90 мс / 1.09 с, Chainstack 78 мс / 1.09 с, dRPC-key 44 мс / 1.39 с — все ✓;
  Zan — `logs`-подписка не встала (в списках его нет).
- Ключи: `ws_url[:45]`/`[:50]` у SVR, `[:50]` у UNI, `[:60]` у BURN/SCANNER — заменены хостом (4 из 11 мест §1.8).
- Тесты `tests/test_rpc_a5_ws_rotation_2026_09_27.py` (9): фильтр кандидатов; долгий обрыв ≠ отказ;
  медленный провал connect (22 с) = отказ; короткая жизнь после подписки = отказ; возврат к голове;
  один кандидат не падает; в строке хост, не ключ; три воркера на ротаторе, «> 10 с» снят; у borrow есть
  запасные. Весь набор **850 passed**. ⚠️ Сами циклы переподключения живьём не гонялись — только ротатор
  юнит-тестами и эндпоинты пробой; поведение — в приёмке после деплоя.

Приёмка после деплоя: на старте `[SVR_SCHED] newHeads thread started → publicnode → chainstack → drpc`,
`newHeads WS armed (<host>)`, `[UNI_WS] WS candidates: …`, `[BURN_SCAN] WebSocket subscribed (<host>)`;
`WS fail`/`switching` — единичные (A0b: WS стабилен, 3+1+1 события за 22 ч); ключей WSS в журнале — 0.

### A6 · Гигиена и документация 🟢 P2

1. `services/url_mask.py` (`host_of`, `mask_urls`) — перенос из le-base R7; применить в 11 местах 1.8 и
   в печати исключений RPC-путей. Тест: ни одного `print(…url[:N]…)` в `workers/`/`services/`.
2. `services/rpc_health.py` — строка `[RPC] 300s: cold a/b · logs a/b · read a/b | quarantined=K | top_err: …`
   в heartbeat (не чаще 30 с — урок le-base R7).
3. `RPC_MAP.md` §0 — из кода (роль → порядок), §0.1 живость, регламент: `rpc_probe_prod.py` раз в неделю.
Приёмка: `journalctl -u radar | grep -E "infura\.io/v3/|chainstack\.com/|drpc\.live/|zan\.top/"` → 0.

**Сделано 27.09 (код, не задеплоено):**
1. 🆕 Иначе, чем в плане: маска стоит **на выходе в лог**, а не в каждом `print`. На RPC-путях ~80 мест печатают
   сырое исключение (aiohttp/requests/web3 кладут туда полный URL) — точечная правка оставила бы дыру в каждом
   следующем. `services/url_mask.py` (перенос `host_of`/`mask_urls` из le-base R7) + `mask_keys()`: в URL
   заменяются только сегменты пути, похожие на ключ (≥16 `[A-Za-z0-9_-]`, не `0x…`), и query целиком —
   ссылки `arbiscan.io/tx/0x…` и адреса остаются. Подключено в `core/logger._TeeLogger.write` (файл + journald)
   и обёрткой `stderr` (трейсбеки). Проверено на форматах из журнала: Ankr (`[POSITIONS_FETCH]`, requests),
   GetBlock (`[ORACLE_AIO]`, aiohttp `url=URL(…)`), Chainstack (web3 `Could not connect to`), Infura, Zan, dRPC.
2. Срезы URL `[:40]`/`[:60]` (срез отрезает ключ до 2–10 символов — маска такой хвост не узнает): оставшиеся 6
   (`sniper_oracle` ×2, `price_worker` ×2, `position_breakdown_worker`, `main.py`) → `host_of` (4 закрыла A5).
3. `services/rpc_health.summary()` → строка сразу за `[LIVENESS] snapshot` (раз в 600 с):
   `[RPC] 600s: cold 9/9 · logs 5/5 · read 4/4 · warm 4/4 | gate ok= fail= exhausted= | attack ok= fail= rot= head=… |
   ws SVR_SCHED=host(fN) … | quarantined=17` — приросты за окно; модули только из `sys.modules`, не бросает.
   `WsRotator.REGISTRY` + `total_fails` для WS-части.
4. `docs/RPC_MAP.md`: новый §0 (роль → порядок **из кода**), §0.1 живость, §0.2 регламент; прежние §0–13 — под «История».
5. Тесты `tests/test_rpc_a6_hygiene_2026_09_27.py` (7): маска на 7 форматах; хеши/адреса/чистые URL целы; логгер
   маскирует файл и терминал; stderr; ни одного среза URL в `print` по `workers/services/core/tg/main/hot_main`;
   строка `[RPC]` — приросты за окно; liveness её печатает. Весь набор **857 passed**.

---

## 2.1 Общий деплой A1–A6 на Ohio — чек-лист

Прод: код `b15466f8`, работает с 26.09 18:11 (рестарт разрешён, правило 2 ч выполнено). Всё — по «да» пользователя.

1. `./deploy.sh` (сухой прогон) — сверить построчно с `git diff --name-only b15466f8..HEAD -- liquidation_engine_v3/`.
   Новые модули: `core/web3_no_chainid_validation.py`, `services/url_mask.py`, `services/ws_rotator.py`,
   `services/rpc_health.py`; удалений нет.
2. `.env` **не правится**: новые флаги по умолчанию уже в нужном положении (`ARB_ORACLE_LOGS_LOOP=false`,
   `ARB_WEB3_SKIP_CHAINID_VALIDATION=true`); ключ Infura уже заменён (§1b.6).
3. На хосте до рестарта: `venv/bin/python -c "import main"`. Pytest на сервере читает боевой `.env` — известные
   6 «дефолт флага» падают, это норма (OHIO.md).
4. `./deploy.sh --go --restart --tag RPC-A1-A6` → `./healthcheck.sh`.
5. Старт — глазами: `[WEB3_CHAINID] ✅`, `[CONFIG] quarantined N` (без ключей), `[ORACLE_AIO] oracle_logs_loop disabled`,
   `[ATTACK_REFRESH] worker started … primary=publicnode → blastapi → drpc → tenderly`,
   `[SVR_SCHED] newHeads thread started → …` и `armed (<host>)`, `[UNI_WS] WS candidates`, `[BURN_SCAN] … subscribed (<host>)`,
   `[LIVENESS] N/N`, `nonce bootstrapped`, `SCANNER WebSocket subscribed`.
6. Приёмка — не раньше ~20 мин прогрева, окно ≥2 ч steady state, сравнение с §1b.5:

| метрика | до (22 ч, `b15466f8`) | ожидание |
|---|---|---|
| req/s движка (`rpc_profile.json`) | 41.1 | ≈ 18 |
| `eth_chainId` req/s | 18.24 (44%) | ≈ 0 |
| `sniper_loop` blockNumber+getLogs | 5.2 req/s | 0 |
| Tenderly req/s / ошибки | 11.78 / 71 | ≤ 1 / единичные |
| мёртвые хосты в профиле | ~0.05 req/s, 42 ошибки | 0 |
| `oracle_logs_loop → rotating` | 30 | 0 |
| `[POSITIONS_FETCH]` Ankr/Nodereal | 16 | 0 |
| ключи в журнале | 25 строк | 0 (`grep -E "/[0-9a-f]{32}"` по ключевым хостам) |
| `[ATTACK_REFRESH] rpc error`, `[GATE_RPC] fail`, `WS fail` | нет счётчиков | единичные, `[RPC]` раз в 600 с |
| egress (sar `ens34` TX) | ~95 КБ/с | ниже (chainId ≈ 37 КБ/с накладных по S2a) |
| CPU движка | 17.9% ядра | не выше |

Откат: `./deploy.sh --tag` на предыдущий прод-тег; или флаги без редеплоя — `ARB_ORACLE_LOGS_LOOP=true`,
`ARB_WEB3_SKIP_CHAINID_VALIDATION=false` (+ рестарт).

---

## 2.2 Деплой 27.09 16:53:47 UTC — факт

- Сухой прогон `deploy.sh`: 31 файл, **совпадает с `git diff b15466f8..HEAD` один в один**, удалений 0.
- `deploy.sh --go` без рестарта → на хосте `import main` с боевым `.env` (arm64): чисто, `[WEB3_CHAINID] ✅`,
  `quarantined 13` (3 Alchemy по политике + 10 карантин; только хосты).
- Состояние «до» — финальный снимок профиля перед рестартом (22.7 ч): **41.16 req/s**, `eth_chainId` 18.27,
  arb1 29.15, Tenderly 11.81; sar за последний час: TX `ens34` 111.5 КБ/с (в окно попали soak-замеры A3),
  CPU 16.7% ядра, RSS 265 МБ.
- `deploy.sh --go --restart --tag RPC-A1-A6` → старт 16:53:47, `NRestarts=0`. healthcheck: active, Traceback 0,
  kill switch 0, HEAD == задеплоенный (`7001e69b`).
- Стартовые строки §2.1 п.5 — все на месте: attack `publicnode → blastapi → drpc → tenderly`, `oracle_logs_loop
  disabled`, SVR newHeads + SecondaryRound armed (publicnode), UNI/BURN/SCANNER subscribed, cold-пул 9 провайдеров
  (было 15), nonce 3204. **Ключей в журнале с рестарта — 0.**
- Ключ Infura (§1b.6) подхвачен этим рестартом.

Приёмка по таблице §2.1 п.6 — окно с ~17:15 (после прогрева), не раньше **~19:15 UTC**.

**Первые 300 с нового процесса (16:53–16:58, прогрев — не приёмка):** 41.16 → **22.73 req/s**; `eth_chainId`
18.27 → **0.02/s**; publicnode 4.18 req/s (attack), 0 ошибок; blastapi 0.96; `sniper_loop` getLogs — нет.

🔴 **Дефект A4, найден на проде через 5 мин:** Tenderly всё ещё 4.86 req/s, из них **`oracle_tx` 3.08**. На старте
arb1 отдал 429 (16:53:54) → oracle_tx ушёл на Tenderly, и **ни одного `[ORACLE_TX] repick`**. Причина: repick
спрашивал `get_logs_w3()`, а тот выбирает **по score из истории**: у arb1 после 429 score низкий, новых вызовов
через пул он не получает — score не восстанавливается никогда. До A3 это маскировал перегруженный Tenderly: его
собственные 429 выталкивали воркер обратно; после A3 Tenderly разгружен, и воркер на нём застревает.
Последствие — подтверждение раундов через узел ~56 мс вместо 11 мс и +3 req/s на Tenderly (раунды подтверждаются).
**A4-hotfix** (код, не задеплоено): `rpc_logs_pool.get_head_logs_w3()` — первый доступный **по порядку списка**
(arb1 первым), без score; repick в oracle_tx — через него. 2 теста; весь набор **859 passed**.
Деплой — по решению пользователя (правило «рестарт не чаще раза в 2 ч»: следующий не раньше ~18:54).

---

## 2.3 Приёмка A1–A6 — 28.09 05:15 UTC (окно 12.3 ч, код `7001e69b`)

Будильник на 19:15 сработал с опозданием (лимит сессии) → окно **16:53:47 → 05:15, 12.3 ч steady state**
(лучше плановых 2 ч). `NRestarts=0`, `[LIVENESS] 20/20`. Файров в окне не было (рынок) — пути гейтов/receipt
под нагрузкой не проверены (`gate ok=2`).

| метрика | до (22.7 ч, `b15466f8`) | после (12.3 ч, `7001e69b`) | |
|---|---|---|---|
| req/s движка (накопительно) | 41.16 | **19.52** (−53%) | ✅ |
| `eth_chainId` | 18.27/с (44.4%) | **0.02/с** (0.1%) | ✅ |
| новых TCP-соединений | 6.40/с | **1.71/с** | ✅ |
| host TX / RX (профайлер) | 92.4 / 101.1 КБ/с | **82.9 / 73.3** | ✅ −10% / −27% |
| arb1 | 29.15 req/s, 14 ошибок | **11.75**, 10 | ✅ |
| Tenderly | 11.81 req/s, 76 ошибок | **3.34**, 6 (из них SVR 2.32 — см. ниже) | 🟡 |
| publicnode (attack) | — | 4.15 req/s, 41 ошибка (~0.02% вызовов) | ✅ |
| мёртвые хосты | 7 хостов, 45 ошибок | **0** | ✅ |
| `sniper_loop` getLogs | 1.70/с | 0.07 (sentinel) | ✅ |
| `oracle_logs_loop → rotating` | 30 / 22 ч | **0** | ✅ |
| `[POSITIONS_FETCH]` на мёртвых | 16 | **0** (4 — arb1/Tenderly 429 в 2 эпизодах) | ✅ |
| ключи в журнале | 25 строк / 22 ч | **0** | ✅ |
| CPU процесса | 16.0% | **12.5%**, RSS 226 МБ (было 265) | ✅ |
| Traceback / kill switch / REVERT | 0 | 0 | ✅ |
| `[RPC]` раз в 600 с | нет | есть; cold 9/9 · logs 5/5 · read 4/4 · warm 4/4 | ✅ |

Наблюдения:
- **Каскад warm-пула 22:30:44** (arb1 429 → Tenderly 429) — дальше ошибок нет: подхватили новые резервы
  blastapi/dRPC-key (A3 п.3). До A3 тот же эпизод 13:00 дошёл до Nodereal 429 → Ankr 401.
- **SVR WS 04:25:12**: publicnode отклонил `eth_subscribe newHeads` (`-32005 rate limit`) → `WS fail #1`,
  переподключение успешно (A5: раньше печаталось «armed» с пустой подпиской).
- arb1 изредка подвисает: 6 × `read-rpc slow` за 12 ч (receipt 22 с, getLogs 16 с) — кулдаун 120 с отработал,
  `READ_POOL_DEGRADED` 0.
- attack: ~2 500 ok / 10 мин, `rpc error` ~40 за 12 ч, каждый раз `возврат к голове` через 60 с.
- 🔴 **SVR застрял на Tenderly**: 22:30:44 `rotate → [1]` (arb1 429) — и ~6.5 ч там (2.32 req/s). У v3-SVR нет
  возврата к голове (в le-base — R6). Тот же класс, что дефект oracle_tx (§2.2). SVR в окне apply опрашивает
  `getAssetPrice` — детект применения цены шёл через узел ~56 мс вместо 11. → в хотфикс.
- oracle_tx: один `repick → arb1` (18:16:14) — старый score-выбор вернул случайно (после 429 Tenderly); хотфикс нужен.

**Вывод: A1–A6 приняты.** Два дефекта «нет возврата к голове» (oracle_tx, SVR) — хотфикс §2.4.

---

## 2.4 A4-hotfix — 28.09 05:21:06 UTC (`545266f6`, тег `prod-2026-09-28-RPC-A4-hotfix`)

Состав: `rpc_logs_pool.get_head_logs_w3` + repick oracle_tx по порядку (§2.2, `493f89d2`) и **возврат SVR HTTP к
голове** раз в 60 с (найдено приёмкой §2.3, `545266f6`). Сухой прогон — 5 файлов = `git diff 7001e69b..HEAD`,
удалений 0; `import main` на хосте чисто; рестарт через 12 ч после предыдущего (правило 2 ч соблюдено);
healthcheck: active, Traceback 0, kill switch 0, HEAD == прод.

Первые 420 с (прогрев):
| | до хотфикса (окно 12.3 ч) | после |
|---|---|---|
| oracle_tx на arb1 / Tenderly | часть окна на Tenderly (0.37 req/s ср.) | **3.78 / 0** |
| SVR после 429 arb1 | 22:30:44 → Tenderly, ~6.5 ч | 05:22:17 rotate → 05:23:19 **возврат к голове (62 с)** |
| `eth_chainId` | 0.02/с | 0.02/с |

⚠️ Путь repick oracle_tx живьём ещё не отработал (стартового 429 у oracle_tx не было) — покрыт тестом; проверить
по журналу при первом `[RPC_LOGS_POOL] arb1 error` → должен быть `[ORACLE_TX] repick → arb1…` в пределах ~60–180 с.

---

## 3. Не делаем в этом плане

- ❌ Платные RPC.
- ❌ Broadcast (`_BROADCAST_URLS`, Kairos) — закрыт S27, нужен отдельный протокол с реальными tx.
- ❌ Receipt-цепочку — закрыта S26 (живые, порядок по замеру); трогаем только если A0b покажет отказы.
- ❌ Логику гейтов и пороги — режим верификации.
- ❌ Починку `oracle_logs_loop` на агрегаторы — см. 1.2 (второй поллер того же события).

## 4. Журнал

| дата UTC | сессия | коммит | что | «до» |
|---|---|---|---|---|
| 2026-09-28 | Приёмка + hotfix | (этот коммит) | A1–A6 приняты (12.3 ч: 41.16 → 19.52 req/s, chainId → 0.02, TCP 6.4 → 1.7/с, CPU 16 → 12.5%, ключи 0); хотфикс на проде 05:21 — oracle_tx на arb1, SVR возвращается к голове за 62 с | SVR 6.5 ч на Tenderly |
| 2026-09-28 | SVR head-return | `545266f6` | возврат SVR HTTP к голове | — |
| 2026-09-27 | A4-hotfix | `493f89d2` | repick oracle_tx — голова logs-пула по порядку, не по score (прод: застрял на Tenderly после стартового 429); деплой 16:53 — факт §2.2 | oracle_tx 3.08 req/s на Tenderly, 0 repick |
| 2026-09-27 | A6 | `7001e69b` | маска ключей на выходе в лог (`core/logger` + stderr), 6 срезов → `host_of`, строка `[RPC]`, `RPC_MAP.md` §0 из кода, чек-лист деплоя §2.1; 7 тестов; 857 passed | 25 строк с ключами за 22 ч; здоровья RPC в журнале нет |
| 2026-09-27 | A5 | `2984edc7` | `services/ws_rotator` (правило S32), SVR newHeads / burn / uni на ротации, borrow + запасные; кандидаты проверены с Ohio методом пути; 9 тестов; 850 passed | 1 WS-кандидат у 4 воркеров; SVR — ошибки без журнала |
| 2026-09-27 | A4 | `34f69bb6` | `_gate_eth_call` (гейты 11/12 + applied-фолбэк: список, keep-alive, бюджет 0.5 с, счётчики), price_worker без sequencer, oracle_tx repick 60 с, 8 тестов; 841 passed | одиночный `post` без сессии и счётчиков; 9 цепочек logs-пула без возврата |
| 2026-09-27 | A3 | `47a235b2` | патч `ValidationMiddleware` (2× chainId на eth_call), attack_window — ротация publicnode→blastapi→dRPC-key→Tenderly по soak, warm-пул/SVR с живым резервом; Chainstack не общий; Infura — раздельные ключи (§1b.6), 9 тестов; 833 passed | chainId 18.24 req/s (44%); Tenderly 11.78 req/s, 71 ошибка |
| 2026-09-27 | A2 | `9721b153` | `_DEAD_RPC_HOSTS` (7 провайдеров), одна строка `quarantined` (заодно без обрывка ключа Alchemy), фильтр env-списка receipt, 8 тестов; 824 passed; AllThatNode оставлен (квота) | мёртвые в 6 списках; Ankr/Nodereal 16 ошибок `[POSITIONS_FETCH]` за 22 ч |
| 2026-09-27 | A1 | `2350bdfa` | флаг `ARB_ORACLE_LOGS_LOOP` (дефолт выкл), `_hot_coroutines()`, строка старта, 4 теста; 816 passed | 5.2 req/s холостых на arb1, 30 rotating / 22 ч |
| 2026-09-27 | A0b | `900d3551` | замер с Ohio: профиль 22 ч, журнал, проба; `arb1` 29 req/s без системных 429, Tenderly перегружен attack_window, `eth_chainId` 44%, каскад warm-пула 13:00; A3 пересобрана | «до» — §1b.5 |
| 2026-09-27 | A0 | `91d41d47` | ревизия кода, `scripts/rpc_probe_prod.py`, локальный прогон (8 ключевых мертвы, sequencer send-only), проверка прокси/агрегаторы 0/214 | — |
