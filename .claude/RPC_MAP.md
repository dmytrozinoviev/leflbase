# RPC-карта le-base (Base) — как устроено и по каким правилам

**Обновлено:** 2026-11-02 14:15 UTC (ревизия после инцидента RBC; KT+PG 12:37, LH 13:00, OM+LH2 13:58 — LIVE).
**Код:** `liquidation_engine_base/` · сервер `le-base-44` (`/opt/le-base`; ⛔ с 29.11 le-base выключен, le-base-44 остановлен — карта историческая, см. VIRGINIA 29.11) · журнал выкладок — `.claude/VIRGINIA.md`.
**Данные:** `data/rpc_budget_matrix.jsonl` на сервере — матрица «узел × поток × метод» за каждое окно отчёта `[RPC_BUDGET]`
(разбор: `python3 scripts/rpc_matrix_report.py N [--sum]` на сервере, см. §8).

---

## 0. Правило (решение владельца 02.11)

1. **Горячее исполнение** (отправка tx, подтверждение/предпроверка перед выстрелом, квитанция выстрела, первая засечка
   transmit/разлока) — на лучших узлах, **ключи и платный Ankr здесь законны**. Время важнее квоты.
2. **Холодные пути** (сканы, refresh, discovery, census, книга Moonwell, подтверждение запечатанного блока оракула) —
   **сначала бесключевые**. Бесплатные **ключевые** (Infura/dRPC/Chainstack/Zan) — **только запас**, когда бесключевые
   в кулдауне: чтобы не ловить троттлинг и не опаздывать. Ключ не стоит в голове раскладки и не «прилипает» после сбоя.
3. **Ключи жить в своих лимитах** — каждый ключ под потолком `RPC_BUDGET_DAILY`; запас берётся с ключа, у которого
   больше остаток суток. Новый ключ ≠ ёмкость (сгорает тем же потоком).
4. Отказ «потолок/квота» — это квота для ВСЕХ классификаторов потребителей (иначе тик падает без ротации, RBC 02.11).

---

## 1. Узлы (инвентарь)

| Узел | Хост | Ключ | Лимит / особенности | Статус 02.11 |
|---|---|---|---|---|
| **Chainstack #1/#2** | `base-mainnet.core.chainstack.com` | да | free ≈3M RU/мес; потолок `cs#*=90000/сут` (после 80% — только `eth_sendRawTransaction`); getLogs архив закрыт (≤50 блоков у головы); WS выключен (`CHAINSTACK_WS_ENABLED=0`, WS в той же квоте и не считается) | #1 выжжен до ≈19.11; #2 новый (02.11), CSK `active=#2` |
| **Infura #1/#2/#3** | `base-mainnet.infura.io` | да | суточные кредиты (сброс 00:00 UTC), потолок `inf#*=25000/сут` (калибровать); 429 = часто выжжена суточная | #1 жёг ×5 больше #2/#3 до KT |
| **dRPC-key #1/#2** | `lb.drpc.live` | да | free plan rate limit (code 15, похоже на аккаунт): под нагрузкой головы — 429 на всё (25.10); потолка RPC_BUDGET нет | WS цен/Morpho/ORACLE_AIO идут через dRPC (WS не считается счётчиком!) |
| **Ankr** | `rpc.ankr.com` | да, **платный** | Freemium 30 rps + 1M/мес, PAYG; общий потолок confirm 20k/сут | только `MORPHO_CONFIRM_RESERVED_URLS` + 2-я волна рассылки; в общих пулах — ∅ (карантин `RPC_ANKR`) |
| **Zan** | `api.zan.top` | да | ~1 с на вызов, getLogs 1k | хвост пулов, рассылка (fallback) |
| GetBlock | `shared.us-east-1.getblock.io` | да | квота плавает | карантин `RPC_QUARANTINE_HOSTS` |
| **blastapi** | `base-mainnet.public.blastapi.io` | нет | getLogs ≤10 блоков; 4 Гц держит; heavy 14/15 | голова oracle-лупа/ORACLE_TX, опрос flashblocks, svr_apply |
| **Tenderly** | `base.gateway.tenderly.co` | нет | getLogs 500–1k ✓; 429 под общей нагрузкой; бывает на блок позади | price-http, oracle_logs, Moonwell |
| **publicnode** | `base-rpc.publicnode.com` | нет | 4 Гц → 429 и расходящиеся реплики; heavy 15/15; архив — токен; WS newHeads+logs | голова protocol/cold/logs, attack, Denim WS, receipt #2 |
| dRPC public | `base.drpc.org` | нет | heavy → 429 с первого вызова | хвост бесключевых |
| **mainnet.base.org** | `mainnet.base.org` | нет | **общий лимит на IP с mainnet-preconf** — нагрузка сюда слепит опрос flashblocks | ярус 2 (последний резерв), рассылка |
| **mainnet-preconf** | `mainnet-preconf.base.org` | нет | pending-вид флешблока; **eth_getLogs → 429 -32011 всегда** | только `eth_getBlockByNumber pending` (PG 02.11) |
| **mainnet-sequencer** | `mainnet-sequencer.base.org` | нет | только отправка (чтения → 403) | B2: прямой вход секвенсера, прогрев 4 соединений (403 на прогреве — норма) |
| Мёртвые | Lava, 1rpc, Nodereal, BlockPI, BlockReq, Thirdweb×2, Dwellir×2, AllThatNode, Tatum, Alchemy | — | — | `config._DEAD_RPC_HOSTS` (лог `[CONFIG] quarantined 12`) |

---

## 2. Горячие пути (ключи законны)

| Путь | Код | Узлы по порядку |
|---|---|---|
| Отправка tx | `workers/sniper_broadcast.py` `_build_broadcast_tiers` | секвенсер (B2) → base.org → **Ankr (2-я волна)** → Tenderly → dRPC → publicnode → blastapi → Chainstack; fallback: dRPC-key×2, Infura×3, Zan… (14 URL, прогрев всех) |
| Подтверждение Morpho (confirm) | `workers/morpho_gate.py` | **Ankr (reserved)** → publicnode → dRPC → dRPC-key → Tenderly → Chainstack → blastapi → base.org (таймаут 250 мс, первые 2) |
| Предпроверка Moonwell | `moonwell_worker._preflight_reserved` | Ankr (reserved), иначе бесплатный пул |
| Квитанции | `services/receipt_collector._receipt_urls` | **Chainstack** → publicnode → blastapi → base.org → Tenderly |
| Чтение квитанции выстрела (sniper) | `sniper_oracle._ONCHAIN_READ_URL` | **Chainstack** первым, затем пул оракула |
| Первая засечка transmit/разлока | `services/flashblocks_feed.py` | WS-поток кадров флешблоков (`wss://mainnet.flashblocks.base.org/ws`) + опрос `eth_getLogs pending`: **Chainstack** → blastapi → Tenderly (preconf — только getBlockByNumber). Chainstack оставлен решением владельца 02.11: с ним опрос первым в 16–45% раундов, без — 6–8% |
| Denim (с 05.11 18:00 UTC) | `services/denim_feed.py` | `DENIM_WS_LANES=hl=wss://base-rpc.publicnode.com`; опрос flashblocks уходит в резерв |

**Почему:** потеря здесь = потеря денег; квоту бережёт потолок `RPC_BUDGET` (после 80% ключ — только отправка tx).

---

## 3. Холодные пулы (KT: ключи — только запас)

`services/rpc_tiers.py` (флаг `RPC_KEYS_FALLBACK_ONLY=1`): **ярус 0** бесключевые → **ярус 1** ключевые, выбор по
`used/cap` за сутки (без потолка — `used/RPC_KEYS_NOCAP_REF`=25000), закрытые потолком мимо, медленные
(`RPC_SLOW_KEYED_HOSTS`, по умолчанию Zan ~1 с/вызов) +1 — последними среди ключей → **ярус 2** base.org.

| Пул | Код | Потребители | Выбор (KT) |
|---|---|---|---|
| **protocol** (3 rps) | `services/rpc_protocol_pool.get_protocol_w3` | morpho_refresh, morpho_census, morpho_discovery, Moonwell (eth_call), moonwell_tg, compound* | round-robin по первым **3** бесключевым (publicnode, blastapi, Tenderly; `PROTOCOL_POOL_KT_SPREAD_N`) → ключ с наибольшим остатком → base.org. *Было: Chainstack вторым в четвёрке, без него — Infura* |
| **attack** | `rpc_protocol_pool.get_attack_w3` | morpho_attack (near-liq HF<1.1, 8 с) | publicnode → blastapi → ключ; с ключа назад раз в `ATTACK_HEAD_RETRY_SEC`=60. *Было: Chainstack первым и прилипание до ошибки* |
| **cold** (3 rps) | `services/rpc_cold_pool.get_cold_w3` | dex_liquidity, receipt-фолбэк, position_refresh, hf_batch, uniswap_ws… | бесключевые по порядку → ключ по остатку → base.org |
| **logs** (4/2 rps) | `services/rpc_logs_pool.get_logs_w3` | Moonwell `_logs`, discovery, protocol_state | лучший score среди бесключевых → ключ по остатку |
| **oracle_logs / ORACLE_TX** (4 Гц ×2) | `sniper_oracle._ORACLE_LOGS_URL_POOL`, `oracle_tx_worker` | подтверждение AnswerUpdated (запечатанный блок) | blastapi → publicnode → Tenderly → (ключ по остатку: Infura×3, dRPC×2); с ключа назад через `ORACLE_LOGS_KEY_HEAD_RETRY_SEC`=15. Chainstack вне пула (OLC, `ORACLE_LOGS_CHAINSTACK=0`). **LH:** голова — из потока newHeads (`services/local_head.py` ← `denim_feed`, publicnode WS), а не `eth_blockNumber`; getLogs — на новом блоке и в окне перескана `ORACLE_LOGS_RESCAN_WINDOW_SEC`=0.8 с; голова старше 3 с → RPC как раньше; «узел ещё не видит голову» — без ротации. **OM:** getLogs делает только oracle_logs_loop — по объединению адресов (13 + 20 ORACLE_TX), каждый ответ уходит в очередь ORACLE_TX (`oracle_tx_worker.deliver`), тот обрабатывает своим `_process_oracle_log`; луп молчит > `ORACLE_MERGE_STALE_SEC`=5 → ORACLE_TX опрашивает сам |
| spot (DEX-цены) | `rpc_protocol_pool._SPOT_URL_CANDIDATES` | price-dex-spot (30 с) | publicnode → Tenderly → blastapi → dRPC → base.org (без ключей) |
| price HTTP | `workers/price_worker` | price-http | Tenderly |
| SVR scheduler | `workers/svr_apply_scheduler.py` | svr_apply (getLogs/blockNumber, 0.5 с), newHeads WSS (2 кандидата, free-first) | blastapi → publicnode → Tenderly → base.org. **LH2:** поток newHeads не видит нового блока → скан без RPC пропускается; на новом блоке голова — у того же узла, что getLogs (окна без перекрытия, разлок не потерять) |
| V5 pools | `services/v5_pool_state.py` | v5_pools (20 с) | 5 URL бесключевых |

**WS (не видны счётчику RPC_BUDGET):** цены Chainlink `[PRICE] WebSocket` и `ORACLE_AIO price_feed_loop` — dRPC;
`MORPHO_WS` (Borrow push) — dRPC; Denim — publicnode; SVR newHeads — free-first; Chainstack WS выключен.

---

## 4. Бюджет и защита ключей

- **`services/rpc_budget.py` (RPCB):** хук `requests`/`aiohttp` — счёт JSON-RPC по меткам (`cs#1/2`, `inf#1/2/3`,
  `drpc#1/2`, прочие — хост), потоку и методу; `[RPC_BUDGET]` раз в `RPC_BUDGET_REPORT_SEC` (**600 — постоянно**, решение владельца 02.11: 10-мин срезы ловят шторма 429 и уход на ключи, которые часовое среднее размывает; матрица ≈430 КБ/сут, RPC не тратит);
  сутки в `data/rpc_budget_day.json`; матрица — `data/rpc_budget_matrix.jsonl`.
- **Потолок** `RPC_BUDGET_DAILY="cs#1=90000,cs#2=90000,inf#1=25000,inf#2=25000,inf#3=25000"`: после 80% ключ отдаёт
  только `eth_sendRawTransaction`, на 100% закрыт до 00:00 UTC; TG 80%/🔒.
- **RBC:** отказ потолка = `RPC_BUDGET: daily cap <метка> (quota limit, 429)` — пулы/Moonwell считают его квотой
  (кулдаун 1800 с); `rpc_budget.is_closed(url)` — flashblocks и oracle-пулы обходят закрытый ключ до 00:00 UTC.
- **CSK** `services/chainstack_failover.py`: пулы держат URL #1, запрос переписывается на активный ключ —
  `is_closed`/`usage` учитывают перезапись.
- **eth_chainId кэш (CID):** web3 7.14 спрашивал chainId 2× на каждый eth_call.

---

## 5. Замер: база до KT (матрица 12:18–12:28 UTC 02.11, 10 мин)

| Узел | выз/с | Кто (вызовов за 10 мин) | 429 |
|---|---|---|---|
| blastapi | 9.86 | oracle_tx 1971, flashblocks 1735, svr_apply 1328, oracle_logs 200 · **eth_blockNumber 2959**, getLogs 2384 | 292 |
| Tenderly | 5.42 | oracle_logs 963, flashblocks 728, price-http 685, moonwell 509 | 219 |
| publicnode | 2.24 | moonwell 264, price-onchain-ratio 241, dex-spot 241, census 205, attack 130 | 403×5 |
| **drpc#1** | 1.40 | **oracle_logs 727**, sniper_loop 56, oracle_tx 54 | 26 |
| **inf#1** | 1.38 | **census 280, moonwell 255, refresh 158**, oracle_logs 77, sniper_loop 56 | 137 |
| **inf#3** | 1.16 | **refresh 499**, oracle_logs 75, sniper_loop 56, moonwell 52 | 110 |
| mainnet-preconf | 1.02 | flashblocks **615 × eth_getLogs — все 429** (устранено PG) | 614 |
| **drpc#2** | 0.60 | oracle_logs 303, sniper_loop 56 | 26 |
| **inf#2** | 0.42 | moonwell 122, oracle_logs 71, sniper_loop 56 | 41 |
| mainnet-sequencer | 0.37 | sniper_loop 224 (прогрев, 403 — норма) | — |
| base.org / base.drpc.org / zan / ankr | 0.21 / 0.09 / 0.09 / 0.04 | прогрев рассылки, cl_aggr_warm, confirm keepalive | — |

**Ключи ≈5 выз/с — всё холодные потоки** (oracle_logs, census, refresh, moonwell) + прогрев рассылки.

### 5a. После KT+PG (матрица 12:37–12:47 UTC)

| Ключи | До | После |
|---|---|---|
| Infura #1/#2/#3 | 2.96/с (census, refresh, moonwell, oracle) | **0.96/с** (−68%): холодных пулов на Infura нет, остались oracle_logs/oracle_tx + прогрев |
| dRPC #1/#2 | 2.00/с | 2.10/с — oracle_logs 928, oracle_tx 215 за 10 мин |
| Все ключи | 4.96/с | **3.06/с** (−38%) |
| preconf getLogs (все 429) | 1.02/с | **0** |

Остаток на ключах — два 4-Гц поллера оракула (бесплатные blastapi/publicnode/Tenderly у них в 429 → запас) и прогрев
рассылки → LH (13:00) и P6.

### 5b. После LH (матрица 13:00–13:10 UTC)

| | База 12:18 | После KT 12:37 | **После LH 13:00** |
|---|---|---|---|
| Все ключи, выз/с | 4.96 | 3.06 | **1.29 (−74%)** |
| — из них прогрев рассылки (sniper_loop, 56/10 мин на ключ) | 0.47 | 0.47 | 0.47 → P6 |
| — oracle_logs/oracle_tx на ключах | ≈1.9 | ≈2.0 | ≈0.82 (запас при 429 Tenderly) |
| blastapi eth_blockNumber / 10 мин | 2959 | 2339 | **837** |
| blastapi всего, выз/с | 9.86 | 9.87 | 7.42 |

`[LOCAL_HEAD] 300s: oracle_logs:local=857 :rpc=1, oracle_tx:local=1107 :ahead=16`. Раунды подтверждаются
(`oracle_preconf` 3, `via=sealed` 1, `APPLIED` 5 за 10 мин). Прогноз суток: Infura ≈13–19k на ключ (потолок 25k), dRPC ≈33k
на ключ (без потолка). Tenderly перегружен (429 ×300/10 мин: flashblocks, price-http, moonwell, morpho_refresh) — следующий
рычаг: svr_apply на поток головы, слияние поллеров оракула, P6.

### 5c. После OM+LH2 (матрица 13:58–14:08 UTC)

| | База 12:18 | LH 13:00 | **OM+LH2 13:58** |
|---|---|---|---|
| Все ключи, выз/с | 4.96 | 1.29 | **1.22** (прогрев 0.47 + oracle_logs-запас ≈0.7) |
| blastapi, выз/с | 9.86 | 7.42 | **6.08** (поток `oracle_tx` исчез; svr_apply 1328 → 701/10 мин) |
| Tenderly, выз/с | 5.42 | 5.87 | **4.25** |
| Все HTTP RPC (≈), выз/с | ≈27 | ≈18 | ≈15 |

Приёмка OM по событию: `[ORACLE_TX] 300s: mode=merged scans=0 updates_detected=8 signals_emitted=8 decode_fail=0
delivered=56 processed=56 dropped=0` при `oracle_preconf`=8 за то же окно; `[LOCAL_HEAD] … oracle_tx:merged=1219
svr_apply:local=580`. Остаток на ключах: прогрев рассылки (P6) и oracle_logs на запасе, когда бесплатные в 429.

---

## 6. Открытые резервы экономии (по матрице)

| # | Что | Оценка | Время |
|---|---|---|---|
| P3 | Доля холодных на ключе: холодный поток получает отказ после ~50% потолка — вторая половина гарантированно горячим | гарантия горячим | без потерь |
| P4 | ✅ LH 13:00 (голова oracle-поллеров из потока), ✅ OM 13:58 (один getLogs за оба поллера), ✅ LH2 13:58 (svr_apply без blockNumber между блоками). Открыто: oracle_logs уходит на dRPC/Infura ≈0.7 выз/с, когда blastapi/publicnode/Tenderly в 429 — Tenderly перегружен price-http/moonwell/morpho_refresh | ≈−12 выз/с всего HTTP | первая засечка — поток, не меняется |
| P5 | Потолки RPC_BUDGET для `drpc#1/#2` (сейчас без) | защита от выгорания | — |
| P6 | Прогрев рассылки (sniper_loop): `eth_blockNumber` каждые ~11 с на КАЖДЫЙ из 14 URL, в т.ч. ключи fallback-яруса (≈8k/сут на ключ — треть потолка Infura) — реже для fallback-ключей | −2/3 прогрева ключей | замерить, что TLS не остывает (keep-alive узлов) |

---

## 7. История решений (кратко)

- 27.09 R1–R8: ревизия — 10 из 20 провайдеров мертвы; oracle-луп/SVR → blastapi; base.org = общий лимит с preconf.
- 04.10: платный узел нужен только классу «выстрел» — Ankr (reserved confirm), холодные бесплатные.
- 25.10 DT: dRPC-key из головы в хвост (free plan rate limit на аккаунт).
- 02.11 RPCB: счётчик + суточные потолки; CID: кэш eth_chainId (−32% вызовов).
- 02.11 **RBC** `ebe061d2`: закрытый потолком ключ = квота для всех классификаторов; Moonwell ожил.
- 02.11 **OLC** `82d59925`: Chainstack вне пула oracle_logs/ORACLE_TX.
- 02.11 **MAP** `e4432085`: матрица узел×поток×метод.
- 02.11 **KT+PG** `49563959` (LIVE 12:37:50): ярусы (ключи — запас по остатку бюджета) в protocol/cold/logs/oracle/attack;
  preconf без getLogs в опросе flashblocks; бэкап `backups/pre_KT_20261102_123300/`, откат `RPC_KEYS_FALLBACK_ONLY=0`.
- 02.11 `1fc5e0bb`: медленный ключ (Zan) — запас последним (найдено дымовой: выбор по остатку брал Zan).
- 02.11 **LH** `5733d7ee` (LIVE 13:00:41): голова oracle-поллеров из потока newHeads; бэкап `backups/pre_LH_20261102_130024/`,
  откат `ORACLE_LOCAL_HEAD=0`. Строка `[LOCAL_HEAD] 300s: oracle_logs:local=… :rpc=… :ahead=…`.
- 02.11 **OM+LH2** `66647108` (LIVE 13:58:33) + `217a3e20` (строка `[ORACLE_TX] 300s`, 14:09:17): слияние поллеров
  AnswerUpdated, svr_apply без blockNumber между блоками; бэкап `backups/pre_OM_20261102_135544/`, откат
  `ORACLE_MERGE_POLLERS=0` (LH2 — `ORACLE_LOCAL_HEAD=0`).

---

## 8. Как проверять

```bash
# отчёты бюджета (раз в RPC_BUDGET_REPORT_SEC)
ssh -i ~/.ssh/id_ed25519_le_base_lightsail ubuntu@100.60.101.139 \
  'sudo journalctl -u le-base --since "-1h" --no-pager | grep "\[RPC_BUDGET\]"'
# матрица: последние N окон, по узлам — потоки и методы
ssh … 'cd /opt/le-base && venv/bin/python3 scripts/rpc_matrix_report.py 6 --sum'   # последний час одной таблицей
```

`[LOCAL_HEAD]` раз в 5 мин: `*:rpc` должен быть ≈0 (иначе поток newHeads молчит), `*:ahead` — редкие.
`[ORACLE_TX] 300s:` — `mode=merged`, `delivered`=`processed`, `dropped=0`, `updates_detected` ≈ числу `oracle_preconf`; `mode=own` дольше минуты — oracle_logs_loop молчит.

**Признак здоровья по правилу §0:** в матрице у ключевых меток (`cs#*`, `inf#*`, `drpc#*`) в топе потоков — только
горячие (`flashblocks_feed`, `sniper_*`, `svr_*`, `mw_shot`, `confirm*`, `receipt*`) и редкий запас холодных при 429
бесключевых; `sniper_loop` — прогрев рассылки (P6).
