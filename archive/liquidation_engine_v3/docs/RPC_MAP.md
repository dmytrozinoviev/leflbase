# RPC Map — Liquidation Engine V3

> ⚠ **11.10.2026: карта на 27.09 — отстала.** После неё: M5 (Chainstack + `ARB_SVR_RPC_FAILOVER`, 02.10), pokt убран из SVR
> (`SVR_NOPOKT`), платный Ankr в горячем пути (`ANKR_ON`, 07.10). Актуальная картина обоих движков —
> [`../../liquidation_engine_v4/docs/2026-10-08_RPC_REVISION_BOTH_ENGINES.md`](../../liquidation_engine_v4/docs/2026-10-08_RPC_REVISION_BOTH_ENGINES.md) и `.claude/OHIO.md`.

> **Обновлено 27.09 (A6 RPC-ревизии, [`2026-09-27_RPC_REVISION_V3.md`](2026-09-27_RPC_REVISION_V3.md)).**
> §0 снят **из кода** (импорт модулей после карантина A2, код `A1–A6`), а не переписан руками.
> Разделы ниже «История» — состояние до 27.09, §14–15 (S26/S27, 24.09) по-прежнему верны по фактам замеров.

---

## 0. Роль → эндпоинты (порядок из кода, 27.09)

| Роль | Порядок | Выбор / ротация |
|---|---|---|
| **Broadcast** | `arb1-sequencer` → `arb-pokt.nodies.app` + Kairos EL | параллельно (S27) |
| **Receipt / реплей** | arb1 → pokt-nodies → nodies → blastapi → Infura → Chainstack → Tenderly | опрос до вердикта, 3 узла (S26) |
| **Гейты 11/12 borderline + applied-фолбэк SVR** | arb1 → publicnode → blastapi → Tenderly | `_gate_eth_call`: бюджет 0.5 с, кулдаун 30 с (A4) |
| **attack_window** (sweep/seed/arm/evict) | publicnode → blastapi → dRPC-key → Tenderly · фолбэк свипа arb1 | ротация на отказе, возврат к голове 60 с (A3) |
| **warm-пул HOT (breakdown)** | arb1 → Tenderly → blastapi → dRPC-key | priority-first + кулдаун (S32 G7) |
| **read sentinel / poll_fire** | arb1 → Tenderly → AllThatNode → Infura | общий slow-кулдаун 120 с |
| **oracle_tx_worker** (подтверждение раундов, агрегаторы) | logs-пул | score + repick 60 с (A4) |
| **cold-пул** | arb1 → Tenderly → AllThatNode → publicnode → blastapi → nodies → Infura → Zan → dRPC-key | priority-first, 3 req/s |
| **logs-пул** | arb1 → Tenderly → AllThatNode → Infura → Zan | score, HIGH 4 / LOW 2 req/s |
| **SVR HTTP** (getLogs/getAssetPrice) | arb1 → Tenderly → nodies | ротация (A3 — без дубля) |
| **price_worker чтения на старте** | Tenderly → arb1 → blastapi | по списку (A4 — без sequencer) |
| **WS цены** (`price_feed_loop`, `price_worker`) | publicnode → `WS_ORACLE_FALLBACK` (прод: Chainstack) | backoff → фолбэк |
| **WS SVR newHeads + SecondaryRound, burn** | publicnode → Chainstack (прод) → dRPC-key | `WsRotator` (A5) |
| **WS uniswap** | Chainstack → dRPC-key → publicnode | `WsRotator` (A5) |
| **WS borrow_scanner** | publicnode → Chainstack (прод) → dRPC-key | S32-логика |
| **Sequencer feed** | `wss://arb1.arbitrum.io/feed` | — |
| ~~oracle_logs_loop~~ | выключен флагом `ARB_ORACLE_LOGS_LOOP` (A1: слеп с 06.06, прокси вместо агрегаторов) | — |

Сквозное: `ValidationMiddleware` web3 снят (A3, `ARB_WEB3_SKIP_CHAINID_VALIDATION`) — 0 `eth_chainId` на чтение;
ключи в журнале маскирует `core/logger` (A6); здоровье — строка `[RPC]` рядом с `[LIVENESS] snapshot` (раз в 600 с).

### 0.1 Живость провайдеров (проба с Ohio 27.09 ~16:00, `scripts/rpc_probe_prod.py`)

- **Живые, быстрые:** arb1 11 мс · dRPC-key 14 · Infura 23 (свой ключ с 27.09) · Chainstack 24 · publicnode 26 ·
  pokt-nodies 27 · nodies 28 · blastapi 30 · dRPC 30 · Tenderly 56 (429 под нашей нагрузкой до A3).
- **Живые, медленные:** Pocket 169 · Zan 254 · 1rpc 345.
- **Ограничения по методам:** publicnode — нет receipt/getLogs (403); blastapi — getLogs ≤10 блоков; pokt-nodies —
  нет тяжёлого aggregate3 (403); dRPC — `eth_call` на историческом блоке `Unknown state`; Chainstack — нет getLogs;
  **arb1-sequencer — только отправка** (`-32601` на любое чтение).
- **Карантин по хосту (A2):** Ankr 401, BlockReq 403, Dwellir ×2 403, GetBlock 402, Nodereal 429, Thirdweb 401, Tatum 429.
- **Квота, не мёртв:** AllThatNode (дневной лимит — выжигал холостой луп A1).

### 0.2 Регламент

- `scripts/rpc_probe_prod.py` с Ohio — раз в неделю и перед любой правкой ростера (запуск через stdin, см. докстринг).
- Для постоянного опроса — soak методом пути на рабочей каденции: `--soak VAR --hz N` (getLogs-поллер),
  `--soak-call VAR --hz N` (aggregate3, attack-путь); стоп после 10 ошибок.
- Вернуть провайдера из карантина — удалить строку в `config._DEAD_RPC_HOSTS` после пробы.

---

# История (до 27.09) — §0–13 устарели

## 0. Быстрый справочник — слой/gate → RPC

```
СЛОЙ           КОМПОНЕНТ                    RPC / ИСТОЧНИК
─────────────────────────────────────────────────────────────────────
COLD           hf_batch_worker              rpc_cold_pool PRIMARY: arb1 CDN (3 req/s)
               position_breakdown HOT       warm pool: arb1→Ankr→Infura→Nodereal
               position_breakdown non-HOT   rpc_cold_pool (aggregate3 batch)
               position_refresh_worker      rpc_cold_pool
               near_cascade_monitor         rpc_cold_pool
               interest_accrual_scanner     rpc_cold_pool
               borrow_scanner (events)      WS_ORACLE = Lava WSS  [fallback: Alchemy zRhYf]
               debt_burn_scanner (events)   WS_ORACLE = Lava WSS  [fallback: Alchemy zRhYf]
               aave_event_listener          rpc_logs_pool HIGH (arb1 CDN, 30s)
               dex_liquidity_worker         rpc_cold_pool Multicall3 aggregate3 (60s, 2 calls/poll)
               attack_window_refresh        arb1 CDN keep-alive (Multicall3 15-batch)

WARM           price_feed_loop (async)      WS_ORACLE = Lava WSS  [fallback: Alchemy zRhYf]
               price_worker (sync WS)       WS_ORACLE = Lava WSS  [fallback: Alchemy zRhYf]
               price_worker HTTP fallback   RPC_WARM = publicnode (30s/300s)
               oracle_tx_worker             rpc_logs_pool HIGH (arb1 CDN, 250ms)
               oracle_logs_loop (async)     _ORACLE_LOGS_URL_POOL ×7, Lava PRIMARY (250ms, toBlock=curr-4, rotate 429/err/slow>1s)
               _oracle_poll_and_fire        пул arb1-first + rotate err/slow>1s (15ms async)
               _oracle_poll_sentinel        _ORACLE_LOGS_URL_POOL ×7, Lava PRIMARY + rotate err/slow>1s
               sequencer_feed_loop          wss://arb1.arbitrum.io/feed FREE
               uniswap_ws_worker            WS_ORACLE = Lava WSS  [fallback: Alchemy zRhYf]
               cex_price_worker             Binance aggTrade WSS (внешний)

HOT GATES      все 16 гейтов in-memory      нет RPC (< 2ms gate chain)
               gate 11/12 borderline        arb1 CDN → publicnode (фон, редко)
               receipt_collector            arb1 CDN (RPC_NATIVE, 500ms poll)

BROADCAST      Express Lane [EL] ★★ PRIMARY  Kairos rpc.kairos-timeboost.xyz (2.3ms RTT, profit ≥ $3)
               HTTP [1] FALLBACK            arb1-sequencer (3.7ms RTT, 276ms RPC overhead)
               HTTP [2] FALLBACK            Alchemy B0XYM HTTP (из WSS_EXEC_FALLBACK key, 37ms RTT, 276ms)
               ~~HTTP [3]~~                 ~~arb1 CDN~~ УБРАН Canary F: "nonce too low" в parallel
               ~~WSS [W1]~~                 ~~Chainstack WSS~~ УБРАН Canary F: 153ms warm, 630ms cold
               ~~WSS [W2]~~                 ~~Alchemy B0XYM WSS~~ УБРАН Canary F: 85ms warm, 686ms cold
               Timeout                      _BROADCAST_COLLECT_TIMEOUT_SEC = 0.85s (было 2.05s)
```

---

## 1. Все RPC эндпоинты (.env — базовая ревизия 2026-06-03, перепроверено живьём 2026-08-15)

> 2026-08-15: полный прогон `scripts/rpc_stress_test.py` (HTTP+WSS) против текущего `.env`.
> RETIRED (мёртвые, убраны из ротации, default обнулён в `config.py`): **QuickNode** (HTTP
> unreachable, WSS 403 — одноразовый триал, не месячная квота, не вернётся), **BlockPI**
> (public unreachable; keyed-вариант привязан к одной сети — тот же вердикт), **TheRPC**
> (DNS не резолвится). Депприоритизированы, но оставлены (могут отойти со временем):
> **dRPC** (HTTP — multicall/getLogs дают `[19] Temporary internal error`, WSS у dRPC при
> этом жив), **Nodereal** (месячная квота исчерпана — задвинут в хвост цепочки, чтобы не
> жечь лимит раньше времени при сбросе). **Ankr** — предыдущая пометка "DEAD 2026-06-23"
> устарела/ошибочна, живой сегодня. Добавлены **Zan** и **Thirdweb**
> (`ARB_RPC_ZAN`/`ARB_WSS_ZAN`/`ARB_RPC_THIRDWEB_KEYED`) — тот же ключ, что уже используется
> в le-base под Base, для Arbitrum достаточно другого пути в URL, новых аккаунтов заводить
> не пришлось. Alchemy-роли (`WS_ORACLE_FALLBACK`, `WSS_EXEC_FALLBACK`, `RPC_COLD_BACKUP`) —
> платные, не тронуты (user decision, не переплачивать).
>
> **REVIVED (позже в тот же день, 2026-08-15): `BlockReq`** — пользователь выдал новый
> keyed-эндпоинт (3M req/mo заявлено) взамен мёртвого public URL. Подтверждён живым:
> getLogs 10k блоков, eth_call/multicall ✓ — добавлен и в cold, и в logs пул (тир Infura).
> Тот же ключ проверен и на Base (le-base) — там getLogs заметно хуже (~100 блоков,
> нестабильно), поэтому там только в cold pool.

### Execution / Oracle (latency-critical)

| ENV переменная | Провайдер | Платный | Роль |
|----------------|-----------|---------|------|
| `ARB_RPC_EXEC_PRIMARY` | arb1-sequencer | ❌ free | **PRIMARY broadcast** (~2ms RTT Ohio) |
| `ARB_RPC_NATIVE` | arb1 CDN | ❌ free | **oracle logs + broadcast [3] + cold pool PRIMARY** |
| `ARB_RPC_WARM` | Lava HTTP | ❌ free | ~~broadcast [2]~~ **убран** (не поддерживает eth_sendRawTransaction) + price_worker HTTP fallback (read-only) |
| `ARB_WS_ORACLE` | Lava WSS | ❌ free | **price_feed_loop + price_worker + borrow/burn/uniswap WS** |
| `ARB_WS_ORACLE_FALLBACK` | Alchemy zRhYf | ✅ | **WS fallback** (авто при backoff=15s / 3 fail) |
| `ARB_WSS_EXEC` | Chainstack WSS | ❌ free key | WSS broadcast [W1] |
| `ARB_WSS_QUICKNODE` | QuickNode WSS | ❌ free | **RETIRED 2026-08-15** (HTTP 403, до этого — plan limit 2 conn) |

> **`ARB_RPC_EXEC_PRECHECK` — УДАЛЁН** из кода 2026-06-03. Всегда Ohio → никогда не был в broadcast. Gate 11/12 и receipt → переведены на `RPC_NATIVE`.

### Бесплатные без ключа (в пулах)

| ENV | Провайдер | getLogs | MC×100 | Пул |
|-----|-----------|---------|--------|-----|
| `ARB_RPC_LAVA` | Lava | 50k ✓ | ✓ | cold + logs |
| `ARB_RPC_TENDERLY` | Tenderly | 50k ✓ | ✓ | cold + logs |
| `ARB_RPC_PUBLICNODE` | publicnode | ❌ archive-token нужен (2026-08-15: полностью заблокирован без него) | ✓ | cold only (в logs больше не участвует) |
| `ARB_RPC_BLASTAPI` | blastapi | ❌ 10 blk | ✓ | cold only |
| `ARB_RPC_NODIES` | nodies | ❌ 50 blk | ✓ | cold only |

### Бесплатные с ключом (в пулах)

| ENV | Провайдер | getLogs | MC×100 | Пул |
|-----|-----------|---------|--------|-----|
| `ARB_RPC_ALLTHATNODE` | AllThatNode | 50k ✓ | ✓ | cold + logs |
| `ARB_RPC_GETBLOCK` | GetBlock | 1k (было заявлено 500k — неточность, исправлено 2026-08-15) | ❌ | logs only |
| `ARB_RPC_INFURA` | Infura | 10k (было заявлено 500k — неточность, исправлено 2026-08-15) | ✓ | cold + logs + breakdown HOT warm |
| `ARB_RPC_NODEREAL` | Nodereal | 500k ✓ когда жив | ✓ | cold + logs — депприоритизирован (квота), в хвосте цепочки |
| `ARB_RPC_ANKR` | Ankr | 1k | ✓ | cold only + breakdown HOT warm — жив (2026-08-15), старая пометка "DEAD" устарела |
| `ARB_RPC_BLOCKREQ` | BlockReq **(revived 2026-08-15)** | 10k ✓ | ✓ | cold + logs — новый keyed URL (старый public был мёртв) |
| `ARB_RPC_ZAN` / `ARB_WSS_ZAN` | Zan **(новое 2026-08-15)** | 1k | ✓ | cold + logs — тот же ключ, что в le-base/Base |
| `ARB_RPC_THIRDWEB_KEYED` | Thirdweb **(новое 2026-08-15)** | 1k | ✓ | cold + logs — тот же ключ, что в le-base/Base |
| `ARB_RPC_DWELLIR` / `ARB_RPC_DWELLIR_2` | Dwellir ×2 | ❌ broken | ✓ | cold only |
| `ARB_RPC_CHAINSTACK` | Chainstack | ❌ archive | ❌ | WSS only |
| `ARB_RPC_DRPC_KEY` | dRPC с ключом | ❌ broken | ❌ broken (2026-08-15: "[19] Temporary internal error") | депприоритизирован, хвост cold pool; WSS-часть dRPC жива |

### RETIRED (2026-08-15 — убраны из ротации, default обнулён в `config.py`)

| ENV | Провайдер | Причина |
|-----|-----------|---------|
| `ARB_RPC_QUICKNODE` / `ARB_WSS_QUICKNODE` | QuickNode | HTTP unreachable, WSS 403 — одноразовый free-триал, не месячная квота, не вернётся |
| `ARB_RPC_BLOCKPI` | BlockPI | public URL unreachable; keyed-вариант привязан к одной сети — тот же вердикт что QuickNode |
| `ARB_RPC_THERPC` | TheRPC | DNS `arbitrum.therpc.io` не резолвится |

BlockReq был здесь (пустой не-JSON ответ на старом public URL), но **revived 2026-08-15** — см. таблицу выше, пользователь выдал новый keyed-эндпоинт.

### Free infrastructure (в .env, дефолт = canonical URL)

| ENV | Config var | URL | Роль |
|-----|-----------|-----|------|
| `ARB_WSS_SEQUENCER_FEED` | `WSS_SEQUENCER_FEED` | `wss://arb1.arbitrum.io/feed` | sequencer_feed_loop (FREE) |
| `GATTACA_RELAY_URL` | `GATTACA_RELAY_URL` | `https://rpc.kairos-timeboost.xyz` | Kairos Express Lane |

### UNUSABLE (подтверждено живьём 2026-08-15, кроме отмеченного)

| Провайдер | Причина |
|-----------|---------|
| Tatum (с ключом) | eth_call BLOCKED → нет multicall/getUserAccountData; getLogs max 10k; 3 RPS |
| dRPC HTTP (pub + key) | getLogs + multicall — "[19] Temporary internal error" на любом batch (WSS у dRPC жив) |
| Chainstack HTTP | archive lock на free план (multicall ✓, используется только под это) |
| 1rpc | multicall нестабилен (×20 иногда падает) + getLogs max 50 blk |
| publicnode (logs) | archive lock на free план — раньше "10k ⚠", теперь 0 без платного токена |

См. таблицу RETIRED выше (§1) — QuickNode/BlockPI/TheRPC полностью убраны из ротации, не просто "unusable". BlockReq был здесь, но revived 2026-08-15 (новый keyed URL).

---

## 2. Hot Path (asyncio — hot_main event loop)

### 2.1 price_feed_loop — PRIMARY oracle (async WS)

```
URL primary:  config.WS_ORACLE = ARB_WS_ORACLE (Lava WSS)
URL fallback: config.WS_ORACLE_FALLBACK = ARB_WS_ORACLE_FALLBACK (Alchemy zRhYf)
Fallback trigger: backoff достиг 15s (≈ 5 последовательных fail)
Return to primary: при stable connection (reconnect delay сбрасывается)
Метод:  AsyncWeb3(WebSocketProvider) → eth_subscribe("logs") AnswerUpdated
Частота: persistent WS, event-driven
```

### 2.2 oracle_logs_loop — async oracle confirmation (PRIMARY v3)

```
URL pool (rotation при 429):
  [0] config.RPC_NATIVE   = arb1 CDN      ← primary
  [1] config.RPC_WARM     = Lava HTTP     ← fallback (unlimited, getLogs 500k)
  [2] config.RPC_TENDERLY = Tenderly      ← fallback (unlimited, getLogs 500k)

Метод:     AsyncWeb3(AsyncHTTPProvider) → eth_getLogs toBlock=curr-4
Частота:   await asyncio.sleep(0.25) каждые 250ms
429 policy: sleep 1s → _rotate_url() → пересоздать AsyncWeb3 со следующим URL в пуле
            3+ consecutive block_number errors → тоже rotate
```

**Зачем rotation (2026-06-03):** oracle_logs_loop + oracle_tx_worker вместе создавали
8+ req/s на arb1 CDN → периодические 429. oracle_logs_loop не имел fallback (просто
`continue`). Теперь при 429 loop мгновенно переключается на Lava/Tenderly — oracle
подтверждение не прерывается, нагрузка на arb1 снижается вдвое.

### 2.3 _oracle_poll_and_fire — Phase 2 fast lane (async)

```
URL pool (FIX-READ-RPC-ROTATE + FIX-READ-W3-SHARED 2026-06-10): arb1-first
  (видимость свежих блоков для receipt-пути) + остальной _ORACLE_LOGS_URL_POOL.
  Один AsyncWeb3 на URL на процесс (_read_w3_cache, keep-alive, warmup-вызов вне
  метрики) — без него каждый sentinel платил холодный DNS+TLS handshake 1–4s и
  ложно ловил «slow». Ошибка/ответ >1000ms → URL в ОБЩИЙ cooldown 120s
  (_read_url_slow_until), новые корутины его пропускают.
Метод:   AsyncWeb3(AsyncHTTPProvider) → eth_getTransactionReceipt (keeper hash)
         или eth_getLogs toBlock=curr-4 (fallback)
Частота: await asyncio.sleep(15ms) каждые 15ms, timeout 8s
Триггер: sequencer_feed_loop → set_oracle_pending()

_oracle_poll_sentinel (FIX-SENTINEL-RECEIPT 2026-06-10): при известном keeper hash —
  receipt-путь как у poll_and_fire (пул arb1-first, без curr-4, ~1s быстрее);
  без hash / persist-раунды — getLogs, пул в порядке _ORACLE_LOGS_URL_POOL
  (Lava-first, 163ms vs arb1 249ms — sentinel без кандидатов не hot path).
SENTINEL_LAG audit (2026-06-11), фиксы P0-1/P0-2/P1-4/P1-5/P1-6/P2-7/P2-8:
  • P1-4: fallback-пендинг (non-authoritative forwarder→symbol, 72% — чужие фиды)
    → sentinel НЕ спавнится. Было: 6189 ложных пендингов/сутки → 1464 sentinel-
    таймаута → arb1 429 + Lava slow → пул дренировался до Tenderly/Nodereal.
  • P0-1: бегущий getLogs-sentinel перечитывает keeper hash каждую итерацию →
    sentinel_upgrade на receipt-путь (раньше dedup-слот блокировал апгрейд,
    реальное событие подтверждалось медленным getLogs curr-4).
  • P0-2: receipt-путь различает TransactionNotFound (полл дальше) и транспортные
    ошибки (429/timeout → _mark_read_url_slow + rotate; раньше глотались как
    «не в чейне» и корутина залипала на мёртвом URL до 8s).
  • P1-5: дедуп фид-сообщений по sequenceNumber (3 соединения обрабатывали
    каждый TX ×3 — тройной keccak/RLP/ABI на 2 vCPU = GIL-спайки → ложные slow).
SENTINEL_LAG алерт: порог 5000ms; persist-confirm'ы НЕ алертятся (их lag =
  межраундовый интервал by construction — WETH 4.5-5.8s были шумом);
  в тексте алерта — RPC-хост + путь [receipt|logs_committed].
READ_POOL_DEGRADED алерт (P1-6): доступно ≤1 URL пула после slow/err-марки —
  это и есть реальная деградация RPC, которую SENTINEL_LAG маскировал.
```

### 2.4 sequencer_feed_loop — async sequencer WS

```
URL:     config.WSS_SEQUENCER_FEED = wss://arb1.arbitrum.io/feed (FREE, hardcoded default)
Метод:   aiohttp.ClientSession.ws_connect() → binary l2Msg → _process_message()
Output:  set_oracle_pending() → _run_pre_event_fast_lane просыпается
```

---

## 3. Broadcast (_do_broadcast_aio)

### HTTP broadcast (путь [2] заменён в S27 2026-09-24)

```python
_BROADCAST_URLS = _build_broadcast_urls(
    config.RPC_EXEC_PRIMARY or config.RPC_NATIVE,  # [1] arb1-sequencer (276ms обработки)
    config.BROADCAST_URL_2,                         # [2] arb-pokt.nodies.app (бесплатный)
    config.BROADCAST_SECOND_PATH,                   # откат: ARB_BROADCAST_SECOND_PATH=false
)
# config.RPC_NATIVE как [2] не годится — Canary F: "nonce too low" всегда в parallel,
# и это тот же оператор, что [1] → отказ нашего края накроет оба адреса сразу.
```

> 🔴 **Было до S27:** путь [2] = `WSS_EXEC_FALLBACK.replace("wss://","https://")` —
> платный Alchemy B0XYM. Ключ умер по месячной квоте, политика S26 обнулила переменную,
> и выражение стало давать пустую строку: **боевая рассылка молча осталась на одном
> HTTP-пути**. Теперь адрес задаётся явно, а вырождение списка до одного пути печатает
> 🔴-строку при старте. Протокол отбора кандидата — §15.

`_BROADCAST_COLLECT_TIMEOUT_SEC = 0.85s` (было 2.05s когда WSS были в пуле).

> `RPC_EXEC_PRECHECK` **удалён** — больше нет `_IS_OHIO` условия в sniper_broadcast.py.

### WSS broadcast

| Канал | Config var | Провайдер | Статус | Причина |
|-------|-----------|-----------|--------|---------|
| ~~[W1]~~ | ~~`WSS_EXEC`~~ | ~~Chainstack WSS~~ | **УБРАН** | Canary F: p50=153ms warm, 630ms cold — в 65x медленнее Gattaca |
| ~~[W2]~~ | ~~`WSS_EXEC_FALLBACK`~~ | ~~Alchemy B0XYM WSS~~ | **УБРАН** | Canary F: p50=85ms warm, 686ms cold — в 37x медленнее Gattaca |
| ~~[W2]~~ | ~~`WSS_EXEC_ALT`~~ | ~~QuickNode WSS~~ | **убран** 2026-06-03 | plan limit 2 conn |
| [EL] | `GATTACA_RELAY_URL` | Kairos | ✅ PRIMARY | 2.3ms RTT, profit ≥ $3.0, pay-per-success |

### Canary F (2026-06-03, Ohio, реальные TX — Probe A/B)

```
Gattaca EL    физический победитель: 2.3ms RTT (логически первый, code order — arb1)
arb1-sequencer  277ms p50 (sequential) / 403–447ms (parallel) — structural Arbitrum RPC overhead
Alchemy B0XYM HTTP  276ms p50 — та же картина
arb1-CDN        "nonce too low" 3/3 — sequencer принял TX раньше, CDN отклоняет дубль
WSS Alchemy B0XYM  686ms cold (было в parallel Probe B) — тянул total_parallel_ms
WSS Chainstack    630ms cold — тоже
```

---

## 4. Cold Path — rpc_cold_pool (multicall/eth_call)

```
Rate: 3 req/s (acquire_cold_slot). Priority-first: ищет с index 0 → arb1 PRIMARY.
Cooldown 429 = 60s; auth 402/401 = 1800s.

dex_liquidity_worker (2026-06-03): 69 serial calls → 2 aggregate3 вызова (≤50 sub-calls each).
  Нагрузка снижена с ~0.58 req/s до ~0.03 req/s → +19% cold_pool capacity hf_batch/breakdown.

[1]  arb1        = RPC_NATIVE      — PRIMARY, без квоты, MC×100 ✓
[2]  Lava        = RPC_LAVA        — free, no key, MC×100 ✓, getLogs 50k ✓
[3]  Tenderly    = RPC_TENDERLY    — free, no key, MC×100 ✓, getLogs 50k ✓
[4]  AllThatNode = RPC_ALLTHATNODE — free key, MC×100 ✓, getLogs 50k ✓, 50k req/day
[5]  publicnode  = RPC_PUBLICNODE  — MC×100 ✓, getLogs заблокирован (archive-токен), тут не важно
[6]  blastapi    = RPC_BLASTAPI    — MC×100 ✓, getLogs max 10 blk
[7]  Ankr        = RPC_ANKR        — MC×100 ✓, getLogs 1k, жив (2026-08-15)
[8]  nodies      = RPC_NODIES      — MC×100 ✓, getLogs max 50 blk
[9]  Infura      = RPC_INFURA      — MC×100 ✓⚠, getLogs 10k, 100k req/day (нестаб: quota)
[10] BlockReq    = RPC_BLOCKREQ    — revived 2026-08-15 (новый keyed URL), MC ✓, getLogs 10k блоков
[11] Dwellir     = RPC_DWELLIR     — MC×100 ✓, getLogs broken
[12] Dwellir-2   = RPC_DWELLIR_2   — MC×100 ✓, getLogs broken
[13] Zan         = RPC_ZAN         — новое 2026-08-15, MC ✓, getLogs 1k блоков
[14] Thirdweb    = RPC_THIRDWEB_KEYED — новое 2026-08-15, MC ✓, getLogs 1k блоков
[15] dRPC-key    = RPC_DRPC_KEY    — депприоритизирован: MC/getLogs "[19] Temporary internal error" на 2026-08-15
[16] Nodereal    = RPC_NODEREAL    — депприоритизирован: месячная квота исчерпана, в хвосте цепочки
RETIRED (не в списке): QuickNode, BlockPI, TheRPC — см. §1.
```

## 4b. 429 Rate-Limit Behaviour — Oracle Paths

| Путь | 429 source | Поведение при 429/slow | Покрытие |
|------|-----------|-------------------|---------|
| `oracle_logs_loop` | пул ×7 | 429: sleep 1s → rotate; slow >1s: rotate (FIX-READ-RPC-ROTATE) | Lava → arb1 → Tenderly → Nodereal → ATN → GetBlock → Infura |
| `oracle_tx_worker` | rpc_logs_pool | `on_logs_429()` → arb1 cooldown **120s** (extended) → pool выбирает Lava | 8-провайдерный пул |
| `_oracle_poll_and_fire` | пул arb1-first | err/slow >1s → rotate на следующий URL пула | тот же пул ×7 |
| `_oracle_poll_sentinel` | keeper hash: receipt arb1-first / getLogs Lava-first | err/slow >2.5s → rotate | тот же пул ×7 |

**Итого нагрузка на arb1 CDN (steady state, без oracle events):**
```
oracle_logs_loop:   4 req/s  (но ротирует при 429)
oracle_tx_worker:   4 req/s HIGH lane (но cooldown при 429)
receipt_collector:  2 req/s
attack_refresh:     ~0.1 req/s (event-driven)
─────────────────────────────────────────────
Burst при oracle event: +66 req/s (_oracle_poll_and_fire 15ms)
```

---

## 5. Cold Path — rpc_logs_pool (eth_getLogs)

```
Priority lanes:
  HIGH slot (4 req/s): oracle_tx_worker, aave_event_listener
  LOW  slot (2 req/s): aave_state_listener, dex_flow_worker

[1] arb1        = RPC_NATIVE      — PRIMARY, getLogs 50k ✓, без квоты
[2] Lava        = RPC_LAVA        — getLogs 50k ✓, без квоты
[3] Tenderly    = RPC_TENDERLY    — getLogs 50k ✓, без квоты
[4] AllThatNode = RPC_ALLTHATNODE — getLogs 50k ✓, 50k req/day
[5] Infura      = RPC_INFURA      — getLogs 10k (было заявлено 500k — неточность, исправлено 2026-08-15), 100k req/day
[6] BlockReq    = RPC_BLOCKREQ    — revived 2026-08-15 (новый keyed URL), getLogs 10k блоков
[7] GetBlock    = RPC_GETBLOCK    — getLogs 1k (было заявлено 500k — неточность, исправлено 2026-08-15), MC broken → logs only, 50k CU/day
[8] Zan         = RPC_ZAN         — новое 2026-08-15, getLogs 1k блоков
[9] Thirdweb    = RPC_THIRDWEB_KEYED — новое 2026-08-15, getLogs 1k блоков
[10] Nodereal   = RPC_NODEREAL    — getLogs 500k ✓ когда жив, месячная квота исчерпана, в хвосте
publicnode убран отсюда 2026-08-15 (getLogs полностью заблокирован без платного archive-токена — 0 ценности в logs-пуле, в cold_pool остаётся).
```

## 6. Warm pool (position_breakdown_worker HOT positions)

```
Когда: PRIORITY_HOT позиция (HF < 1.02) — пробует ДО cold_pool
Priority-first (index 0 = arb1 + keep-alive сокет). Cooldown 429 = 60s.

[1] arb1     = RPC_NATIVE   — PRIMARY, без квоты
[2] Ankr     = RPC_ANKR     — monthly limit (резерв)
[3] Infura   = RPC_INFURA   — 100k req/day (резерв)
[4] Nodereal = RPC_NODEREAL — без квоты (резерв)
```

---

## 7. Warm Path Workers — детально

| Воркер | RPC | Метод | Частота |
|--------|-----|-------|---------|
| `price_feed_loop` (async) | Lava WSS → [Alchemy fallback] | `eth_subscribe("logs")` AnswerUpdated | persistent WS |
| `price_worker` (sync) | Lava WSS → [Alchemy fallback] | `eth_subscribe("logs")` AnswerUpdated | persistent WS |
| `price_worker` HTTP fallback | `RPC_WARM` = Lava HTTP → fallback `RPC_COLD`=arb1 CDN | `eth_call` latestRoundData | 300s (WS-alive) / 30s (WS-down) |
| `borrow_scanner` | Lava WSS → [Alchemy fallback] | `eth_subscribe("logs")` Borrow | persistent WS |
| `debt_burn_scanner` | Lava WSS → [Alchemy fallback] | `eth_subscribe("logs")` Transfer(to=0x0) | persistent WS |
| `oracle_tx_worker` | rpc_logs_pool HIGH (arb1 CDN) | `eth_getLogs` AnswerUpdated | 250ms |
| `uniswap_ws_worker` | Lava WSS → [Alchemy fallback] | `eth_subscribe("logs")` Swap | persistent WS (19 пулов) |
| `cex_price_worker` | Binance aggTrade WSS | внешнее WS | persistent |
| `aave_event_listener` | rpc_logs_pool HIGH | `eth_getLogs` Borrow/Repay | 30s |
| `attack_window_refresh` | arb1 CDN keep-alive | Multicall3 aggregate3(15) | event-driven |
| `aave_utilization_monitor` | rpc_cold_pool | Multicall3 aToken | 5s |

### WS Fallback механизм (все 4 WS воркера)

```
primary:  ARB_WS_ORACLE = wss://arbitrum.lava.build/websocket
fallback: ARB_WS_ORACLE_FALLBACK = wss://arb-mainnet.g.alchemy.com/v2/zRhYf...

price_feed_loop / price_worker:
  backoff 0.5→1→2→4→8→15s → при достижении 15s → переключение на fallback
  при stable коннекте (5s+ без ошибок) → сброс на primary

borrow_scanner / debt_burn_scanner:
  3× быстрых fail (<10s каждый) → переключение на fallback
  коннект стабилен >10s → сброс на primary
```

---

## 8. HOT Gate Chain — детально

```
GATE 0  EXEC GUARDS          — in-memory: is_executing, revert_blocked, cooldown         нет RPC
GATE 1  AVAILABILITY         — availability_cache ← aave_utilization_monitor (5s)        нет RPC
GATE 2  POOL_PRE_FIRE        — dex_liquidity_model ← dex_liquidity_worker (60s)          нет RPC
GATE 3  ON-CHAIN HF          — no-op (FAST_LANE=False)                                   нет RPC
GATE 4  SIZE FILTER          — in-memory                                                  нет RPC
GATE 5  PROFIT/DUST          — in-memory                                                  нет RPC
GATE 6  STALE_PRECOMPUTE     — inline precompute (rare) — rpc_cold_pool (1 slot)         редко RPC
GATE 7  NO_PRECOMPUTE        — inline precompute — rpc_cold_pool (1 slot)                редко RPC
GATE 8  DRIFT GUARD          — in-memory (price_cache)                                    нет RPC
GATE 9  STALE_BLOCK          — in-memory (liq_price_updated_at)                           нет RPC
          prevented by: attack_refresh (arb1 CDN) + stable-debt touch (0ms)
GATE 10 ORACLE GATE debt     — oracle_price_cache [non-stable debt only]                  нет RPC
GATE 11 ORACLE GATE corr     — oracle_price_cache / corr_ratio                            нет RPC
          borderline verify:  arb1 CDN (background, редко, TTL 3s cache)
GATE 12 ORACLE GATE USD      — oracle_price_cache                                         нет RPC
          borderline verify:  arb1 CDN (background, редко, TTL 3s cache)
GATE 12b ORACLE UNCONFIRMED  — price_cache._last_http_confirmed_price                    нет RPC
GATE 13 DEBT ORACLE STALE    — oracle_price_cache                                         нет RPC
GATE 14 PRE_EVENT_FIRE       — DISABLED (EXECUTION_PATHS_SIMPLIFIED=True)                —
GATE 15 ORACLE_FRESH_BLOCK   — in-memory (t_oracle_updated)                              нет RPC
GATE 16 SNIPER_GATE          — in-memory (ws_lead_metric)                                нет RPC
POST    CLAIM + NONCE + TX   — presigned_tx_cache / ECDSA                                нет RPC
```

**Итог:** из 16 гейтов RPC касается только двух (11/12 borderline) и только фоново, редко, с кэшем TTL=3s.  
Редкий borderline вызов → `requests.post(config.RPC_NATIVE)` (arb1 CDN, timeout=0.5s).

---

## 9. Receipt & Monitoring

| Воркер | RPC | Метод | Частота |
|--------|-----|-------|---------|
| `receipt_collector` HOT | `RPC_NATIVE` (arb1 CDN) | `eth_getTransactionReceipt` | poll 500ms |
| `receipt_collector` COLD pool | `RPC_NATIVE` (arb1 CDN) | `eth_getLogs` competitor scan | после TX |
| `timeboost_worker` bootstrap | `RPC_NATIVE` (arb1 CDN) | `eth_getLogs` AuctionResolved | startup + 20s |
| `rpc_monitor_worker` | rpc_cold_pool | `eth_chainId` probe | 30s |

---

## 10. Startup инициализация

```
1. oracle_tx_worker:    latestRoundData() × 10 фидов → _last_http_confirmed_price
2. price_worker:        eth_call aggregator() → _module_aggregators dict
3. price_feed_loop:     ждёт _module_aggregators max 30s → подписывается Lava WSS
4. oracle_logs_loop:    стартует, first tick = skip (last_block=0)
5. sequencer_feed_loop: wss://arb1.arbitrum.io/feed → aiohttp ws_connect
6. _aio_loop:           _init_sessions_coro() → aiohttp TCPConnector + keepalive
```

---

## 11. Alchemy — текущий статус (2026-06-23)

| Ключ | ENV | Статус | Роль |
|------|-----|--------|------|
| zRhYf | `ARB_WS_ORACLE_FALLBACK` | ✅ резерв | WS oracle fallback price/borrow/uniswap (авто при Lava WS fail) |
| exec2 (2JkTL) | — | ❌ **удалён из кода** | gate 11/12 + receipt → arb1 CDN |
| B0XYM | `ARB_WSS_EXEC_FALLBACK` | ✅ **активный — HTTP only** | HTTP broadcast [2] (WSS [W2] убран Canary F) |
| cold (5iGly) | `ARB_RPC_COLD` | ✅ analytics only | scripts/rpc_stress_test.py |

**Итог**: из 4 ключей — 1 удалён полностью, 2 резерва (0 CU при штатной работе), 1 analytics.
B0XYM ключ один — работает как HTTP и WSS; WSS пул отключён, HTTP остался.

**FIX 2026-06-23**: `svr_apply_scheduler` раньше ротировал до Alchemy `5iGly` при ошибках arb1/Lava
(2 req/s eth_getLogs + eth_blockNumber постоянно → 14k+ calls/h при застревании на Alchemy).
Убран из `_urls`, заменён на Lava + Tenderly (бесплатные). `compound_ws_discovery` тоже лишён
WS_ORACLE_FALLBACK (Alchemy) — опциональный воркер, HTTP-поллер покрывает baseline.

---

## 12. Сравнение V3 vs V2 (RPC-специфика)

| Аспект | V2 | V3 |
|--------|----|----|
| WS Oracle | Alchemy zRhYf (платный, primary) | Lava WSS (free, primary) + Alchemy fallback |
| WSS broadcast | Alchemy B0XYM (платный) | Chainstack WSS (free key) |
| EXEC_PRECHECK | gate 11/12 + receipt | **удалён** → arb1 CDN |
| Oracle hot path | sync oracle_tx_worker тред | async oracle_logs_loop coroutine |
| Price hot path | price_worker → notify → thread hop | price_feed_loop async + inline _scan_watchlist |
| Broadcast | requests.Session + ThreadPoolExecutor | aiohttp.ClientSession + asyncio.gather |
| Cold pool | 8 провайдеров | **13 провайдеров** (+ Lava, Tenderly, AllThatNode, blastapi, nodies, Dwellir, dRPC-key) |
| Logs pool | 8 провайдеров | **8 провайдеров** (обновлённый состав: + Lava, Tenderly, AllThatNode, GetBlock) |
| GIL в hot path | ~330ms / tick | ~0ms (один event loop тред) |

---

## 13. Тест провайдеров (финальный — 2 прогона 2026-06-03)

`--full` (прогон 1, утро) + `--quick` (прогон 2, день). getLogs quick = до 50k, full = до 500k.

| Провайдер | Lat p50 | getLogs | MC×50 | Concurrent | Итог |
|-----------|---------|---------|-------|------------|------|
| arb1-CDN | ~249ms | 500k ✓ | ✓ | 10/10 | ★ PRIMARY оба пула |
| Lava HTTP | ~163ms | 500k ✓ | ✓ | 10/10 | ★ WS_ORACLE + RPC_WARM + оба пула |
| Tenderly | ~220ms | 500k ✓ | ✓ | 10/10 | оба пула |
| AllThatNode | ~793ms | 500k ✓ | ✓ | 10/10 | оба пула (50k req/day) |
| GetBlock | ~507ms | 500k ✓ | ❌ | 10/10 | logs pool only |
| Nodereal | ~632ms | 500k ✓ | ✓ | 10/10 | оба пула, без квоты |
| Infura | ~630ms | 500k ✓ | ⚠ нестаб | 1/10 ⚠ | оба пула — **quota нестабилен** (100k/day) |
| publicnode | ~154ms | 10k | ✓ | 10/10 | call + logs fallback |
| Ankr | ~309ms | 1k | ✓ | 10/10 | call only |
| blastapi | ~267ms | ❌ 10 blk | ✓ | 10/10 | call only |
| nodies | ~249ms | ❌ 100 blk | ✓ | 10/10 | call only |
| QuickNode | ~215ms | ❌ 5 blk | ✓ | 10/10 | call only |
| Dwellir HTTP | ~278ms | ❌ broken | ✓ | 10/10 | call only (WSS ✓) |
| dRPC-key HTTP | ~235ms | ❌ broken | ✓ | 10/10 | call only (**MC починили** 2026-06-03) |
| Chainstack HTTP | ~208ms | ❌ archive | ❌ | 10/10 | WSS only |
| dRPC-pub | ~176ms | ❌ broken | ❌ broken | 10/10 | ❌ нестабилен |
| Pocket | ~309ms | 50k ✓⚠ | ✓⚠ | 10/10 | ⚠ нестабилен (был broken прогон 1) |
| 1rpc | ~1049ms | ❌ 50 blk | ✓ | 10/10 | ❌ медленный, не нужен |
| Tatum (с ключом) | ~327ms | 10k ⚠ | ❌ BLOCKED | 3/10 | ❌ UNUSABLE |
| blockpi | ~225ms | ❌ broken | ❌ broken | 10/10 | ❌ убрать |

**WSS (прогон 2, quick — concurrent only):**

| Провайдер | 5/5 concurrent | Роль |
|-----------|---------------|------|
| Lava WSS (`WS_ORACLE`) | ✅ | oracle primary |
| Alchemy zRhYf (`WS_ORACLE_FALLBACK`) | ✅ | oracle fallback |
| ~~Chainstack WSS (`WSS_EXEC`)~~ | ~~✅~~ | **УБРАН** Canary F: 153ms warm / 630ms cold — в 65x медленнее Gattaca |
| Alchemy B0XYM (`WSS_EXEC_FALLBACK`) | ✅ коннект ок | HTTP broadcast [2] (WSS **убрана**: 85ms warm / 686ms cold — в 37x медленнее) |
| ~~QuickNode WSS (`WSS_EXEC_ALT`)~~ | ~~❌ 2/5~~ | **убран** 2026-06-03 — plan limit 2 conn |
| publicnode WSS | ✅ | резерв |
| Dwellir WSS | ✅ | резерв |
| dRPC-key WSS | ✅ | резерв |

---

## 14. 🔴 Ревизия S26 — полный прогон 46 адресов с Ohio (2026-09-24)

> Повод: receipt-путь стоял на платном Alchemy с **исчерпанной месячной квотой** и
> не имел фолбэка (`RPC_RECEIPT or RPC_NATIVE` — проверка на пустоту, а не на жизнь).
> Замер сделан **с прод-сервера**, методами самого receipt-пути, а не `eth_chainId`:
> `eth_getTransactionReceipt` ×5 (p50), `eth_getTransactionByHash`, `eth_call` на
> конкретном блоке (это реплей-классификатор) и `eth_getLogs` на окне 40 блоков
> (это детектор конкурента), плюс **burst ×8 параллельных** — нагрузка каскада.
> Скрипты прогона: `/tmp/probe3.py`, `/tmp/probe4.py` на Ohio.

### 14.1 Живые и пригодные для receipt-пути

| Эндпоинт | ключ | p50 receipt | burst 8 | eth_call | getLogs 40 |
|---|---|---|---|---|---|
| `arb1.arbitrum.io/rpc` | нет | **23 мс** | 8/8 | ✓ | ✓ |
| `arb-pokt.nodies.app` 🆕 | нет | **39 мс** | 8/8 | ✓ | ✓ |
| `arbitrum-one-public.nodies.app` | нет | 42 мс | 8/8 | ✓ | ✓ |
| `arbitrum-one.public.blastapi.io` | нет | 49 мс | 8/8 | ✓ | ❌ 10 блоков |
| Infura | free-key | 53 мс | 8/8 | ✓ | ✓ |
| Chainstack | free-key | 69 мс | 8/8 | ✓ | ✓ |
| Tenderly | нет | 98 мс | 7/8 | ✓ | ✓ (429 под серией) |
| `arb-one.api.pocket.network` | нет | 404 мс | 8/8 | ✓ | ✓ |
| Zan | free-key | ~1000 мс | 8/8 | ✓ | ✓ |

🆕 **`arb-pokt.nodies.app`** — единственная новая бесплатная находка за весь прогон;
добавлен как `ARB_RPC_POKT_NODIES`. 🔺 Оператор тот же, что у `nodies` → отказ
коррелирован, единственной парой в списке стоять не должны.

### 14.2 🔴 Не годятся именно для receipt-пути (важно: в le-base они стоят высоко)

| Эндпоинт | Что именно ломается |
|---|---|
| `publicnode` | `403 Archive requests require a personal token` **на `eth_getTransactionReceipt`** — при том что `eth_call` и `eth_getTransactionByHash` проходят. В le-base он второй в receipt-списке; перенос списка из le-base в v3 поставил бы receipt на узел, который receipt не отдаёт |
| dRPC (и публичный, и с ключом) | `eth_call` отвечает `Unknown state. First available state is 1` → реплей-классификатор не запускается вовсе |
| 1rpc | 2769 мс + archive-403 |
| meowrpc, onfinality, thirdweb-public | 429 уже на серии из восьми |

### 14.3 🔴 Мертво в действующих ростерах (получают трафик и отвечают отказом)

| Провайдер | Ответ 24.09 | Где числится |
|---|---|---|
| **Alchemy** ×3 роли | `429 Monthly capacity limit exceeded` | receipt, cold-backup, WSS-fallback broadcast |
| Nodereal | `429 monthly quota` | cold + logs |
| GetBlock | `402 Out of CU` | logs |
| Ankr | `401 API key disabled` | cold + warm-breakdown |
| AllThatNode | `429 Daily request limit` | cold + logs |
| Dwellir ×2 | `403 API key does not exist` | cold |
| BlockReq | `403 RPC Endpoint Key access denied` | cold + logs |
| Thirdweb-keyed | `401 Unauthorized` | cold + logs |

🔺 Восемь из них — **бесплатные тарифы с ключом**: ключ выпускается заново, и адрес
оживает. Это шаг пользователя, кодом не лечится. До тех пор их держит P3
(длинный кулдаун вместо ретрая каждые 60 с).

### 14.4 Совсем мертво (DNS не резолвится с Ohio / сервис закрылся)

`llamarpc`, `stackup`, `subquery`, `gateway.fm`, `croswap`, `chainstacklabs`,
`therpc`, `unifra`, `histori`, `bitstack`, `chainnodes`, `dexnode`, `apexnodes` —
`Name or service not known`. `blockpi-public`, `omnia`, `polkachu` — HTTP 521.
`rpcfree` — не JSON. `satelink` — 402 x402 paywall. `0xrpc.io/arb` — 404.
`owlracle` — 401 Origin mismatch. `rpc.ankr.com/arbitrum` без ключа — 401.

### 14.5 🔴 Следствие, выходящее за рамки receipt-пути

`_BROADCAST_URLS` = [`arb1-sequencer`, **Alchemy B0XYM HTTP**]. Второй адрес мёртв
(429 на всё) → боевая рассылка де-факто идёт по **одному** HTTP-пути плюс Kairos EL.
S26 убирает труп по политике «платных не используем», но **замену не ставит**: это
правка горячего пути, её надо валидировать отдельно (кандидат обязан принимать
`eth_sendRawTransaction`, а второй путь всегда даёт `nonce too low` после победы
первого — именно за это Canary F убрал arb1-CDN 2026-06-03).

---

## 15. 🔴 Отбор второго пути broadcast — прогон с Ohio (S27, 2026-09-24)

> Повод: `_BROADCAST_URLS` выродился до одного адреса (§14.5). Замер сделан **тем же
> клиентом, что боевой путь** (`aiohttp`, те же заголовки, что в `_send_http_aio`) и
> **методом самого пути** (`eth_sendRawTransaction`), с прод-машины. Скрипты прогона:
> `/tmp/probe_send2.py`, `/tmp/probe_send3.py` на Ohio.

### 15.1 🔺 Первый прогон был неверен — и это часть протокола

Первая версия пробы ходила через `urllib`, и **десять узлов** ответили
`HTTP 403 error code: 1010`. Это не отказ узла в методе — это **Cloudflare**, который
банит User-Agent `Python-urllib`. Вывод «эндпоинт закрыт» был бы ложным по всем десяти.
Правило: проверять не только методом пути, но и **клиентом** пути.

### 15.2 Тест честности: смотрит ли узел состояние аккаунта

Подписывается транзакция с **nonce = 0** прод-кошелька. Этот nonce израсходован, поэтому
включить её невозможно ни при каком исходе; честный узел отвечает `nonce too low`.

| Узел | Ответ | p50 (холодный TLS) |
|---|---|---|
| `arb1-sequencer` | `nonce too low` | 3 мс |
| `arb1` CDN | `nonce too low` | 21 мс |
| `arb-pokt.nodies.app` | `nonce too low` | 42 мс |
| `arbitrum-one-public.nodies.app` | `nonce too low` | 78 мс |
| `publicnode` | `nonce too low` | 337 мс |
| `arbitrum.drpc.org` | `nonce too low` | 331 мс |
| `blastapi` | `nonce too low` | 340 мс |
| Chainstack (free-key) | `nonce too low` | 385 мс |
| Tatum (free-key) | `nonce too low` | 434 мс |
| Pocket network | `nonce too low` | 376 мс |
| 🔴 **`arbitrum.meowrpc.com`** | **вернул ХЕШ транзакции** | 133 мс |

🔴 **meowrpc не смотрит состояние вообще.** Он отдаёт `keccak(raw)` и на транзакцию с
нулевым балансом тоже (`have 0 want 420` у всех остальных). `_do_broadcast_aio` берёт
первый успех за победителя → файр записался бы отправленным с хешем, которого нет ни у
кого. **Критерий отбора: узел обязан отвечать ОТКАЗОМ на то, что отказа заслуживает.**

### 15.3 Burst ×8 параллельно (нагрузка каскада)

| Узел | ок | p50 | max |
|---|---|---|---|
| `arb1-sequencer` [1] | 8/8 | 20 мс | 20 мс |
| `arb1` CDN | 8/8 | 47 мс | 47 мс |
| **`arb-pokt.nodies.app`** 🎯 | 8/8 | **56 мс** | 79 мс |
| `nodies public` | 8/8 | 61 мс | 77 мс |
| `publicnode` | 8/8 | 69 мс | 70 мс |
| `drpc public` | 8/8 | 69 мс | 76 мс |
| `blastapi` | 8/8 | 76 мс | 83 мс |
| Tatum (free-key) | 8/8 | 52 мс | 103 мс |
| Chainstack (free-key) | 8/8 | 95 мс | 98 мс |
| Pocket network | 8/8 | 393 мс | 679 мс |

🔺 Расхождение §15.2 и §15.3 у `publicnode`/`blastapi`/dRPC (330–430 мс против 69–76) —
**холодный TLS** на первую отправку в сессии. На проде закрыто keepalive 10 с, поэтому
решение принято по burst-числам.

### 15.4 Не годятся для отправки

| Узел | Ответ |
|---|---|
| Tenderly gateway | `-32005 rate limit exceeded` на **каждую** отправку (чтение при этом работает — он остаётся `RPC_WARM`) |
| Thirdweb public | `429`, требует ключ |
| Infura (free-key) | первая отправка ок, дальше `429 Too Many Requests` |
| Zan (free-key) | `cu limit exceeded; request too fast per second` |
| `arb1-sequencer` | 🔺 не поддерживает `eth_getTransactionCount` («method does not exist») — он send-only, для чтений не годится |

### 15.5 Итог

Путь [2] = **`arb-pokt.nodies.app`**: бесплатный, без ключа, честный, 8/8 под серией,
оператор независим от пути [1]. `arb1` CDN быстрее (47 против 56 мс), но живёт в той же
DNS-зоне у того же оператора — отказ коррелирован, а второй путь нужен именно на этот
случай. Резервы на замену: `nodies public`, `publicnode`, `drpc`, `blastapi`.

🔺 **Поправка к §14.2:** `publicnode` был помечен непригодным из-за
`403 Archive requests require a personal token` на `eth_getTransactionReceipt`. Для
**отправки** он полностью годен — 403 был про archive-чтение. Негодность узла всегда
конкретна: «для receipt», а не «вообще».
