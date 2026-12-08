# Аудит пролива 2026-06-05: почему взяли 5 ликвидаций из 943

> **Дата аудита:** 2026-06-10
> **Метод:** команда из 3 агентов (лог-форензика / код-аудит hot path / кросс-сверка с конкурентами) + кросс-проверка выводов.
> **Данные:** `engine_2026-06-05.log` (110MB, 958k строк, 2026-06-05 05:21 → 2026-06-06 06:49), `analytics/results_competitor/2026-06-08_competitor_audit_v3.{md,json}` (1188 ликвидаций конкурентов за 144h), весь код hot path v3.
> **Все числа — фактические, из лога/кода/аудита. Ссылки на код — file:line на момент аудита.**

---

## 0. Ключевой вердикт

**938 из 1188 ликвидаций ($315.8k из $329.7k gross, 96%) произошли внутри нашего 25.5-часового лог-окна. Бот работал, всё видел — и взял $197 (5 ликвидаций).**

Разбивка причин (наш лог × audit gross):

| Категория | Кол-во | Est. gross | Доля |
|---|---|---|---|
| (б) Кандидат был, **гейты заблокировали** выстрел | 246 | **$115,552** | 37% |
| (а) Позиция в БД, **не в watchlist** | 514 | **$90,300** | 29% |
| (а') В watchlist, **кандидат не сгенерён** (поздно/stale) | 195 | **$47,571** | 15% |
| (в) Стреляли — **проиграли гонку** | 19 | $26,040 | 8% |
| (д) **Ревертнули → самоблок** 60s–6h | 15 | $17,151 | 5% |
| (г) Пары **не покрыты** | 22 | $1,670 | 0.5% |
| **Взяли мы** | **5** | **$197** | 0.06% |

**Выводы уровня стратегии:**
1. Скорость — НЕ проблема: чистую гонку проиграли всего на $26k. Покрытие пар — НЕ проблема: $1.7k.
2. **~$170k взято конкурентами на Δ≥6 блоков (>1.5s после oracle)** — медленные ликвидации, по которым у нас вообще нет режима стрельбы.
3. Внутри «разрешённого» окна стреляем систематически на ~400ms РАНЬШЕ oracle → реверты → самобан → конкурент берёт без борьбы.
4. Гипотеза «проблема в точности, а не в скорости/архитектуре» — **подтверждена**, с уточнением: главная дыра — отсутствие пути исполнения для уже-ликвидируемых позиций (slow-sweeper).

Статистика выстрелов за окно: **544 FIRE → 5 SUCCESS (0.9%), 224 REVERT on-chain, 222 «not in the chain after 5s», 79 убиты 429 (исход неизвестен), 21 полный broadcast fail.**

---

## ЧАСТЬ I — Лог-форензика (факты из engine_2026-06-05.log)

### F1. Бот молчал всё утро пролива (05:21–14:04) — ноль выстрелов

Первый FIRE за сутки — `14:04:02`. При этом в 05–09h бот зафиксировал **81,552** candidate-наблюдений с hf<1.0, а конкуренты забрали 71 (05h) + 186 (06h) ликвидаций (по `AAVE_STATE_WORKER ... LiquidationCall events in batch`).

Виновник — гейт `ws_lead_hard_block`: **57,688 из 57,695** срабатываний за сутки пришлись на 05:00–09:33.

```
2026-06-05 06:16:37 | [SNIPER] skips/60s: ws_lead_hard_block=453 oracle_price_unconfirmed=120 oracle_not_ready=5 corr_ratio_gate=5
2026-06-05 06:16:13 | [SNIPER_CANDIDATE] 0x5eFb1c0b... weETH/wstETH hf=0.9777 ... profit=$18782.18
2026-06-05 09:17:21 | [SNIPER_CANDIDATE] 0x139c238D... weETH/WETH hf=0.9745 ... profit=$35313.36
```

Гейт исчез после рестарта 09:33:55. **ws_lead был залочен >1000ms ~4 часа подряд и «отлип» только рестартом** — значит HTTP-confirm путь (`oracle_tx_worker` → `set_onchain_round_seen`) был мёртв или задушен 429. Это отдельный баг (см. шаг S5-e), не рыночное условие. Крупнейшая разовая потеря дня: ~257 внешних ликвидаций за период молчания.

### F2. 55% выстрелов вообще не попали в чейн

Из 544 FIRE: 463 (85%) ушли через `rpc=gattaca_el`, при этом Kairos **весь день в standard mode** (16/16 warmup-строк `[KAIROS_EL] relay warmed up ... [standard mode]` — EL-контроль не наш ни разу; баланс контракта `[KAIROS] contract ETH balance: 0.0112 ETH`). Единственный «быстрый» канал ничего не гарантировал:
- 222 × `RECEIPT_COLLECTOR ... is not in the chain after 5 seconds`
- 79 × receipt-проверка умерла на `429 Too Many Requests` от `https://arb1.arbitrum.io/rpc`
- 21 × `rpc=none tx=FAIL` (broadcast не удался ни по одному каналу)

### F3. 86% on-chain ревертов — стрельба ДО oracle update

По 217 REVERT `not_liquidatable` с inclusion-меткой: **187/217 (86.2%) inclusion<0**, медиана **−403ms** (p25 −579ms, min −930ms). 380 из 544 fires сделаны при HF≥1.0 on-chain. Бот будится по CEX-цене и кладёт TX в блок раньше Chainlink-апдейта → not_liquidatable → cooldown/NOT_LIQ_BLOCK ровно перед моментом, когда позиция реально открывается.

Классификация landed-исходов (229):

| Причина | Count | % |
|---|---|---|
| `cause=not_liquidatable` | 217 | 94.8% |
| — из них inclusion<0 (до оракула) | 187 | 86.2% от 217 |
| — inclusion>0 (гонка проиграна / HF отскочил) | 30 | 13.8% от 217 |
| `cause=rpc_error` (RETRY) | 6 | 2.6% |
| `cause=revert` generic | 1 | 0.4% |
| SUCCESS | 5 | 2.2% |

В этом логе **нет** BAL#528 / «FL: profit insufficient» / OOG / EXPIRED, нет `[BATCH_FIRE]` (batch-код задеплоен позже, 2026-06-09).

Partial_fail на broadcast (46 FIRE): `max fee per gas less than block base fee` ×23 (все 14:04–14:06 — пик дампа, stale presigned maxFee), `insufficient funds` ×12, `nonce too low` ×11. 160 nonce-resync за сутки.

Пары в ревертах: WETH/USDC 65, WBTC/USDC 54, WETH/USDT 16, WBTC/USDT 11, LINK/USDC 11, weETH/wstETH 9, wstETH/WETH 7.

### F4. SKIP-статистика за сутки (сумма `skips/60s`)

| Reason | Сумма | Комментарий |
|---|---|---|
| low_profit | 85,103 | фоново |
| **ws_lead_hard_block** | **57,695** | 99.99% в 05:00–09:33 — глушил утреннюю волну |
| dust_unprofitable | 25,433 | ~1.2–2k/час в горячие часы |
| oracle_price_unconfirmed | 14,523 | пик утром вместе с ws_lead |
| corr_ratio_gate | 8,063 | weETH/wstETH пары |
| pool_pre_fire | 3,585 | |
| oracle_not_ready | 3,006 | |
| oracle_above_liq_confirmed | 2,379 | |
| contract_revert_blocked | 2,176 | пост-реверт блоки в hot window |
| executing | 1,119 | |
| pre_event_depth_guard | 1,024 | |
| corr_usd_safety_guard | 709 | |
| cooldown | 476 | |
| corr_http_not_confirmed | 380 | |
| no_nonce | 361 | |
| pre_event_oracle_up | 233 | |
| oracle_block_pending | 165 | |
| no_precompute | 40 | |
| stale_liq_price | 4 | gate 9 почти не блокировал — фиксы 06-05 работают |

### F5. Операционные дыры

- **Оператор `0x8cB24baB` без ETH с 19:00:28 ~10 часов** (последний fail 06.06 05:02:08). 12+ fires ушли только через gattaca, sequencer-путь отвергнут (`insufficient funds for gas * price + value: ... have 27757989752664 want 28993744800000`). Потеряны fires до $2,770.
- **15 рестартов процесса за сутки, 6 — в час дампа** (14:03:39, 14:09:33, 14:38:59, 14:41:35, 14:51:24, 15:06:35). Обрывы резкие, без shutdown-строки (лог обрывается на середине HF_BATCH), рестарт за 1–2с — похоже на crash/OOM-kill. Также: 09:33, 10:06, 10:09, 12:41, 13:31, 13:38, 22:27, 22:42, 23:15.
- **11,409 строк с 429 за сутки** (пики: 14h=1070, 19h=1037, 04h=1103) — receipt-контроль и positions-fetch на публичном arb1.arbitrum.io. Бот слеп к судьбе собственных TX (включая залп по киту $40k).

### F6. Разборы характерных проигрышей

**Кейс 1 — первый залп дампа, стрельба до оракула (14:04):**
```
14:04:02 FIRE 0x00aD1b8C... HF=0.9971 profit=$456.25 send=131ms rpc=arb1-sequencer
14:04:03 REVERT 0x00aD1b8C... WBTC/USDC cause=not_liquidatable inclusion=-848ms
14:04:03 FIRE 0x91e9b882... profit=$220.75 → 14:04:04 REVERT inclusion=-860ms
```

**Кейс 2 — stale maxFee → tx-фантомы (14:04–14:06):** 23 FIRE с `partial_fail: max fee per gas less than block base fee` (presigned TX с устаревшим gas в момент спайка base fee), включая `0x03d60763 profit=$3067.68` → not in chain. Затем `14:06:44 timeout nonce resync: chain=2818 (was 2824)` — 6 TX primary-кошелька испарились.

**Кейс 3 — $3,067 окно, 5 попыток, 0 результата (0x03d60763, 14:04–14:55):** фантом (max fee) → 3 REVERT not_liquidatable (inclusion −688/−623/−444ms) → `NOT_LIQ_BLOCK applied` → финальный REVERT 14:55:30 inclusion=−316ms. Все 5 выстрелов раньше оракула.

**Кейс 4 — PRE_EVENT батч 5 целей, все ликвидируемы, все фантомы (16:09:30):** 5× FIRE rpc=gattaca_el (hf 0.9963–0.9978, send 19–94ms) → все 5 «not in the chain after 5 seconds». Latency отличная, единственный доставивший канал ничего не включил.

**Кейс 5 — кит $17.8k weETH/wstETH (0x5eFb1c0b):** виден с hf=0.9777 с 06:16 (задушен утренним ws_lead + corr-гейтами). 16:09:16 FIRE → REVERT inclusion=−271ms; 16:09:28/16:09:59 → not in chain; 16:11:33 → receipt убит 429. Итог $0.

**Кейс 6 — кит $40.8k (0x139c238D, weETH/WETH, debt $2.24M):** 19× `[DECISION] SKIP pool_too_shallow: trade=$1,075,000 pool_tvl=$473,000` за день; hf=0.9745 уже в 09:17. Единственный полноценный залп 17:21:11 (KAIROS_EL submitted 172–187ms) — все receipt-проверки убиты 429. 22:26:10 повторный FIRE $43,183 → `REVERT not_liquidatable inclusion=-350ms trigger=oracle_lag liq_age=3s`.

**Кейс 7 — PRE_EVENT_BACKOFF выключает лучший путь:** `18:53:10 PRE_EVENT_BACKOFF 0x60d60214... 1 consecutive reverts with inclusion<0ms → block PRE_EVENT_FIRE for 120s` (также 04:34:03, 04:34:07). Путь, давший 2 из 5 успехов, блокируется после первого же раннего реверта.

**Кейс 8 — premature-fire дарит позицию конкуренту (0xD9CA02f2, $97k WETH/USDT, $10.4k gross):**
```
15:10:35 FIRE → REVERT not_liquidatable inclusion=-813ms
15:11:33 FIRE → REVERT inclusion=-33ms  → NOT_LIQ_BLOCK applied
15:12:05 [DECISION] [ATTACK] ... profit=$3901   ← заёмщик уже в нашем самоблоке
блок 470,349,440 (Δ=17, ~4+ сек после oracle) — взял конкурент 0xD12810 без конкуренции
```

**Кейс 9 — кандидат есть, fire-путь его не видит (0x7471cC21, $173k WETH/USDC, упущен ДВАЖДЫ: $7.2k и $14.3k+$3.6k):** 05:56:38–48 `SNIPER_CANDIDATE hf=0.9994 score=110 profit=$6974` каждую секунду, параллельно `[SNIPER_FAST] phase1 WETH no_candidates elapsed=1ms`. FIRE не было ни разу.

**Кейс 10 — LST-фиды «бесшумны» (0xb8eD2e86, rETH/USDT $40k):** кандидат с hf<1 **4.5 минуты** (05:53:48 → 05:58:22), за это время ни одного `[FEED] oracle calldata-update: rETH` (только WETH/WBTC/ARB). Per-asset oracle gate ждёт AnswerUpdated по rETH, которого не бывает — rETH-цена производная (rETH/ETH × ETH/USD) и падает вместе с ETH без собственного события. Взял 0xACD41C66.

**Кейс 11 — watchlist опоздал на 6 секунд (0xea4e84f8, $101k WETH/USDC, $15.3k gross):** `04:32:21 HF_BATCH → watchlist (OBSERVE-init)` → `04:32:27 MISSED block=470541735` (взял 0xD12810, Δ=2).

**Кейс 12 — крупнейший кейс окна (0x90C0Bf8D, $167k WETH/USDT, $19.2k gross):** сутки в watchlist, pre_computed=YES. `05:02:05 [TRIGGER] WETH CROSS_DOWN $1,515.24 → $1,510.29 (liq=$1,513.70)` → `05:02:08 FIRE send=166ms rpc=gattaca_el` — **3 секунды между CEX-кроссом и fire** (ждали oracle-gate), конкурент в том же блоке оказался раньше. Receipt не получен (429).

### F7. Чем отличались 5 успехов

| Время | Borrower | Пара | Profit | Путь | Канал |
|---|---|---|---|---|---|
| 14:20:50 | 0x36fbbb20 | WETH/USDC.e | $0.08 | sniper_loop | arb1-sequencer |
| 14:20:50 | 0x152AC4a8 | WETH/USDC.e | $0.08 | sniper_loop | arb1-sequencer |
| 14:20:50 | 0x26903CE9 | WETH/USDC.e | $0.08 | sniper_loop | arb1-sequencer |
| 16:09:01 | 0xAAB9Fc9d | WETH/USDC | $113.67 | **PRE_EVENT path_a** | gattaca_el |
| 16:09:01 | 0x2e2bf1E4 | WETH/USDT | $83.26 | **PRE_EVENT path_a** | gattaca_el |

Три дешёвых — стрельба по УЖЕ глубоко ликвидируемой позиции (HF 0.986–0.993, конкуренции за $0.08 не было) — фактически случайный slow-sweeper. Два настоящих — PRE_EVENT поймал keeper-tx Chainlink в фиде и попал в тот же блок 470363114. **PRE_EVENT-путь: 30 выстрелов → 2 успеха (6.7%) против 0.9% общих** — единственный работающий режим, и он трижды самоблокировался backoff'ом.

---

## ЧАСТЬ II — Код-аудит hot path (подтверждено кодом, file:line)

### C1. Batch B-5 судит corr-пары по USD-ratio — полный обход Gate 11 [CRITICAL, латентный]

`workers/sniper_gates.py:1449-1461`:
```python
_oracle_p = get_oracle_price(coll_symbol) or get_price(coll_symbol) or 0.0
if oracle_confirmed:
    valid = [(b,p) for b,p in valid if p.liq_price <= 0 or _oracle_p / p.liq_price < _exec_thr]  # 0.9995
```
Forward corr-пары (weETH/WETH, wstETH/WETH, rETH/WETH, tBTC/WBTC) batch-eligible (debt ∈ `BALANCER_LIQ_DEBT_V2_ASSETS`, `config.py:1076-1083` → `pre_use_balancer=True`). Для них batch-путь НЕ выполняет ни Gate 11 (ratio_hf), ни on-chain ratio guard, ни `corr_ws_prefire_block`. B-5 — ровно тот USD-gate, из-за которого 2026-06-09 чинили BUG-CROSS-LST («100% not_liquidatable reverts при движении WETH/USD»), но фикс сделан только в single-path. В candidate-фильтре corr-пары проходят при `_ratio_hf_spot ≤ 1.0 + buf` (`sniper_loop.py:311`, buf до 0.008 — т.е. НЕликвидируемые ratio 1.000–1.008 попадают в batch-группу). До 5 неликвидируемых corr-позиций в одном TX → revert. **На проливе 06-05 batch ещё не работал; на следующем — это главный кандидат на массовые реверты.**

### C2. Batch не проверяет свежесть liq_price [HIGH, латентный]

`workers/sniper_gates.py:1398-1413` — B-1 проверяет только `pre_computed_at ≤ PRE_COMPUTE_TTL=180s`. `liq_price_updated_at` (Gate 9, 120s) не проверяется. Также в batch нет Gate 8 (drift), Gate 13, Gate 1 (availability), Gate 12b/15/16.

### C3. Batch claim-leak — двойной выстрел по extra-заёмщикам [HIGH, латентный]

`workers/sniper_broadcast.py:613-620` (`_fire_batch_forensics_coro`): claims extras снимаются сразу после broadcast (~0.85s), пока batch TX в полёте (receipt 0.3–2s). Следующий тик single-path может выстрелить в тех же заёмщиков вторым nonce. После успешного batch extras не получают ни cooldown, ни requeue (receipt_collector ведёт только primary) → серия выстрелов в собственноручно ликвидированные позиции до LiquidationCall-poll (до 30s).

### C4. Batch revert: вся вина на primary [MEDIUM-HIGH, латентный]

`services/receipt_collector.py:917+` классифицирует/блокирует только `claimed[0]`. Если batch ревертнул из-за позиции №3 — primary получает not_liq блок (4/60s→5min, 3/24h→6h), виновник чист → следующий тик собирает новый batch с новым primary → серийный бан хороших позиций. Плюс `_total_mp = Σ max($1..3, profit×0.10)` (`sniper_gates.py:1486`): если контракт пропустит отвалившуюся позицию (try/catch), агрегатный min_profit всё ещё включает её долю → «FL: multi-bal: profit insufficient» для оставшихся.

### C5. mp_wei floor = GATTACA_MIN_PROFIT_USD для ВСЕХ TX [HIGH, латентный]

`workers/position_breakdown_worker.py:424-425`:
```python
_mp_floor = max(getattr(config, "GATTACA_MIN_PROFIT_USD", 1.0), expected_profit * 0.10)
mp_wei = int(_mp_floor / dtc_price * 10 ** debt_decimals)
```
При `MIN_PROFIT_USD=0` и dust-фильтре gas×3 (~$0.10–0.6) бот сознательно стреляет микро-ликвидации с ожидаемым профитом $0.1–$3, но в calldata зашит on-chain минимум ≥$1–3 → детерминированный `FL: profit insufficient` → contract_revert (terminal; 3 шт → 30min блок, `execution_state.py:88-89`) → корм для kill switch. В логе 06-05 таких ревертов нет (не проявилось) — дефект подтверждён кодом.

Дополнительно: `expected_profit × 0.10` считается на момент precompute (до 180s старости); если конкурент откусил 50% позиции (partial), реальный профит вдвое меньше → mp не выполняется → revert.

### C6. Инвалидация после чужой ликвидации — до 30 секунд [CRITICAL]

- `services/aave_state_listener.py:178`: `poll_sec = AAVE_STATE_POLL_SEC (default 30s)` — единственный путь, ставящий sniper-cooldown после чужого LiquidationCall (`analysis/liquidation_call_monitor.py:297-299`).
- `services/debt_burn_scanner.py:250-251` (WSS, real-time) кладёт borrower в breakdown-очередь PRIORITY_HOT, но **не ставит cooldown** и не убирает из watchlist; на каскаде очередь забита.

Окно 0.25–30s: позиция ликвидирована конкурентом, HF в кэше <1, sniper стреляет → not_liquidatable → cooldown → повтор → 4/60s → 5min блок. При 1188 конкурентных ликвидациях это механически генерирует «зомби-выстрелы» — второй по вероятности источник массовых not_liquidatable после oracle-race.

### C7. Kill switch: глобальные паузы на каскаде [CRITICAL]

`core/kill_switch.py:67-69`: 10 consecutive reverts → **глобальная** пауза 5 мин; `:82-85`: daily_loss > $50 → 45 мин. `workers/sniper_loop.py:216-217`, `sniper_oracle.py:526-527`: обе горячие петли `continue` при паузе. Реверты, вызванные нашими же структурными ошибками (C5/C6/oracle-race), скармливают счётчик → бот «тёмный» окнами в самый прибыльный момент.

### C8. attack_refresh / candidate sort: зомби вытесняют boundary-позиции [HIGH]

`workers/attack_window_refresh_worker.py:323`: сортировка ASC по `oracle/liq` ставит глубоко подводные зомби (ratio 0.3–0.8) первыми в 80 urgency-слотов; свежеликвидируемые boundary (0.998–0.9995) — последними. При 4000+ watchlist и cap=100/10s на каскаде boundary вылетают за cap → Gate 9 блокирует именно лучшие выстрелы. То же в `cache/liquidation_index.py:33-39` (`get_nearest` — самые подводные первыми) + `MAX_CANDIDATES_PER_TICK=10` (`sniper_loop.py:374`): хорошая позиция может не дойти до gate chain за тик. Реальный лимит — «3 TX из 10 худших кандидатов».

### C9. liq_price для multi-collateral смещён в обе стороны [HIGH]

a) Основная формула `services/aave_positions_fetcher.py:251-254`: портфельный LT (acc[3]) + токены только best-collateral. Для портфелей с со-движущимися ногами (WETH+wstETH+weETH, E-Mode) знаменатель занижен → liq_price слишком НИЗКИЙ → Gate 12 блокирует реально ликвидируемые позиции → **системные пропуски на ETH-каскаде**.
b) Emergency-fallback наоборот (`attack_window_refresh_worker.py:426-428`, `position_breakdown_worker.py:686-688`): `pos.collateral_amount = total_coll / oracle_p` — весь портфель пересчитан как один актив → liq_price слишком ВЫСОКИЙ → **преждевременные выстрелы** → not_liquidatable. Срабатывает ровно для HOT multi-collateral позиций.

### C10. Gate 6/7 inline precompute: `on_chain_hf` — на самом деле CEX-прокси [MEDIUM]

`workers/sniper_gates.py:663,723`: `_g6_precompute(..., on_chain_hf=hf)`, где `hf = price / pos.liq_price` (CEX-прокси, `sniper_loop.py:425`), а не getUserAccountData. В `_precompute_position` он решает 50%/100% close factor на границе 0.95 (`aave_close_factor.py:75-83`) → неверный DTC → MustNotLeaveDust revert на границе. Комментарий «FIX-G6-P1» утверждает обратное тому, что делает код.

### Race conditions oracle/fire

- **R1 (Phase 0/GATE10a, `sniper_gates.py:1156-1199`, corr `:987-1012`)**: защищён лучше, чем казалось — depth guard требует `pending_price is not None`. Остаточный риск: fallback-symbol pending в `services/sequencer_feed.py:596-612` («can mark the WRONG symbol», TTL 8s).
- **R2**: sequencer_feed пишет pending-цену прямо в oracle_price_cache (`sequencer_feed.py:566-567`) → `get_oracle_price()` НЕ всегда on-chain цена. Это учитывают gates 12b/15/16, но НЕ учитывают: hf_worker, B-5 batch, `_corr_ratio_hf(oracle=True)` Gate 11, attack_refresh ranking.
- **R3**: corr-пары при `oracle_confirmed=True` — подтверждена только coll-нога (`sniper_gates.py:1013-1036`, проверка `:1033` смотрит только `_ws_lead_coll`); debt-нога (WETH) может быть WS-ahead → ratio по неподтверждённому WETH → fire до инклюжена → not_liquidatable. Зеркало BUG-WETH-REVERSE.
- **R4**: B-5 `oracle_confirmed` — снимок на начало тика (`sniper_loop.py:268-270`); окно мс, severity low.

### Гейты, блокирующие ХОРОШИЕ выстрелы

1. Глобальные паузы kill switch (C7).
2. Gate 9 + attack_refresh starvation (C8).
3. **not_liq блоки наказывают позицию за наши ошибки**: 4/60s→5min, 3/24h→6h (`execution_state.py:97-107`). DEEP_LIQ_OVERRIDE спасает только profit ≥ $50 и ratio < 0.97 (`config.py:294-295`) — позиции $5–50 профита невозвратны.
4. **Gate 13 (0.1% debt drift, `sniper_gates.py:1143-1154`)**: на проливе WETH-debt дрейфует на 0.1% за секунды → перманентный skip+requeue для всех пар с WETH-долгом.
5. **corr_usd_safety_guard 1.0005** (`sniper_gates.py:961`): для reverse-пар повторно вводит USD-зависимость, признанную невалидной (`debt_side_utils.py:20-22`); при росте WETH ratio-ликвидируемая позиция блокируется. 709 скипов за сутки.
6. MAX_TX_PER_TICK=3 + MAX_CANDIDATES_PER_TICK=10 с зомби-наполнением (C8).

### Мелкие баги

- `sniper_gates.py:1298`: `_debt_dec = 6 if debt_symbol in ("USDC","USDT","USDC.e","DAI") else 18` — у DAI 18 decimals; dtc_usd в DB/TG для DAI завышен в 1e12 (только forensics/логи, не TX).
- `sniper_loop.py:223-224`: no-op dedup `unique_assets`.
- `sniper_gates.py:906`: мёртвое условие `not _pre_event_fire`.

### Что НЕ подтвердилось кодом

- dtc_wei пересчёт корректен (цена сокращается, over-repay капится Aave, interest buffer 1.001 в `aave_close_factor.py:39`).
- «Неправильный swap path» — не подтверждено: path свежий настолько, насколько precompute (≤180s); Gate 2/BAL re-check есть; alt-fee-tier fallback зеркалится корректно.

---

## ЧАСТЬ III — Кросс-сверка с конкурентами

### Топ-конкурент 0xD12810 ($178,389 / 258 ликвидаций) выигрывает НЕ скоростью

- p50 = 11.5–14 блоков; Δ=0 всего 11 шт ($4.4k).
- **Размер**: 30 ликвидаций >$1k дали $134.5k (75% профита). Avg debt WETH/USDC $9.6k, max $173.6k. Эти киты были у нас в watchlist.
- **Batch**: 207 из 258 — в multi-liq TX (105 уникальных TX, до 6 liq/TX) — выметает каскад одной транзакцией.
- **Архитектура**: minimal proxy (170 байт) → implementation `0x582212…`, entry FastLane-Atlas (`0x8aD1AE9D…`), 5+ EOA. 26 ликвидаций с отрицательным gross (−$9.7k) внутри бандлов — атомарный арбитраж после ликвидации компенсирует.

### Δ=0 / SVR — не приоритет

42 шт за 144h = $9,444. У нас Kairos подключён, но standard mode весь период + 0.0112 ETH на биды. 2.9% рынка.

### Дюст — не проблема

debt<$50 → 349 liq = **$388 gross** (0.1% рынка); debt>$1k → 548 liq = **$308.9k (94%)**. Снижение dust-порогов даст копейки.

### Покрытие пар — не проблема

Матрица §15 закрывает $310,954 из $329,668 (94.3%). Дыры:
- **Same-asset (coll==debt): $7,565** — WETH/WETH $5,466 (3 шт, avg debt $40k), USDT/USDT $1,376, USDC/USDC $721. Свопа не требуется — самое дешёвое расширение.
- LUSD debt (⛔ SWAP_OOG): 122 liq, но **$449 gross** (avg debt $8). Конкуренты #4/#8/#9/#24 «живут» на wstETH/LUSD только по числу, не по деньгам. Чинить не надо.
- USDC.e debt: $135 на 67 liq — дюст.

---

## ЧАСТЬ IV — Кросс-проверка выводов агентов

| Утверждение | Статус |
|---|---|
| mp_wei floor (C5) даёт «FL: profit insufficient» | Код подтверждает; **в логе 06-05 таких ревертов 0** → латентный, проявится на микро-ликвидациях |
| Kill switch глушил бота на проливе (C7) | Код подтверждает механику; прямых строк паузы в лог-форензике не зафиксировано → требует проверки grep'ом по `EXEC_PAUSED`/`KILL_SWITCH` перед фиксом |
| Batch-баги (C1–C4) — причина ревертов 06-05 | НЕТ: batch задеплоен 2026-06-09, в логе нет [BATCH_FIRE]. Это превентивные фиксы |
| ws_lead_hard_block — главный блокер утра | Подтверждено логом (57.7k скипов) и деньгами ($115k категория «гейты»); root cause (мёртвый HTTP-confirm 4 часа) — требует отдельного расследования |
| 86% ревертов — стрельба до оракула | Подтверждено логом (187/217, медиана −403ms) и кодом (CEX-wake без receipt-подтверждения вне Phase 2) |
| Скорость — не проблема | Подтверждено: гонка проиграна на $26k из $315k; 73% рынка взято на Δ≥6 |

---

## ЧАСТЬ V — План усиления (по приоритету $/усилие)

### S1. Slow-sweeper режим — открывает ~$133k+ (73% рынка)

Если on-chain HF<1 **подтверждён** (attack_refresh/hf_batch/getUserAccountData уже считают его) и позиция ликвидируема ≥2 блока — стрелять, минуя `ws_lead_hard_block` / `oracle_fresh_block` / `oracle_price_unconfirmed` / per-asset oracle gate. Это режим «добивания», которым живут 73% рынка (Δ≥6). Решает и проблему LST-фидов без собственных AnswerUpdated (кейс 0xb8eD2e86: 4.5 минуты hf<1 без выстрела).
Файлы: `sniper_gates.py` (новый bypass-путь по флагу `onchain_hf_confirmed` + возраст), `sniper_loop.py` (источник подтверждённого HF), `attack_window_refresh_worker.py` (прокидывать on-chain HF в Position).

### S2. Сломать цикл premature-fire → revert → самоблок (~$17k напрямую + отравляет всё)

- Вне Phase 0 (pre-event) не стрелять до receipt-подтверждения oracle (механика Canary E есть: receipt p50 616ms, 100% wins vs getLogs).
- Реверт not_liquidatable при подтверждённом on-chain HF<1 → немедленная перепроверка + повторный выстрел, а НЕ `NOT_LIQ_BLOCK`.
- `PRE_EVENT_BACKOFF`: не блокировать путь на 120s после 1 раннего реверта (поднять порог/сделать per-borrower) — он дал 2 из 5 успехов при 6.7% hit rate.
- Kill switch per-категория: not_liquidatable из-за competitor/landing-too-early не должен глушить весь бот (`core/kill_switch.py:67-85`).

### S3. Crash-mode промоушен watchlist (~$90–138k)

Падение актива >2–3%/мин → bulk-промоушен всех позиций этого collateral с HF<1.3 из БД в watchlist напрямую, минуя очередь hf_batch (дренирует ~1800/3min — не успевает за обвалом: 514 ликвидаций «в БД, не в watchlist»).

### S4. Починить batch path ДО следующего пролива (C1–C4)

- B-1: исключить corr-пары из batch ИЛИ применять Gate 11 ratio-логику per-member (`sniper_gates.py:1398-1461`).
- B-1: добавить проверку `liq_price_updated_at` (Gate 9).
- Claim lifecycle: extras освобождать после receipt (передавать список в PendingTx); при успехе — requeue+cooldown всех; при реверте — классификация без бана primary (`sniper_broadcast.py:613`, `receipt_collector.py:917+`).
- `_total_mp`: пересчитывать при partial-исполнении / не включать долю отвалившихся.

### S5. Операционная гигиена (без этого S1–S4 бессмысленны)

- a) **ETH операторов**: авто-алерт + авто-пополнение (0x8cB24baB был пуст 10 часов в горячую ночь, 16 fail).
- b) **Receipt collector**: с публичного arb1.arbitrum.io на Alchemy/платный endpoint (11,409×429 за сутки; бот слеп к своим TX).
- c) **Gas при fire**: пересчёт maxFee на момент выстрела вместо stale presigned (23 отказа sequencer в пик 14:04–14:06; PRESIGN_GAS_TOLERANCE недостаточен при спайке base fee).
- d) **Рестарты**: расследовать 6 crash'ей в час дампа (14:03–15:06) — похоже на OOM на c6i.large (2 vCPU/4GB после даунгрейда); проверить `journalctl`/dmesg на oom-kill.
- e) **ws_lead watchdog**: ws_lead >1000ms дольше N минут → принудительный re-bootstrap oracle_tx_worker / алерт (4 часа мёртвого HTTP-confirm утром 06-05 = крупнейшая потеря дня).
- f) **Gattaca верификация**: standard mode = никаких гарантий включения; 222 «not in chain» при rpc=gattaca_el — проверить, доходят ли TX до sequencer вообще, и слать параллельно sequencer-путь всегда (сейчас partial_fail отсекал его по nonce/funds/fee).

### S6. Точность параметров (код-аудит)

- a) `mp_wei` floor: `max(0.5, expected_profit×0.10)` для non-Gattaca; GATTACA-floor только когда TX реально идёт в Kairos (`position_breakdown_worker.py:424`).
- b) liq_price multi-collateral: per-asset разложение (уже фетчится в breakdown) вместо портфельного LT; убрать подмену «весь портфель = один актив» в emergency-fallback (`aave_positions_fetcher.py:251`, `attack_window_refresh_worker.py:426`, `position_breakdown_worker.py:686`).
- c) attack_refresh sort: urgency = близость к 1.0 снизу (например `abs(ratio−0.999)`), зомби ratio<0.97 в хвост; то же для кандидатов scan_loop (`attack_window_refresh_worker.py:323`, `sniper_loop.py:374`, `cache/liquidation_index.py:33`).
- d) Gate 6/7: не передавать CEX-прокси как `on_chain_hf`; на границе 0.95 — быстрый getUserAccountData (borderline-кэш уже есть) (`sniper_gates.py:663,723`).
- e) Corr oracle_confirmed: проверять ws_lead обеих ног (`sniper_gates.py:1033`).
- f) Gate 13: ослабить/пересмотреть 0.1% drift для WETH-debt на каскаде (перманентный requeue-цикл).
- g) corr_usd_safety_guard 1.0005 — пересмотреть для reverse-пар (709 блоков за сутки, USD-логика признана невалидной для ratio-пар).
- h) Инвалидация чужих ликвидаций: debt_burn_scanner (WSS, real-time) → сразу `set_cooldown(borrower, 30)` + пометка «pending verify»; LiquidationCall с 30s-poll на WSS subscribe (`services/debt_burn_scanner.py:250`, `aave_state_listener.py:178`).

### S7. Дешёвые расширения

- Same-asset пары (WETH/WETH, USDT/USDT, USDC/USDC): $7.5k/144h, своп не нужен, минимальный код.
- pool_too_shallow для китов: partial-liquidation с размером под реальную ёмкость пула (кит $40k profit блокировался весь день при trade $1.07M vs TVL $473k — partial на $400k прошёл бы).

### Мелочи / гигиена кода

- DAI decimals в forensics (`sniper_gates.py:1298`).
- no-op dedup `unique_assets` (`sniper_loop.py:223-224`).
- мёртвое условие `not _pre_event_fire` (`sniper_gates.py:906`).

### НЕ делать (данные опровергают)

| Идея | Почему нет |
|---|---|
| Timeboost EL биды | Δ=0 — всего $9.4k рынка за 144h; Kairos и так standard mode |
| LUSD swap fix (SWAP_OOG) | $449 gross на 122 ликвидации за 6 дней |
| Снижение dust-порогов | debt<$50 = $388 на весь рынок |

---

## Приложение: сводные числа окна 2026-06-05 05:21 → 2026-06-06 06:49

| Метрика | Значение |
|---|---|
| Ликвидаций конкурентов в окне | 938 ($315.8k gross) |
| Наших SUCCESS | 5 ($197) |
| FIRE всего | 544 |
| REVERT on-chain | 224 (217 not_liquidatable) |
| inclusion<0 (до оракула) | 187/217 = 86.2%, медиана −403ms |
| «not in the chain» | 222 |
| Receipt убит 429 | 79 |
| Broadcast fail | 21 |
| Fires при HF≥1.0 on-chain | 380/544 |
| ws_lead_hard_block скипов | 57,695 (99.99% в 05:00–09:33) |
| Строк с 429 | 11,409 |
| Рестартов процесса | 15 (6 в 14:03–15:06) |
| Оператор без ETH | 0x8cB24baB, 19:00 → ~10h |
| Kairos EL режим | standard mode весь день, баланс 0.0112 ETH |
| PRE_EVENT hit rate | 2/30 = 6.7% (vs 0.9% общий) |

---

# ЧАСТЬ VI — План фиксов (по приоритетам, 2026-06-10)

Логика приоритизации: **(1) что взорвётся на следующем проливе, (2) что дёшево и разблокирует всё остальное, (3) $-эффект, (4) зависимости между фиксами**.

## Фаза 0 — Проверки перед фиксами (≈1–2 часа, без изменений кода)

| # | Проверка | Зачем |
|---|---|---|
| 0.1 | Grep лога по `EXEC_PAUSED`/`KILL_SWITCH`/`consecutive` — срабатывал ли kill switch на проливе, суммарное тёмное время | C7 подтверждён кодом, но не логом. Если пауз не было — фикс kill switch уходит в Фазу 2 как превентивный |
| 0.2 | Root cause залипания ws_lead >1000ms 05:21–09:33: grep `ORACLE_TX`/`oracle_logs`/429 за это окно — умер oracle_tx_worker или его душил 429 | От ответа зависит фикс 1.5: watchdog или смена endpoint'а |
| 0.3 | На сервере: `journalctl -u radar` + `dmesg \| grep -i oom` за 2026-06-05 14:00–15:10 — подтвердить OOM-kill | 6 рестартов в час дампа. c6i.large (4GB, даунгрейд 06-03) — главный подозреваемый |
| 0.4 | Судьба 222 «not in chain» при rpc=gattaca_el: выборочно проверить 5–10 tx_hash через Arbiscan/RPC — TX вообще доходили до sequencer? | Если Gattaca в standard mode молча дропает — меняется broadcast-стратегия (фикс 1.8) |

## Результаты Фазы 0 (выполнена 2026-06-10)

| # | Проверка | Результат | Влияние на план |
|---|---|---|---|
| 0.1 | Kill switch на проливе | **НЕ срабатывал ни разу** (0 строк pause/KILL_SWITCH/EXEC_PAUSED за сутки) | C7 — превентивный, не причина потерь 06-05. Фикс 2.5 остаётся, приоритет ниже |
| 0.2 | Root cause ws_lead 4h блока | **BUG-WS_LEAD_LST — уже починен** в тот же день (`oracle_tx_worker.py:473-492`: ws_lead для композитных LST рос бесконечно — `_oracle_updated_ts[weETH]` обновлялся каждым WETH-тиком price_worker, а `_onchain_round_seen_ts[weETH]` только при редком событии ratio-фида: weETH 1 раз, wstETH 1 раз, rETH 0 раз за 25.5h). Фикс синкает round_seen LST при HTTP-подтверждении WETH; задеплоен в середине 06-05 (после: 4 скипа против 57,688 до). Проверено: фикс на сервере есть | Фикс 1.5 переформулирован: не «watchdog на залипание», а **regression-алерт**: ws_lead>1000ms у любого актива дольше 2 мин → TG. Класс бага «тихий гейт-блок на часы» не должен повторяться молча |
| 0.3 | OOM / рестарты | **НЕ OOM**: все 15 рестартов 06-05 — `Deactivated successfully` (штатный systemctl restart), kern.log 0 OOM-строк. Это были **деплои фиксов прямо посреди дампа** (GATE 9 / Gate 5/6 фиксы от 06-05) | Фикс 1.9 переформулирован: **деплой-дисциплина при волатильности** + быстрый прогрев watchlist после рестарта (волны in_db_not_watchlisted коррелируют с рестартами) |
| 0.4 | Судьба 222 «not in chain» | **ПОДТВЕРЖДЁН ЧЁРНАЯ ДЫРА: 20/20 проверенных TX никогда не попали в чейн; все 221 уникальных — fires где первым ответил gattaca_el.** Механизм: `sniper_broadcast.py:224-230` — первый результат (Gattaca ~2.3ms) **отменяет** остальные tasks; запрос к arb1-sequencer (3.7ms RTT + 276ms обработки) отменяется до завершения. Kairos в standard mode (весь день) молча дропает TX → TX не доходит до sequencer вообще. 183 из 221 без partial_fail — sequencer-путь отменён тихо | **НОВЫЙ КРИТИЧЕСКИЙ ФИКС 1.10** (вероятно, №1 по эффекту из всей Фазы 1): 41% всех fires испарились, включая подтверждённо ликвидируемые позиции (PRE_EVENT батч 16:09:30 ×5, кит $17.8k) |

## Фаза 1 — P0: стоп-кровотечение — ✅ ВЫПОЛНЕНА 2026-06-10 (код локально, деплой pending)

**Горит сильнее всего: batch-код задеплоен 2026-06-09 и не пережил ни одного каскада + фикс 1.10 (broadcast чёрная дыра).**

Статус реализации (2026-06-10, тесты: 91 passed; 2 падения в TestHappyPath — pre-existing на master до правок):

| Фикс | Статус | Где реализовано |
|---|---|---|
| 1.10 | ✅ | `sniper_broadcast.py`: `_drain_broadcast_tasks()` — победитель не отменяет остальные пути; `[BROADCAST_DRAIN] ⚠ gattaca-only` лог если ни один HTTP не подтвердил доставку |
| 1.1 | ✅ | `sniper_gates.py` B-1: `is_correlated_debt_pair → return False` (corr-пары single-fire через Gate 11; полный per-member ratio — фикс 5.4) |
| 1.2 | ✅ | `sniper_gates.py` B-1: `safe_age(liq_price_updated_at) > LIQ_PRICE_MAX_AGE_SEC → skip` |
| 1.3 | ✅ | `PendingTx.batch_borrowers` + `_finalize_batch_extras()` в receipt_collector (все терминальные пути: success/revert/timeout/fail/retry); раннее снятие claims в `_fire_batch_forensics_coro` удалено |
| 1.4 | ✅ | receipt_collector: batch-реверт → 15s cooldown всем членам + HOT requeue, БЕЗ NOT_LIQ_BLOCK/contract_revert бана primary; pair-guard: 3 batch-реверта пары за 10 мин → batch-пауза пары 10 мин (`is_batch_pair_blocked` проверяется в B-1) |
| 1.5 | ✅ | `oracle_tx_worker.py`: `_ws_lead_watchdog()` (30s) — ws_lead>1000ms дольше 2 мин → re-confirm latestRoundData + TG (throttle 30 мин) |
| 1.6 | ✅ | `config.RPC_RECEIPT` (env `ARB_RPC_RECEIPT` — добавлен на сервер: Alchemy 2JkTL8); `_get_receipt_w3`: RPC_RECEIPT → NATIVE fallback |
| 1.7 | ✅ | `sniper_loop._maintenance_loop`: hourly баланс всех операторов (primary + operator_pool), TG при < `OPERATOR_LOW_ETH=0.001`. ⚠ На 2026-06-10 оператор `0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019` = 0.00069 ETH — **пополнить вручную** |
| 1.8 | ✅ | `gas_cache.get_fire_gas_price_wei()` (headroom `GAS_FIRE_HEADROOM=1.30`, только подпись TX — Arbitrum списывает base fee, превышение бесплатно; оценка затрат не тронута); gas poll 15s→5s; применён в single-fire, batch-sign, presign (decision_worker) |
| 1.9 | процессный | Деплой-дисциплина при волатильности — кода нет; прогрев после рестарта → фикс 3.2 |
| бонус | ✅ | `tg.notifier` НЕ имеет `send_admin`/`send` — алерты Kairos LOW и pool-exhausted/SWAP_OOG **молча падали всегда** (try/except). Все 5 вызовов переведены на `send_direct` |

| # | Фикс | Где | Эффект | Усилие |
|---|---|---|---|---|
| 1.1 | **Batch: исключить corr-пары из batch** (быстрый вариант; ratio-логика per-member — фикс 5.4) | `sniper_gates.py:1398` (B-1: `is_correlated_debt_pair → skip`) | Убирает главный источник будущих batch-ревертов (C1: USD-gate вместо Gate 11, в группу попадают ratio 1.000–1.008) | XS |
| 1.2 | **Batch: проверка Gate 9** (`liq_price_updated_at ≤ 120s`) в B-1 | `sniper_gates.py:1398-1413` | Stale-позиции не стреляют batch'ем (C2) | XS |
| 1.3 | **Batch: claim lifecycle** — extras освобождать после receipt, не после broadcast; при успехе — cooldown+requeue всех members | `sniper_broadcast.py:613`, `receipt_collector.py` (PendingTx: список borrowers) | Убирает двойные выстрелы и стрельбу в собственноручно ликвидированные (C3) | S |
| 1.4 | **Batch: классификация реверта без бана primary** — при batch-реверте либо короткий cooldown всем, либо никому NOT_LIQ_BLOCK | `receipt_collector.py:917+` | Убирает серийный 6h-бан хороших позиций (C4) | S |
| 1.5 | **ws_lead regression-алерт** (по итогам 0.2: root cause BUG-WS_LEAD_LST уже починен): ws_lead >1000ms у любого актива дольше 2 мин → TG-алерт + принудительный re-bootstrap round_seen через latestRoundData | `oracle_tx_worker.py` / `price_cache.py` | Класс «тихий гейт-блок на часы» (стоил утро = ~$115k категория) детектится за минуты | S |
| 1.6 | **Receipt collector с публичного arb1 на Alchemy/платный endpoint** | `receipt_collector.py` (источник RPC) | 11,409×429 за сутки; перестаём быть слепыми к своим TX (79 неизвестных исходов, кит $40k) | XS |
| 1.7 | **ETH операторов**: пополнить 0x8cB24baB сейчас + hourly balance check всех 5 операторов с TG-алертом (по образцу Kairos-проверки) | `sniper_loop.py` (_maintenance_loop) | 10 часов мёртвого оператора не повторятся | XS |
| 1.8 | **Gas при fire**: presigned maxFee < текущий base fee × 1.1 → live re-sign с актуальным gas вместо отправки stale TX | `sniper_gates.py` (TX selection post-gate) | 23 отказа sequencer в пик 14:04–14:06 (включая $3,067) | S |
| 1.9 | **Деплой-дисциплина** (по итогам 0.3: рестарты были деплоями, не OOM): не деплоить во время волатильности; после рестарта — приоритетный прогрев HF<1.05 из БД (см. 3.2) | процесс + `main.py` bootstrap | 6 рестартов в час дампа с холодным watchlist не повторяются | XS |
| 1.10 | **🔴 Broadcast чёрная дыра** (по итогам 0.4): Gattaca-ответ НЕ отменяет HTTP-пути. Варианты: (а) не включать gattaca в FIRST_COMPLETED-гонку — слать параллельно, ждать первый **HTTP** успех; (б) при победе gattaca дожидаться завершения sequencer/Alchemy tasks (не cancel). Gattaca в standard mode = не доставка | `sniper_broadcast.py:224-241` (_do_broadcast_aio) | **41% всех fires (222) испарялись не доходя до sequencer** — включая подтверждённо ликвидируемые позиции. Вероятно, крупнейший единичный фикс точности | S |

**Итог Фазы 1: бот перестаёт сам себя убивать операционно, batch не взорвётся, каждый fire реально доезжает до sequencer.**

## Фаза 2 — P1: доктрина «подтверждённый выстрел» (убирает 86% ревертов + открывает 73% рынка) — ✅ ВЫПОЛНЕНА 2026-06-10 (коммит 67648bd7, деплой pending)

Ядро ответа на «стреляем мимо». S1 и S2 делаются вместе — две стороны одного правила: **стреляем только когда on-chain состояние подтверждено — зато тогда стреляем всегда.**

### Результаты предкодового изучения кода (расхождения аудита с фактом)

| Что предполагал аудит | Что показал код | Влияние на фикс |
|---|---|---|
| 2.4: «per-borrower вместо per-path» | Backoff `pre_event_state.py` **уже per-borrower** (`_backoff_until: dict[str, float]`); реальная проблема — `_N_BAD=1` (FIX-PROLIV-4 опустил 2→1). Отдельный per-asset kill switch `_is_pre_event_disabled` (>20% rate) не тронут | Фикс сведён к `_N_BAD` 1→3 |
| 2.5: «not_liquidatable кормит глобальный счётчик» | `db.get_consecutive_reverts` **уже исключает** not_liquidatable (сбрасывает серию). Race-реверты кормили только `get_daily_loss_usd` (газ всех failed TX → $50 → 45 мин паузы) | Фикс сведён к категориям daily_loss + каскадный порог consecutive |
| 2.1: «прокидывать on-chain HF в Position» | `attack_window_refresh_worker` уже считал `hf_chain` из getUserAccountData каждые ≤10s, но **выбрасывал** (только пересчёт liq_price). Position (`__slots__`) полей не имел | Подтверждено — поля добавлены |
| — | **Бонус-баг**: 3 мёртвых вызова `send_admin` (нет в `tg/notifier.py`) пережили Фазу 1 — алерты PRE_EVENT_KILL_SWITCH / STALE_BLOCK>5min / SENTINEL_LAG молча падали | Починено в 2.4 |

### Статус реализации (2026-06-10, тесты: 103 passed, 12 новых; 2 падения TestHappyPath — pre-existing на master)

| Фикс | Статус | Где реализовано |
|---|---|---|
| 2.1 | ✅ | Position: `+onchain_hf/+onchain_hf_at/+onchain_hf_sub1_since`, единая запись `record_onchain_hf()` (`position_cache.py`); `attack_window_refresh_worker` и `position_breakdown_worker` (основной breakdown с переносом `sub1_since` между объектами + `_try_direct_hf_update`) прокидывают HF; attack_refresh при HF<1 ставит `add_target(ttl=15)` → targets-путь `_scan_loop` пропускает sweeper мимо ценовых прокси-фильтров (включая кривой liq_price у multi-collateral, и подменяет hf на `onchain_hf` для корректного close factor в Gate 6/7); в gate chain `_sweeper_confirmed()` обходит ВСЕ oracle-гейты (debt-side margin / corr ratio / USD ratio / borderline / Gate 12b / pre-event / oracle_fresh / ws_lead) + incl-block в Gate 0; экономические гейты (profit/dust/pool/Balancer/Gate 9 stale liq_price) сохранены. Новый exec path `path_s` (`execution_paths.py`), trigger_reason `onchain_sweep`. Конфиг: `SWEEPER_ENABLED`, `SWEEPER_HF_MAX_AGE_SEC=15`, `SWEEPER_MIN_SUB1_AGE_SEC=0.5` (≥2 блока) |
| 2.2 | ✅ | `sniper_gates.py`: Gate 12b, debt-side гейт и corr `corr_http_not_confirmed` инвертированы из negative-only в **позитивное подтверждение** — confirmed-цена должна быть НИЖЕ liq×thr (debt-side: ВЫШЕ debt_liq×margin), незасеянная (0.0) теперь блокирует; Phase 0 detection перенесена ПЕРЕД confirm-гейтами в обеих ветках (non-corr и corr) — pre-event путь жив; при блоке 12b запускается фоновый borderline-чек (будит scan_loop при HF<1). Исключения из доктрины: `_pre_event_fire` / `oracle_confirmed` / `_sweep_ok` |
| 2.3 | ✅ | `receipt_collector.py`: после not_liquidatable реверта — `_reverify_onchain_hf()` (одиночный eth_call getUserAccountData на receipt-треде); HF<1 → `REVERT_STILL_LIQ`: 2s cooldown + HOT requeue + `add_target(ttl=30)` + seed `onchain_hf` в Position (следующий выстрел идёт sweeper-путём path_s), БЕЗ `record_not_liquidatable_revert`; кап `_still_liq_rearm_allowed` 3 re-arm/60s против мисклассифицированных ревертов (gas<100k pre-filter может спутать MustNotLeaveDust с not_liq). HF≥1 или RPC-fail → прежний blacklist-путь |
| 2.4 | ✅ | `pre_event_state.py`: `_N_BAD` 1→3 (контекст: FIX-1.10 закрыл broadcast-дыру — дропы больше не норма; FIX-2.3 удешевил промах до ~$0.01 газа); 3 мёртвых `send_admin` → `send_direct` (`sniper_gates.py:124,306`, `sniper_oracle.py:463`) |
| 2.5 | ✅ | `db.get_daily_loss_usd(exclude_categories=...)`; `kill_switch.check()`: pause-триггер считает только технический loss (без not_liquidatable/competitor), race-loss > $50 → лог раз в 30 мин без паузы; на каскаде (`aggression_state.is_aggressive()` = cascade_p>0.7 от fragility_worker) порог consecutive reverts ×2 |
| 2.6 | ✅ | `debt_burn_scanner._handle_burn_log`: burn watchlist-заёмщика → `set_cooldown_pending_verify(30s)` в реальном времени (WSS) + HOT requeue; breakdown (оба пути), подтвердив HF<1, снимает ТОЛЬКО такой cooldown через `confirm_still_liquidatable()` (post-revert cooldown'ы не трогаются); вторая WSS-подписка на том же соединении: Aave Pool + LiquidationCall → `process_liquidation_call_fast` (немедленный 30s cooldown; дедуп по (tx_hash, borrower) защищает от повтора — 30s-poll `aave_state_listener` остаётся backstop'ом). Попутно: topics/data нормализуются в bytes перед `_extract_event_data` — обход латентного бага `lstrip("0x")` для строковых WS-данных |
| тесты | ✅ | `tests/conftest.py`: дефолт «все гейты открыты» теперь сеет `last_http_confirmed_price=ORACLE_PRICE` (доктрина 2.2); `test_http_confirmed_zero_passes` → `test_http_confirmed_zero_blocks` (инверсия — суть фикса); +12 новых тестов: `TestSweeperConfirmed` (5), `TestSweeperBypass` (5: обход unconfirmed/ws_lead/oracle_above_liq, НЕ-обход Gate 9, контроль не-sweeper), `TestPreEventBackoffThreshold` (2) |

Ключевая связка соблюдена: 2.2 ужесточил «не стрелять без подтверждения», 2.1 одновременно дал путь стрелять по подтверждённым — $115k не переезжают из «ревертов» в «гейты заблокировали».

⚠ Деплой pending (вместе с Фазой 1). Перед деплоем: пополнить оператора `0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019` (0.00069 ETH) и не деплоить в волатильность (фикс 1.9).

| # | Фикс | Где | Эффект | Усилие |
|---|---|---|---|---|
| 2.1 | **Slow-sweeper**: on-chain HF<1 подтверждён (getUserAccountData / attack_refresh) + возраст ≥2 блока → fire в обход ws_lead/oracle_fresh/unconfirmed/per-asset oracle gate. Отдельный путь в gate chain с флагом `onchain_hf_confirmed` | `sniper_gates.py` (новый bypass), `sniper_loop.py`, `attack_window_refresh_worker.py` (прокидывать on-chain HF в Position) | **~$133k** категории «гейты блокировали» + решает слепоту LST-фидов (rETH 4.5 мин hf<1 без выстрела). 73% рынка берётся на Δ≥6 | M |
| 2.2 | **Premature-fire**: вне Phase 0 не стрелять по WS/CEX-wake без HTTP/receipt-подтверждения oracle (receipt p50 616ms — Canary E) | `sniper_gates.py` (gates 12/12b для unconfirmed), `sniper_oracle.py` | Убирает 187 ревертов inclusion<0 (медиана −403ms) — главный пожиратель попыток и источник самобанов | M |
| 2.3 | **NOT_LIQ_BLOCK**: реверт not_liquidatable при подтверждённом on-chain HF<1 → немедленная перепроверка + повторный выстрел, а не бан 60s–6h | `execution_state.py:97-107`, `receipt_collector.py` | Кейс 0xD9CA02f2 ($10.4k конкуренту через 17 блоков без борьбы) не повторяется | S |
| 2.4 | **PRE_EVENT_BACKOFF**: порог 1→3 ранних реверта, per-borrower вместо per-path | `sniper_gates.py` (_is_pre_event_disabled) | Лучший путь (6.7% hit rate, 2 из 5 успехов) не выключается после первого промаха | XS |
| 2.5 | **Kill switch per-категория**: not_liquidatable competitor/landing-too-early не кормит глобальный счётчик; на каскаде (cascade_p>0.7) порог выше | `core/kill_switch.py:67-85` | Бот не «темнеет» на 5–45 мин в самый прибыльный момент | S |
| 2.6 | **Real-time инвалидация чужих ликвидаций**: debt_burn_scanner (WSS) → сразу `set_cooldown(borrower, 30s)` + пометка pending-verify; LiquidationCall с 30s-poll на WSS subscribe | `debt_burn_scanner.py:250`, `aave_state_listener.py:178` | Закрывает 30-секундное окно «выстрелов в труп» (C6) — второй источник not_liquidatable | S |

**Итог Фазы 2: revert rate с ~95% → ожидаемо <20%; появляется режим добивания.**

## Фаза 3 — P1: watchlist успевает за обвалом (~$90–138k) — ✅ ВЫПОЛНЕНА 2026-06-10 (деплой pending)

### Результаты предкодового изучения кода (расхождения аудита с фактом)

| Что предполагал аудит | Что показал код | Влияние на фикс |
|---|---|---|
| 3.1: «все позиции этого collateral с HF<1.3 из БД» | Сырого HF<1.3-скана больше нет: admission-выборка проекционная (`db.get_admission_candidates_by_collateral`, HF_proj = last_hf × current/last_coll_price < 1.32) — выборка сама масштабируется с величиной движения. Узкое место — не выборка, а доставка: borrowers_queue → hf_batch_worker (20/aggregate3, общий cold-slot 2-3 req/s, конкуренция с deep scan) | Фикс = обход доставки: та же проекционная выборка (limit 400→2000) + прямой Multicall3 по 50 (паттерн near_cascade_monitor) + прямой add_position → positions_queue |
| 3.1: «триггер flash ≥1.5% уже есть» | Есть (`_NEAR_SCAN_DROP=0.015`, single-update), но он per-tick, а не per-minute; cooldown 180s; LST не получают собственных PRICE_UPDATE (Option B inline в WETH-ветке) | Триггер сделан отдельным: скользящее 60s-окно, −2% от пика минуты (`CRASH_DROP_PCT_PER_MIN`), cooldown 60s; LST учитываются в WETH-ветке. Существующий near-scan не тронут — остаётся путём для <2%/мин |
| 3.2: «бот с пустым watchlist после рестарта» | Watchlist НЕ пустой — warm start восстанавливает из БД (HF<1.50, 168h). Реальная проблема: `bootstrap_watchlist()` queue'ил всех HOT в случайном set-порядке, и ПОСЛЕ bulk-волн proximity (HF<1.10) и debt-side (HF<1.40) — критичные HF<1.05 могли ждать breakdown минуты | Фикс = сортировка по HF-оценке ASC + bootstrap_watchlist первым в порядке вызовов (внутри HOT очередь FIFO) + DB-добор last_hf<1.05 вне watchlist |

### Статус реализации (2026-06-10, тесты: 103 passed; 2 падения TestHappyPath — pre-existing на master)

| Фикс | Статус | Где реализовано |
|---|---|---|
| 3.1 | ✅ | Новый `workers/crash_promotion_worker.py`: `record_price()` (in-memory 60s-окно, зовётся из hf_worker на каждом PRICE_UPDATE + в inline-LST ветке WETH; без RPC/DB в hot path) → триггер при падении ≥`CRASH_DROP_PCT_PER_MIN=2%` от пика минуты (cooldown 60s/asset) → воркер-тред: `get_admission_candidates_by_collateral(limit=CRASH_PROMOTION_LIMIT=2000)` → фильтр уже-watchlisted → Multicall3 по 50 (AaveHFFetcher, cold pool c 429-ротацией) → HF<`HF_WATCHLIST_THRESHOLD` → `add_position("PENDING")` + positions_queue (HOT при HF<1.10, иначе WARM), промоушен по мере готовности каждого батча (last_hf ASC — самые рисковые первыми). Конфиг: `CRASH_PROMOTION_ENABLED/CRASH_DROP_PCT_PER_MIN/CRASH_PROMOTION_COOL_SEC/CRASH_PROMOTION_LIMIT`. Воркер в main.py под supervisor-списком стандартных тредов |
| 3.2 | ✅ | `main.py bootstrap_watchlist()`: HF-оценка (spot/liq_price из warm-start снапшота, по минимуму между активами) → сортировка ASC → один HOT-queue (FIFO внутри HOT сохраняет порядок, критичные HF<1.05 в голове) + DB-добор `get_accrual_scan_candidates(0, 1.05, limit=500)` минус уже-watchlisted → borrowers_queue HOT. Порядок вызовов изменён: `bootstrap_watchlist()` теперь ПЕРЕД `bootstrap_proximity_scan()` и `bootstrap_debt_side_watchlist()` — его волна первой в positions_queue |

| # | Фикс | Где | Эффект | Усилие |
|---|---|---|---|---|
| 3.1 | **Crash-mode bulk promotion**: падение актива >2–3%/мин → все позиции этого collateral с HF<1.3 из БД промоутятся в watchlist напрямую, минуя hf_batch очередь (Multicall3 батчами; триггер flash ≥1.5% уже есть в hf_worker near-scan) | `hf_worker.py`, `position_refresh_worker` / новый путь | 514 ликвидаций ($90k) «в БД, не в watchlist» + 195 ($47k) опоздавших | M |
| 3.2 | **Bootstrap-приоритет после рестарта**: при старте сессии сначала промоутить HF<1.05 из БД, потом остальное (рестарт 05:21 + волны in_db_not_watchlisted 45–126/час) | `main.py` / bootstrap | Рестарт в каскад не оставляет бота с пустым watchlist | S |

## Фаза 4 — P2: точность параметров TX (превентивные + хвосты ревертов) — ✅ ВЫПОЛНЕНА 2026-06-10 (деплой pending)

### Результаты предкодового изучения кода (расхождения аудита с фактом)

| Что предполагал аудит | Что показал код | Влияние на фикс |
|---|---|---|
| 4.1: «GATTACA-floor только для TX, реально идущих в Kairos» | Broadcast уже сам решает: gattaca-путь включается при `GATTACA_ENABLED and profit >= GATTACA_MIN_PROFIT_USD` (`sniper_broadcast.py:427-430`) | Фикс = зеркало этого условия в precompute: profit < GATTACA_MIN → TX в Kairos не пойдёт → floor $0.5 |
| 4.2b: «emergency-fallback завышает liq_price» | Оба места (attack_refresh, breakdown `_try_direct_hf_update`) уже имеют консервативный fallback `oracle_p_confirmed / hf` СРАЗУ ПОСЛЕ подмены — удаление подмены не оставляет дыры, позиция падает на нижнюю грань (занижает → oracle gate блокирует, безопасно) | Подмена удалена без замены, fallback существующий |
| 4.3: «liquidation_index ранжирует подводных первыми» | Подтверждено: max-heap по liq_price DESC; плюс break-условие `price > liq*1.009 → break` в `_scan_loop` ЗАВЯЗАНО на DESC-порядок — с новым ранжированием невалидно | get_nearest получил опц. `ref_price`; break → continue; `_asset_has_corr` стал мёртвым кодом — удалён |
| 4.4: «передаётся CEX-прокси как on_chain_hf» | Подтверждено: hf в `_try_execute_aio` = `price/pos.liq_price` из scan_loop; комментарии FIX-G6-P1/G7-P1 утверждали обратное. После Фазы 2.1 у Position есть `onchain_hf/onchain_hf_at` — настоящий источник уже в кэше | Helper `_gate67_onchain_hf`: pos.onchain_hf (≤15s) → borderline-кэш (TTL 5s) → None + фоновый getUserAccountData при hf∈0.95±0.02 |
| 4.5: «проверяется только coll-нога» | Подтверждено: BUG-WETH-REVERSE фикс (`_ws_lead_coll` при oracle_confirmed) есть, debt-нога не проверяется; `_ws_lead_debt` уже вычислен строкой выше | Зеркальный гейт `corr_debt_ws_unconfirmed` |
| 4.6: «ослабить порог или заменить пересчётом dtc» | dtc_wei токен-номинирован (цена сокращается — сам аудит, «Что НЕ подтвердилось») → от дрейфа стареют только profit/mp_wei; inline-recompute паттерн уже есть в Gate 6 | Выбран пересчёт: `_precompute_position` inline + сброс `debt_price_at_breakdown` на текущую цену; старый skip — fallback |
| 4.7: «убрать для reverse-пар» | Эффект-колонка аудита называет weETH/wstETH-сегмент — это cross-LST, не reverse. У обоих классов debt-нога = LST и USD-логика невалидна (`debt_side_utils`: «anchor = debt_symbol = the LST») | Guard оставлен только для forward-пар (`debt_symbol in ("WETH","WBTC")`) — покрывает и reverse, и cross-LST |

### Статус реализации (2026-06-10, тесты: 110 passed, 9 новых/переписанных; 2 падения TestHappyPath — pre-existing на master)

| Фикс | Статус | Где реализовано |
|---|---|---|
| 4.1 | ✅ | `position_breakdown_worker.py`: `_mp_floor = max(GATTACA_MIN if _goes_gattaca else 0.5, profit×0.10)`, где `_goes_gattaca = GATTACA_ENABLED and profit ≥ GATTACA_MIN_PROFIT_USD` (зеркало `sniper_broadcast._include_gattaca`). Микро-ликвидации $0.1–3 больше не получают on-chain минимум ≥$1–3 → нет детерминированного «FL: profit insufficient» |
| 4.2a | ✅ | `aave_positions_fetcher.py`: `_CO_MOVING_FAMILIES` (ETH = WETH+`LST_COLLATERAL_SYMBOLS`, BTC = WBTC+tBTC); знаменатель liq_price = Σ co-moving tokens_i×(P_i/P_best)×eff_lt вместо только best-leg. Per-leg E-Mode LT Aave не отдаёт — используется портфельный acc[3] (для портфеля одного семейства ≈ per-asset E-Mode LT). Single-collateral путь не изменился |
| 4.2b | ✅ | `attack_window_refresh_worker.py` + `position_breakdown_worker.py` (`_try_direct_hf_update`): удалена подмена `collateral_amount = total_coll/oracle_p` (BUG-89-D патч) — при denom≤0 работает существующий консервативный fallback `oracle/hf` |
| 4.3 | ✅ | `liquidation_index.get_nearest(..., ref_price=)`: urgency = `(zombie(ratio<0.97), abs(ratio−0.999))`; потребители: `sniper_loop._scan_loop` (break→continue, `_asset_has_corr` удалён), `sniper_oracle` phase1/sentinel/no_agg (×3); `attack_window_refresh_worker._get_candidates`: normal-бакет тем же ключом (stale-prio бакет BUG-STALE-CAP не тронут). hf_worker (без ref_price) — прежний DESC |
| 4.4 | ✅ | `sniper_gates.py`: `_gate67_onchain_hf()` — pos.onchain_hf (свежесть ≤ SWEEPER_HF_MAX_AGE_SEC) → `_borderline_hf_cache` (TTL 5s) → None + `_submit_borderline_check_aio` при hf∈CLOSE_FACTOR_HF_THRESHOLD±0.02; Gate 6 (`_g6_precompute`) и Gate 7 (`_otf`) больше не передают CEX-прокси. Тесты Gate6/7 P1 переписаны под новый контракт (5 шт) |
| 4.5 | ✅ | `sniper_gates.py` corr-ветка: новый гейт `corr_debt_ws_unconfirmed` — при `oracle_confirmed` debt-нога с `ws_lead > 0` блокирует (зеркало `corr_coll_ws_unconfirmed`) |
| 4.6 | ✅ | `sniper_gates.py` Gate 13: drift>0.1% → inline `_precompute_position` (паттерн Gate 6, с `_gate67_onchain_hf`) + сброс `pos.debt_price_at_breakdown = _curr_debt_p`; skip `debt_oracle_stale_liq`+requeue остался fallback'ом при неудаче пересчёта |
| 4.7 | ✅ | `sniper_gates.py`: `corr_usd_safety_guard` (1.0005) применяется только при `debt_symbol in ("WETH","WBTC")` (forward-пары); reverse и cross-LST — ratio-driven, идут мимо |
| тесты | ✅ | `tests/test_liquidation_index_ranking.py` (6 новых: DESC fallback, boundary-first/zombie-tail, limit, ratio>1, liq=0); `tests/test_sniper_gates_aio.py`: 4 теста FIX-G6-P1/G7-P1 (фиксировали C10-поведение) → 5 тестов FIX-4.4 |

⚠ Деплой pending (вместе с Фазами 1–3). Перед деплоем: пополнить оператора `0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019` и не деплоить в волатильность (фикс 1.9).

| # | Фикс | Где | Эффект | Усилие |
|---|---|---|---|---|
| 4.1 | **mp_wei floor**: `max($0.5, profit×0.10)` для non-Gattaca; GATTACA-floor только для TX, реально идущих в Kairos | `position_breakdown_worker.py:424` | Убирает детерминированный «FL: profit insufficient» на микро-ликвидациях (латентный C5) | XS |
| 4.2 | **liq_price multi-collateral**: per-asset разложение (уже фетчится в breakdown) вместо портфельного LT; убрать подмену «весь портфель = один актив» в emergency-fallback | `aave_positions_fetcher.py:251`, `attack_window_refresh_worker.py:426`, `position_breakdown_worker.py:686` | Меньше и пропусков (liq_price занижен → Gate 12 блок), и преждевременных выстрелов (fallback завышает) на LST-портфелях (C9) | M |
| 4.3 | **attack_refresh + candidate sort**: urgency = `abs(ratio−0.999)`, зомби ratio<0.97 в хвост; то же для `liquidation_index.get_nearest` и кандидатов scan_loop | `attack_window_refresh_worker.py:323`, `liquidation_index.py:33`, `sniper_loop.py:374` | Boundary-позиции получают свежий liq_price и слот; лимит перестаёт быть «3 TX из 10 худших» (C8) | S |
| 4.4 | **Gate 6/7**: не передавать CEX-прокси как `on_chain_hf`; у границы 0.95 — быстрый getUserAccountData (borderline-кэш есть) | `sniper_gates.py:663,723` | Убирает MustNotLeaveDust из-за неверного close factor (C10) | S |
| 4.5 | **Corr-пары: подтверждение обеих ног** при oracle_confirmed (зеркало BUG-WETH-REVERSE для debt-ноги) | `sniper_gates.py:1033` | Остаточные inclusion<0 на forward LST-парах (R3) | S |
| 4.6 | **Gate 13** (0.1% debt drift): для WETH-debt на каскаде — ослабить порог или заменить блок пересчётом dtc | `sniper_gates.py:1143` | Пары с WETH-долгом перестают жить в вечном requeue-цикле на проливе | S |
| 4.7 | **corr_usd_safety_guard 1.0005** — пересмотреть/убрать для reverse-пар (USD-логика признана невалидной для ratio-пар, 709 блоков за сутки) | `sniper_gates.py:961` | Меньше ложных блоков weETH/wstETH-сегмента | XS |

## Фаза 5 — P3: расширения и гигиена — ✅ ВЫПОЛНЕНА 2026-06-10 (деплой pending)

### Результаты предкодового изучения кода (расхождения аудита с фактом)

| Что предполагал аудит | Что показал код | Влияние на фикс |
|---|---|---|
| 5.1: «свопа не требуется — самое дешёвое расширение» | **Контракт v19 свопает безусловно** — ни в одном handler'е (liquidate / liquidateBalancerDebt / liquidateMany* / aToken-варианты) нет ветки «пустой swapPath»; UniV3-пула token/token не существует. Плюс HF same-asset пары **price-инвариантен** (обе ноги — один актив) → вся ценовая машинерия (liq_price формула, oracle-гейты, CEX-триггеры) невалидна — ровно причина старого skip в breakdown | Решение в рамках задеплоенного контракта: (а) **round-trip своп** coll→X→coll через MULTI_HOP_PATHS (цена ≈ 2×fee: WETH 0.1%, стейблы 0.02% ≪ бонус ~5%); (б) fire **только sweeper-путём** FIX-2.1 (подтверждённый on-chain HF<1) — новый гейт `same_asset_needs_onchain`; liq_price = P/hf (снэпшот для индексов/Gate 9, не триггер) |
| 5.2: «partial на $400k прошёл бы» (фича отсутствует) | **Partial-логика в simulate_profit уже была** (с до-v3 времён) и для кита НЕ сработала: weETH → LST-ветка; при пустых Camelot/Fluid кэшах `_max_partial_coll_usd = (0+0)×0.98 = 0` → partial-блок пропущен → SKIP. Поздний BUG-4 UniV3-fallback дал depth **без corr-множителя**: $473k×0.5×0.2 = $47k (в 20× меньше реальной ёмкости пега; GATE 2 / fire_swap_capacity_usd для того же сценария множитель применяет). Бонус: partial из UniV3-fallback падал в venue="split" с camelot_max=0 (невалидная calldata) и считал Camelot-fee 0.05% вместо UniV3; decision_worker не передавал `estimated_hf` → дефолт 1.0 разрешал partial при HF<0.95 (Aave V3.3: обязательная 100% → revert) | Фикс = 4 точечных правки в simulate_profit + fallback `estimated_hf → health_factor` |
| 5.3: строки 1298 / 223 / 906 | Код жив, строки сместились после Фаз 1–4: 1435 / 265 / 975. no-op dedup подтверждён (`a in seen - {a}` всегда False — дубликаты не выкидывались вовсе) | DAI decimals — из `DEBT_TOKENS` по адресу (точнее эвристики); dedup → `dict.fromkeys`; мёртвое условие удалено |
| 5.4: «вернуть corr-пары в batch с Gate 11 per-member» | Single-path Gate 11 — это 6 проверок (ratio_hf, borderline-band с async getUserAccountData, HTTP-confirm обеих ног, ws_lead обеих ног, on-chain ratio guard, corr_usd_safety_guard forward-only после FIX-4.7). У batch нет async-borderline и pre-event исключений | Per-member предикат `_batch_corr_member_ok` (5 проверок; borderline-band члены дропаются в single-fire) + leg-confirm обеих ног (ws_lead≤0) на входе в batch — у batch нет исключений доктрины FIX-2.2 |

### Статус реализации (2026-06-10, тесты: 131 passed, 21 новый; 2 падения TestHappyPath — pre-existing на master, проверено git stash)

| Фикс | Статус | Где реализовано |
|---|---|---|
| 5.1 | ✅ | `config.py`: `SAME_ASSET_PAIRS_ENABLED/SAME_ASSET_SYMBOLS={WETH,USDT,USDC}/SAME_ASSET_INTERMEDIATE_SYMBOL/is_same_asset_pair()` + MULTI_HOP_PATHS round-trip (WETH→USDC(500)→WETH, USDT→USDC(100)→USDT, USDC→USDT(100)→USDC — select_best_route Route A кодирует путь автоматически) + `USDT_ADDRESS`. `aave_positions_fetcher`: same-asset fallback-пара получает `liq_price = P_conf/hf` вместо невалидной формулы. `position_breakdown_worker`: skip снят для поддерживаемых пар (создание Position + precompute); `_try_direct_hf_update` и `attack_window_refresh_worker`: same-asset → сразу oracle/hf. `sniper_gates._try_execute_aio`: гейт `same_asset_needs_onchain` (fire только при `_sweep_ok`, + add_target ttl=30 — attack_refresh подсеет onchain_hf). `sniper_loop`: same-asset исключён из ценового candidate-пути и из targets-пути без sweep. `profit_simulator`: depth-чек первой ноги по intermediate-пулу (WETH/USDC $80M), а не по несуществующему coll/coll. decision_worker: skip остаётся (ценовой путь невалиден). Batch: same-asset запрещён (см. 5.4) |
| 5.2 | ✅ | `profit_simulator`: (а) UniV3-fallback LST-ветки получил corr depth-множитель (weETH/WETH ×20 → depth $946k вместо $47k — зеркало fire_swap_capacity_usd); (б) `_partial_univ3` маркер: venue="uniswap" (был "split" с camelot=0) и UniV3-fee в `_p_swap` (был Camelot 0.05%); (в) `_est_hf = estimated_hf or health_factor or 1.0` — decision_worker передаёт только health_factor, partial при HF<0.95 теперь блокируется и из decision-пути |
| 5.3 | ✅ | `sniper_gates.py:1435` → decimals из `config.DEBT_TOKENS[pos.debt_asset]` (DAI=18, dtc_usd в forensics/TG больше не завышен в 1e12); `sniper_loop.py` → `dict.fromkeys` dedup; мёртвое `not _pre_event_fire` удалено |
| 5.4 | ✅ | `sniper_gates._try_execute_batch_aio`: FIX-1.1 `return False` заменён на (а) входное условие — обе ноги HTTP-confirmed (`ws_lead<=0` coll И debt; у batch нет pre-event/sweeper исключений доктрины, corr_ws_prefire_block + BUG-WETH-REVERSE parity); (б) B-5 для corr — `_batch_corr_member_ok()` per-member: corr_ratio_liq>0, oracle ratio_hf < HF_EXECUTION_THRESHOLD, вне borderline-band (≥CORR_BORDERLINE_RATIO_MIN → дроп в single-fire), HTTP-confirmed ratio обеих ног < threshold, on-chain ratio guard (stEthPerToken), corr_usd_safety_guard 1.0005 только forward (FIX-4.7). Не-corr batch — прежний USD B-5 |
| тесты | ✅ | `tests/test_phase5_fixes.py` (21): TestSameAssetGate (3: блок без on-chain HF, fire со sweeper, не-same-asset не затронут), TestSameAssetRouting (4: MULTI_HOP конфиг, 66-байтный round-trip путь, helper, simulate не-shallow), TestPartialLiquidationWhale (3: кит берёт partial venue=uniswap dtc<$1M, HF<0.95 блок, health_factor fallback), TestBatchCorrMemberOk (7), TestBatchCorrLegConfirmation (4: ws-ahead coll/debt/unknown блокируют batch, same-asset batch блокирован). `test_sniper_gates.py` TestGate8: хелпер `_run_weth_debt` переведён с WETH/WETH (теперь реальная same-asset пара, блокируется до Gate 8) на WETH/ARB |

⚠ Деплой pending (вместе с Фазами 1–4). Перед деплоем: пополнить оператора `0x8cB24baBFD6A9dcfc8e1ef8Bd7AC89864E4f9019` и не деплоить в волатильность (фикс 1.9).

| # | Фикс | Эффект | Усилие |
|---|---|---|---|
| 5.1 | Same-asset пары (WETH/WETH, USDT/USDT, USDC/USDC) — ликвидация без свопа | $7.5k/144h, минимальный код | S |
| 5.2 | Partial liquidation для китов при pool_too_shallow (кит $40k блокировался при trade $1.07M vs TVL $473k — partial на $400k прошёл бы) | Разблокирует крупнейшие позиции | M |
| 5.3 | Гигиена: DAI decimals в forensics (`sniper_gates.py:1298`), no-op dedup (`sniper_loop.py:223`), мёртвое условие (`sniper_gates.py:906`) | Чистота данных | XS |
| 5.4 | Batch corr-пары: полноценная Gate 11 ratio-логика per-member (возврат отключённого в 1.1) | Batch снова покрывает LST-сегмент | M |

**Сознательно НЕ делаем** (данные опровергают): Timeboost-биды ($9.4k рынка), LUSD swap fix ($449), снижение dust-порогов ($388).

## Сводная очерёдность

```
Фаза 0 (проверки)      → 1–2 часа
Фаза 1 (P0 ops+batch)  → 1 сессия, деплой сразу    ← горит: batch уже в проде
Фаза 2 (точность fire) → 1–2 сессии, ядро задачи   ← главный $-эффект
Фаза 3 (watchlist)     → 1 сессия
Фаза 4 (параметры)     → 1–2 сессии, можно по частям
Фаза 5 (расширения)    → по остаточному принципу
```

Ключевая зависимость: **2.1 и 2.2 делаются вместе** — ужесточая «не стрелять без подтверждения» (2.2), обязаны одновременно дать боту путь стрелять по подтверждённым (2.1), иначе $115k просто переместятся из «реверты» в «гейты заблокировали».
