# Аудит SENTINEL_LAG (2026-06-11): алерты — не про RPC. Корень — мусорные fallback-пендинги от чужих фидов

## Контекст

TG-пуши вида:

```
[OHIO] ⚠️ SENTINEL_LAG tBTC: 7226ms HTTP confirm (threshold 5000ms) via arbitrum.gateway.tenderly.co [logs_committed]
[OHIO] ⚠️ SENTINEL_LAG ARB: 6605ms HTTP confirm (threshold 5000ms) via arbitrum.gateway.tenderly.co [logs_committed]
[OHIO] ⚠️ SENTINEL_LAG tBTC: 5659ms HTTP confirm (threshold 5000ms) via arbitrum.gateway.tenderly.co [logs_committed]
```

Предыстория фиксов: FIX-READ-RPC-ROTATE, FIX-READ-W3-SHARED, FIX-SENTINEL-RECEIPT,
FIX-SENTINEL-LAG-THR (порог 3000→5000ms) — все 2026-06-10, коммиты `5bb2b7dd`,
`17cf6007`, `3ebcd35d`, `91092b44`. Порог подняли — алерты продолжились.

## TL;DR

Все три алерта найдены в логах сервера (14:48:45, 14:54:54, 15:00:32 UTC) и разобраны
поминутно. **Ни один не является деградацией RPC.**

Механика: чужой Chainlink-фид шлёт transmit через **shared forwarder** → наш
fallback-маппинг forwarder→symbol помечает `oracle_pending` для **неправильного актива**
(`0x9cd5b3e077…→tBTC`, хотя через него же идут апдейты ARB) → спавнится sentinel без
keeper hash → поллит getLogs впустую, пока через 5–8s случайно не приедет **настоящий**
раунд этого актива → `lag` от старта sentinel = 5–8s → алерт. Tenderly в тексте —
потому что Lava и arb1 к тому моменту выбиты в 120s cooldown этим же мусорным трафиком.

## Цифры за 24h (2026-06-10/11, журнал radar)

| Метрика | Значение |
|---|---|
| oracle pending (forwarder fallback-symbol) | **6189** (72% всех forwarder TX) |
| oracle pending (forwarder decoded) | 2374 (×3 дублей = ~790 реальных событий) |
| sentinel_timeout (8s бесполезного полла) | **1464** |
| Спавны sentinel: receipt=N / receipt=Y | 1438 / 486 |
| sentinel_confirmed: logs_committed / receipt | 230 / 371 |
| Lava помечена slow (cooldown 120s) | ~96 раз |
| arb1 помечена slow/429 | ~30 раз |
| Fallback-пендинги по активам | tBTC 1906, ARB 1037, weETH 663, GMX 639, WETH 593, LINK 581, AAVE 455, wstETH 263, WBTC 51 |

CPU при этом не перегружен (LA 0.57–0.74 на 2 vCPU) — но в бурстах фида GIL-спайки
дают wall-time 1–4.6s на await, что ложно помечает провайдеров slow.

## Подтверждение на конкретном алерте (tBTC 7226ms, 14:48:45 UTC)

```
14:48:38  [FEED] oracle pending (forwarder fallback-symbol, ttl=8s): 0x9cd5b3e077… → tBTC   ← чужой фид, ложный пендинг, спавн sentinel без hash
…серия таких же ложных пендингов, sentinel already running…
14:48:45  [FEED] oracle calldata-update: tBTC=$62848.1917 (0x402a0a65ff…)                   ← НАСТОЯЩИЙ tBTC TX (декодирован, hash есть)
14:48:45  sentinel_confirmed[logs_committed] tBTC lag=7226ms                                ← безхэшевый sentinel подтвердил через миллисекунды после реального TX
```

Подтверждение пришло почти мгновенно после реального keeper TX — RPC отработал нормально.
7226ms — это время от ложного пендинга до реального раунда. Метрика измеряет не то.

Эмпирика «shared forwarder ⇒ карта врёт»: `0x9cd5b3e077→tBTC` несёт ARB,
`0x402a0a65ff→LINK` несёт tBTC, `0x9aa888f5ac→GMX` несёт WETH.

## Findings (по убыванию важности)

### P0-1. Sentinel-дедуп блокирует апгрейд на receipt-путь
`workers/sniper_oracle.py:790-812`. Пока живёт мусорный sentinel без hash (8s), приходит
настоящий keeper TX с hash → fast lane видит `sentinel already running` и **не передаёт
hash** работающему sentinel. Реальный раунд подтверждается через getLogs `toBlock=curr-4`
(+~1s) вместо receipt (Canary E: p50 616ms). Преимущество receipt-пути теряется ровно
когда фид активен (= когда происходят проливы). Нарушение принципа «стрелять первыми».

**Фикс:** sentinel в каждой итерации перечитывает `get_oracle_pending_keeper_hash(asset)`
— появился hash → переключиться на receipt-путь (и пул arb1-first).

### P0-2. Receipt-путь не ротирует RPC на ошибках
`_poll_receipt_for_oracle` (`workers/sniper_oracle.py:276-278`) глотает **все** исключения
как «TX ещё не в чейне» (`committed=None`). 429 от arb1 (пул receipt-пути arb1-first,
429 в логах зафиксированы) неотличим от `TransactionNotFound` → корутина до 8s долбит
мёртвый URL каждые 15ms, усугубляя 429, и никогда не ротирует. Касается и
`_oracle_poll_and_fire` — **горячего пути выстрела**. В getLogs-пути ошибка пробрасывается
и ротирует (`raise_on_error=True`), в receipt-пути — нет. Отсюда аномальные
`[receipt]`-лаги 5574/5640ms.

**Фикс:** различать `TransactionNotFound` (нормальный полл) и транспортные ошибки
(429/timeout/connect) → на транспортных `_mark_read_url_slow` + rotate.

### P0-3. Мусорный трафик выбивает пул RPC и деградирует реальный hot path
1464 таймаут-sentinel × 8s × ~2 вызова/итерацию → arb1 ловит 429, Lava помечается slow →
оба в cooldown 120s → пул сваливается на Tenderly/Nodereal. Реальное событие в этот
момент подтверждается через медленных провайдеров. Лечится P1-4 (источник трафика)
+ P0-2 (ротация).

### P1-4. Fallback-symbol пендинг как класс почти всегда вреден
`services/sequencer_feed.py:587-612`. Задуман для «config-digest rotation gap», но
эмпирически 72% — чужие фиды через shared forwarders; карта non-authoritative по
собственному комментарию. При decode fail уже вызывается `_schedule_oracle_force_fetch()`.

**Фикс (минимальный):** fallback-пендинг оставить (дешёвый PRE_EVENT-сигнал для gate'ов),
но **не спавнить sentinel** для пендингов с fallback-источником — флаг источника в
`set_oracle_pending`. Радикальный вариант (не сейчас): убрать fallback-пендинг, ротацию
digest'ов лечить авто-рефрешем `latestConfigDetails()` при росте `calldata_decode_fail`.

### P1-5. Каждое сообщение фида обрабатывается ТРИ раза
`main.py:497-498` запускает sync FEED-A и FEED-B, плюс `workers/sniper_loop.py:698`
запускает третий async `sequencer_feed_loop` — все трое зовут общий `_process_message`.
В логах каждая строка `[FEED]` идёт ×3: тройной keccak/RLP/ABI-decode на каждый TX
секвенсора, тройные `set_oracle_pending`/notify. На 2 vCPU — прямой вклад в GIL-спайки,
ложно помечающие Lava slow. Дедуп задуман на «dual-connection ~10ms», третье соединение
в модель не вписано.

**Фикс:** ранний дедуп по keccak(raw_tx) в `_process_message` (TTL-кэш последних хэшей)
— устойчиво к любому числу соединений.

### P1-6. Метрика SENTINEL_LAG семантически сломана — порогами не лечится
Лаг считается от спавна sentinel (`t_start`), куда входит неограниченное ожидание
реального раунда (при ложном пендинге) и, для persist-раундов, весь межраундовый
интервал (`t_start` сбрасывается, `workers/sniper_oracle.py:637`): любой следующий раунд
через 5–8s даёт алерт при здоровой системе (WETH 4462/4796/5781ms — это оно).
Подъём порога 3000→5000 лишь срезал хвост шума.

**Фикс:** алертить по `_call_ms` конкретных RPC-вызовов (это и есть деградация RPC);
confirm-lag репортить отдельно с источником пендинга (decoded/fallback/persist);
persist-confirm'ы не алертить вовсе.

### P2-7. Гонка: hash пишется после wake
`services/sequencer_feed.py:548-551` и `568-571`: `_notify_oracle_event()` будит fast
lane **до** `_set_keeper_hash()` → fast lane может прочитать `hash=None` и запустить
медленный путь. **Фикс:** перестановка строк (hash до notify).

### P2-8. `_poll_receipt_for_oracle` не проверяет `receipt.status`
Ревертнутый transmit конкурента (stale report) → receipt без логов → `committed=False`
→ fallback на getLogs. Работает, но неотличимо от «decode issue» в диагностике.
**Фикс:** различать в лог-выводе.

## Влияние на основной принцип

Ликвидации сейчас **не пропускаются** — `oracle_logs_loop` (250ms) и candidates-путь
(`_oracle_poll_and_fire`) работают независимо от sentinel. Но скорость и точность
страдают: P0-1/P0-2 замедляют подтверждение oracle именно в активные моменты рынка,
P0-3 деградирует RPC-пул к моменту реального события. Алерты кричат не о том.

## Порядок фиксов

P0-2 → P0-1 → P1-4 → P2-7 → P1-5 → P1-6 → P2-8 (P0-3 закрывается через P1-4 + P0-2).

## Статус (все фиксы реализованы 2026-06-11)

- [x] P0-2 ротация receipt-пути на ошибках — `_poll_receipt_for_oracle` пробрасывает
      транспортные ошибки (TransactionNotFound = полл дальше); оба call site
      (`poll_and_fire`, sentinel) ловят → `_mark_read_url_slow` + rotate
- [x] P0-1 апгрейд бегущего sentinel на receipt при появлении hash —
      перечитывание `get_oracle_pending_keeper_hash` каждую итерацию,
      `_tried_hashes` против повторного апгрейда на исчерпанный hash,
      лог `sentinel_upgrade`
- [x] P1-4 не спавнить sentinel от fallback-пендинга —
      `set_oracle_pending(..., fallback=True)` + `is_oracle_pending_fallback()`;
      fast lane скипает спавн (лог `fallback pending, sentinel skipped`)
- [x] P2-7 hash до notify — перестановка в обоих путях sequencer_feed
- [x] P1-5 дедуп сообщений фида — `_is_duplicate_feed_msg` по sequenceNumber
      (fallback siphash l2Msg-строки) ДО base64-декода; TTL 30s, cap 4096
- [x] P1-6 переделка метрики — persist-confirm'ы не алертятся;
      новый алерт `READ_POOL_DEGRADED` (≤1 URL пула доступно) в `_mark_read_url_slow`
- [x] P2-8 receipt.status=0 → отдельный лог «reverted transmit» + committed=False

Тесты: `tests/test_sentinel_lag_fixes.py` — 13 passed; полная сьюта 157 passed
(2 падения TestHappyPath — pre-existing на master, подтверждено на чистом HEAD).

## Ожидаемый эффект (проверить по логам через сутки)

1. `sentinel_timeout` падает с ~1464/сутки до единиц.
2. `read-rpc slow` марки Lava/arb1 резко падают → пул не дренируется до Tenderly.
3. `sentinel_confirmed[receipt]` доля растёт (апгрейд + отсутствие dedup-блока).
4. SENTINEL_LAG пуши исчезают как класс; вместо них (если что) — READ_POOL_DEGRADED.
5. В логах появляются `sentinel_upgrade` и `fallback pending, sentinel skipped`.
