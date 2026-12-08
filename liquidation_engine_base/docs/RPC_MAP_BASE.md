# RPC Map — Liquidation Engine Base (le-base)

> ⚠ **11.10.2026: карта на 27.09 — отстала.** После неё — программа BR (04–08.10): `MORPHO_CONFIRM_PRECONF=0` и новые
> `RPC_URLS` (BR2a), пул секвенсера и порядок отправки (BR17), платный Ankr во второй волне (BR17e). Актуально —
> [`../../liquidation_engine_v4/docs/2026-10-08_RPC_REVISION_BOTH_ENGINES.md`](../../liquidation_engine_v4/docs/2026-10-08_RPC_REVISION_BOTH_ENGINES.md) и `.claude/VIRGINIA.md`.

> **Актуально на 2026-09-27** — по итогам RPC-ревизии R1–R7 (`2026-09-27_RPC_REVISION.md`).
> Порядки ниже сняты **из кода** (импорт модулей, после карантина `config._DEAD_RPC_HOSTS`),
> а не переписаны по памяти. Хост — Lightsail `le-base` (us-east-1c; с 24.10 — `le-base-44` `large_3_0`, тот же IP 100.60.101.139). Код R1–R7 на хосте
> появится с общим деплоем; до него на проде работает `c142e306` (старые порядки — «История» ниже).
> 🔴 **Alchemy не используем** (решение 27.09): хост в карантине, `RPC_RECEIPT`/`WS_ORACLE`/
> `RPC_FLASHBLOCKS_PRECONF_WS` пусты даже при старом `.env`.

---

## 0. Быстрый справочник — роль → RPC (27.09)

Имена: `base.org` = mainnet.base.org, `preconf` = mainnet-preconf.base.org, `dRPC` =
base.drpc.org (без ключа), `dRPC-key` = lb.drpc.live.

```
РОЛЬ / КОМПОНЕНТ                 ПОРЯДОК                                               ПОЧЕМУ ТАК
─────────────────────────────────────────────────────────────────────────────────────────────────────
HOT  oracle_logs_loop 4 Гц       blastapi → Chainstack → publicnode → Tenderly →        soak 4 Гц×10 мин: blastapi/Chainstack
     (sniper_oracle)              dRPC-key → Infura; возврат к [0] раз в 60 с;           чисто; publicnode 429 на 170 с (R2)
                                  кулдаун 900/60/15 с по классу отказа
HOT  oracle_tx_worker 4 Гц       тот же порядок и ОБЩИЕ кулдауны, что у oracle-лупа;     R8: был на общем logs-пуле
     (blockNumber + getLogs       возврат к [0] раз в 60 с                              (Tenderly → по score base.org)
     на новый блок)
HOT  sentinel / poll_fire 15 мс  Chainstack, дальше oracle-пул                          p50 8 мс под нагрузкой; редкий (R2)
HOT  preconf-фид (getLogs        preconf → Chainstack → blastapi                        оба отдают настоящий флешблок;
     pending, flashblocks_feed)                                                         publicnode — timeout 20/20 (R2)
HOT  confirm (morpho_gate,       preconf@pending → base.org@pending →                    ⚠️ не тронут: eth_call@pending
     eth_call)                    publicnode@pending → Chainstack → publicnode →         не проверен (открыто, §0.2)
                                  blastapi → base.org → Tenderly → dRPC
HOT  morpho_attack (8 с)         Chainstack → publicnode → dRPC-key → GetBlock          --heavy 15/15 (R1)
HOT  receipt / RBF nonce         Chainstack → publicnode → blastapi → base.org →        R4: Alchemy убран; RBF — 2 попытки
                                  Tenderly
WS   price_feed / morpho_ws /    Chainstack → dRPC → Zan (общий кулдаун,                R4: Alchemy убран; гейт по пулу
     svr newHeads(свой список)    services/ws_endpoint_pool)
SVR  svr_apply_scheduler HTTP    blastapi → publicnode → Tenderly → base.org;           совместно с лупом 3194/3194 (R6)
     (+ newHeads getAssetPrice)   возврат к [0] раз в 60 с
COLD rpc_protocol_pool (Morpho)  publicnode → Chainstack → dRPC-key → blastapi |        --heavy 15/15 (R5); раскладка
                                  Infura → Tenderly → GetBlock → base.org → dRPC → Zan   round-robin по первым 4 живым
COLD spot (DEX-спот, LST ratio)  publicnode → Tenderly → blastapi → dRPC → base.org     R6: ratio-воркер сюда с RPC_NATIVE
COLD rpc_cold_pool (всегда с [0]) publicnode → blastapi → Tenderly → dRPC-key →          R8: base.org был [1] — весь
                                  Chainstack → dRPC → GetBlock → Infura → Zan → base.org  трафик пула шёл в лимит preconf
COLD rpc_logs_pool (по score;    publicnode → Tenderly → Infura → GetBlock → Zan         R8: без base.org/dRPC; только
     morpho_discovery и др.)                                                            редкие вызовы с широкими окнами
WARM position_breakdown          blastapi → dRPC → Tenderly → base.org → publicnode →   не трогали
                                  GetBlock → Chainstack
WARM RPC_WARM                    Tenderly
BROADCAST race (параллельно)     base.org, Tenderly, dRPC, publicnode, blastapi,        порядок инертен (FIRST_COMPLETED);
                                  Chainstack | фолбэк: dRPC-key, GetBlock, Infura, Zan   мёртвые выпали по R3
```

### 0.1 Живость провайдеров (`rpc_probe_prod.py` с прода, 27.09 11:00 UTC)

| провайдер | ключ | состояние | заметка |
|---|---|---|---|
| blastapi | нет | ✅ | getLogs ≤10 блоков; 4 Гц держит (с SVR вместе) |
| Chainstack | да | ✅ | getLogs ≤~50 блоков (архив закрыт планом); **квоту проверить** — на нём сходятся attack/sentinel/preconf-фолбэк/WS/confirm/пул |
| publicnode | нет | ✅, но | лучший одиночный; под 4 Гц — 429 и `range beyond head` (реплики); getLogs(pending) с фильтром — timeout |
| dRPC-key | да | ✅ | тяжёлые чтения 15/15; getLogs(pending) — 408 |
| Tenderly | нет | 🟡 | живой, 429 под общей нагрузкой |
| Infura | да (общий с v3 Ohio) | 🟡 | пачку держит 8/10; ключ общий — не нагружать |
| GetBlock | да | 🟡 | квота плавает (402 в 07:04 и 11:00, работал в 10:30) |
| base.org / preconf | нет | 🟡 | **общий лимит**: при нашем 4-Гц лупе на base.org preconf шёл в 429/-32016 |
| dRPC | нет | 🟡 | тяжёлые — 429 на первом вызове |
| Zan | да | 🟡 | живой, ~1 с на вызов — только хвост |
| Ankr, Thirdweb ×2, BlockPI, Tatum, Dwellir ×2, BlockReq, AllThatNode, Nodereal, 1rpc, Lava, Alchemy | — | ❌ | карантин `config._DEAD_RPC_HOSTS` / `_DEAD_RPC_URLS` (R3/R4); AllThatNode — квота, перемерить |

### 0.2 Открыто (не в R1–R7)

- **confirm-цепочка `morpho_gate`**: preconf-звенья на base.org и publicnode (`RPC_FLASHBLOCKS_PRECONF_URLS`).
  Её вызов — `eth_call@pending`; разовая проба дала у всех узлов неоднозначный номер блока.
  Нужна проверка семантики pending-eth_call, потом — развести так же, как фид (R2).
- ~~rpc_logs_pool / rpc_cold_pool на base.org~~ — исправлено в R8 (27.09): 4-Гц `oracle_tx_worker`
  выведен из logs-пула на порядок oracle-лупа, base.org убран из logs-пула и перенесён в хвост cold.
- **Квота Chainstack** — проверить в кабинете до ступеней `PROTOCOL_POOL_RPS` (R5).
- SVR applied-путь через AaveOracle для Morpho-фидов пуст по построению (ревизия §1.5) — логика, не RPC.

### 0.3 Как держать карту живой

- `scripts/rpc_probe_prod.py` (с `--heavy` для тяжёлых ролей) — **раз в неделю вручную** с прода
  (через stdin: `ssh … 'cd /opt/le-base && venv/bin/python3 -' < scripts/rpc_probe_prod.py`);
  при смене картины — обновить §0.1 здесь и §1.1 ревизии.
- Для ролей с постоянным опросом одиночного probe **мало**: голову выбирать soak'ом на рабочей
  каденции ≥10 мин со стопом после N ошибок (урок R2 — publicnode).
- В логах: строка `[RPC] 300s: cold a/b · logs … · protocol … · oracle_logs … | quarantined=K |
  top_err: …` (R7, `services/rpc_health`) — рост `top_err` у одного узла = повод перемерить.
- Любой URL в лог — только через `services/url_mask.host_of` / `mask_urls` (ключи в пути).

---

# История (11.08 – 14.08.2026) — порядки и замеры до ревизии 27.09

> Составлено: 2026-08-11, дополнено 2026-08-12 (Phase 6.5, `2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md` §6.4),
> ревью+фиксы покрытия 2026-08-12 (§1.8).
> Тестировано с dev-машины, НЕ из us-east-1 (там будущий сервер — см.
> [[project-base-sequencer-location]]) — latency ориентировочная, полная
> ревалидация обязательна на серверной сессии
> ([[project-le-base-dev-order-2026-08-04]]).
> ⚠️ **Важное уточнение (2026-08-12):** реальный тестовый EC2-инстанс в
> us-east-1 уже поднимался и дал измерения ([[project-base-sequencer-location]],
> `le-base/docs/SEQUENCER_LOCATION_BASE_2026-08-04.md` §3.3) — но это был
> TCP-connect RTT до 5 P2P bootnode-IP (порт 9222, block-gossip), не HTTP-latency
> до RPC-провайдеров из этой карты (base.org/Lava/dRPC/...). Тот замер решил
> ГДЕ ставить сервер (регион us-east-1, sub-1ms до bootnode'ов) — латентность
> самих RPC-провайдеров из этого документа он не покрывает и не подтверждает
> порядок провайдеров ниже. Ревалидация конкретно RPC-latency из us-east-1
> остаётся открытым пунктом (§7).
> Была forked-копия `docs/RPC_MAP.md` (Arbitrum-движок v3, никогда не обновлялась под
> Base) — удалена 2026-08-12 как дубликат; оригинал живёт в `liquidation_engine_v3/docs/`.
> Источник данных: `scripts/rpc_stress_test.py --http-only` / `--wss-only`
> (полный прогон, не quick), два прогона одним вечером.
> ✅ **Обновление (2026-08-12): HTTP RPC-latency полностью ревалидирована из
> реального `us-east-1`** — direct-EC2 для бесплатных провайдеров (§2.5) +
> SOCKS-туннель для keyed-провайдеров без отправки `.env` на удалённый хост
> (§2.6). Порядок провайдеров заметно меняется относительно dev-машины
> (base.org/Tenderly/publicnode/blastapi/dRPC выигрывают кратно; BlockPI/
> GetBlock были недооценены; Ankr's getLogs-потолок был неверно
> задокументирован как 10k, реально 1k; AllThatNode — наоборот, 500k, не
> 100k). **Код всех пулов пересобран под эти числа** (§0 ниже отражает новый
> порядок), 400/4 тестов, ноль регрессий. Открыт один нюанс: Lava дала
> противоречивые результаты между двумя методами измерения — демотирована
> по более надёжному (direct), но не разрешено окончательно, см. §2.6.

---

## 0 (устарело 27.09). Быстрый справочник 12.08

```
СЛОЙ           КОМПОНЕНТ                    RPC / ИСТОЧНИК
─────────────────────────────────────────────────────────────────────
COLD           rpc_cold_pool (multicall)    20 провайдеров, PRIMARY base.org: base.org →
                                             publicnode → Tenderly → blastapi → dRPC →
                                             GetBlock → BlockPI → Chainstack → Lava →
                                             Dwellir → Thirdweb-key → Ankr → Infura →
                                             AllThatNode → dRPC-key → Thirdweb → 1rpc →
                                             Dwellir-2 → Zan → Nodereal(квота исчерпана)
COLD           rpc_protocol_pool (Compound/  20 провайдеров, PRIMARY publicnode
               Morpho, изолированный)        (диверсификация от cold; тот же тир-порядок
                                             что выше, publicnode/base.org поменяны
                                             местами — см. rpc_protocol_pool.py)
COLD           rpc_logs_pool (getLogs)       15 провайдеров, ранг по потолку диапазона:
                                             Tenderly(500k) → AllThatNode(500k) →
                                             Lava(100k) → base.org(10k) → dRPC(10k) →
                                             Tatum(10k) → Infura(10k) → BlockPI(5k) →
                                             Zan(5k) → GetBlock(1k) → Ankr(1k) →
                                             Thirdweb-key(1k) → Thirdweb(1k) →
                                             Nodereal(квота) → BlockReq(no URL)
HOT ORACLE     sniper_oracle 250ms getLogs   8 провайдеров, PRIMARY dRPC: dRPC → Tenderly →
               (_ORACLE_LOGS_URL_POOL)       base.org → BlockPI → Lava → AllThatNode →
                                             Thirdweb-key → Ankr
HOT WARM       position_breakdown eth_call   11 провайдеров, PRIMARY blastapi: blastapi →
               (_WARM_POOL_URLS)             dRPC → Tenderly → base.org → publicnode →
                                             GetBlock → BlockPI → Chainstack → Lava →
                                             Dwellir → Ankr
WARM           RPC_WARM                      Lava (было llamarpc — DEAD, см. §5)
WARM           WS_ORACLE                     Alchemy WSS (платный, единственная роль
                                             без бесплатного эквивалента — слот был
                                             ПУСТ до этой сессии)
WARM           WS_ORACLE_FALLBACK            dRPC WSS (бесплатный, подтверждён)
HOT PRECONF    flashblocks_feed (HTTP poll)  RPC_FLASHBLOCKS_PRECONF =
                                             mainnet-preconf.base.org (`pending` тег)
HOT PRECONF    flashblocks_ws (опционально)  Alchemy `newFlashblocks` WSS — own-tx
                                             сигнал, push, доп. к HTTP-поллу
HOT RECEIPT    receipt_collector             Alchemy HTTP (RPC_RECEIPT) →
                                             fallback RPC_NATIVE/RPC_WARM
HOT GATES      все гейты in-memory           нет RPC (см. §6, без изменений с v3)
BROADCAST      race по всему пулу            20 путей, параллельно (asyncio.create_task
                                             + FIRST_COMPLETED) — порядок в списке НЕ
                                             влияет на исход, см. §2.6: base.org, Tenderly,
                                             dRPC, publicnode, blastapi, Chainstack, Ankr,
                                             dRPC-key, Thirdweb-key, BlockPI, AllThatNode,
                                             Thirdweb, GetBlock, Infura, Dwellir, Dwellir-2,
                                             Zan, Tatum, Nodereal, 1rpc — первый успех побеждает
```

2026-08-12: PRIMARY/ранжирование выше — confirmed из реального us-east-1
(§2.5-2.6), кроме broadcast (параллельная гонка, порядок инертен) и
неполных путей (WARM RPC_WARM/WS_ORACLE/preconf/RECEIPT — вне scope этой
ревалидации, отдельные однопровайдерные роли).

Нет Base-аналога Arbitrum'овского arb1-sequencer/Kairos EL: `RPC_EXEC_PRIMARY`
остаётся пустым (précheck не нашёл низколатентного single-provider аналога,
подтверждено повторно в этой сессии — не переоткрывалось специально, но и
не появилось). Redundancy на Base = широкий параллельный race, не
primary+fallback пара.

---

## 1. Единственный платный провайдер — Alchemy, три роли

Решение пользователя 2026-08-11: один платный ключ (Alchemy, Base) закрывает
ровно три роли, не общий cold/broadcast fallback:

| Роль | ENV | Зачем именно сюда |
|---|---|---|
| `RPC_RECEIPT` | HTTP | Поллинг исхода **наших** tx (revert-классификация, kill switch). Та же роль, что Alchemy держал на Arbitrum после инцидента 06-05 (публичный arb1 давил receipt-путь 429'ами → бот 79 раз не узнал исход своих tx). |
| `WS_ORACLE` | WSS | Push-подписка на `AnswerUpdated`. Слот был **полностью пуст** до этой сессии — весь oracle-детект держался на чистом polling. |
| `RPC_FLASHBLOCKS_PRECONF_WS` | WSS | `newFlashblocks` — см. §4, отдельная находка этой сессии. |

Ключ взят из `le-base/research/census/rpc_pool.py` (précheck, 2026-08-03/04) —
уже использовался для research-скриптов, никогда не был в `.env` движка.
Живёт только в `liquidation_engine_base/.env` (gitignored глобально через
корневой `/Users/tehnoezh/Documents/Radar/.gitignore`), **не** захардкожен как
default в `config.py` — тот же урок, что уже был найден в Phase 4
(`contracts/scripts/migrate_eth.py` содержал открытый Arbitrum Alchemy-ключ).
**Ротировать или подтвердить перед серверным деплоем.**

`RPC_COLD_BACKUP` (общий платный cold-fallback) сознательно **не** заведён на
тот же ключ — вне scope решения этой сессии.

---

## 1.5 Ключи с Arbitrum (v3) — переиспользованы для Base без новой регистрации (2026-08-12)

Пользователь спросил, собирал ли я то, что уже есть в
`liquidation_engine_v3/.env`. Не собирал в первом проходе — оказалось зря:
**7 из 9 проверенных ключевых аккаунтов оказались account-level, не
chain-scoped** — тот же API-ключ, просто другой сегмент URL (chain slug),
работает на Base без единого нового аккаунта. Проверено `eth_chainId` (должен
вернуть `0x2105`) + полная батарея (latency/getLogs/multicall/write):

| Провайдер | URL-паттерн (тот же ключ, что на Arbitrum) | chainId | Итог |
|---|---|---|---|
| **Ankr** | `rpc.ankr.com/base/<key>` | ✅ 0x2105 | p50 226ms, getLogs 10k, MC×50✓, write✓ |
| **dRPC (key)** | `lb.drpc.live/base/<key>` | ✅ 0x2105 | p50 220ms, getLogs ~1-10k (не лучше бесплатного dRPC), MC×50✓, write✓ |
| **AllThatNode** | `base-mainnet.g.allthatnode.com/full/evm/<key>` | ✅ 0x2105 | p50 700-760ms (медленно), **getLogs 100k** (лучший free-key потолок), MC×50✓, write✓ |
| **Infura** | `base-mainnet.infura.io/v3/<key>` | ✅ 0x2105 | p50 **~1.3s** (самый медленный из живых), getLogs 10k, MC×50✓, write✓ |
| **Dwellir** ×2 | `api-base-mainnet-archive.n.dwellir.com/<key>` | ✅ 0x2105 | p50 ~1.0s, getLogs — пустое тело ответа (неубедительно, не подтверждено сломанным), MC×50✓, write✓ |
| **Tatum** | `base-mainnet.gateway.tatum.io` + `x-api-key` header | ✅ 0x2105 | p50 273-366ms, getLogs 10k✓, **eth_call/multicall ЗАБЛОКИРОВАН** на free plan (то же ограничение, что уже было на Arbitrum) — только logs+broadcast, никогда cold |
| **Nodereal** | `open-platform.nodereal.io/<key>/base/` | ✅ 0x2105 (URL-паттерн живой) | ❌ этот конкретный ключ упёрся в **месячную квоту** аккаунта (`-32005`), не Base-специфичная проблема |

**НЕ account-level** — нужен новый ресурс в том же дашборде (не новая
регистрация, но и не просто смена URL). Пользователь провизионировал два из
трёх в тот же день (2026-08-12):
- **Chainstack** — новый узел под Base, живой: p50 **172ms** (один из самых
  быстрых во всём пуле), MC×100✓, write✓, WSS тоже живой (5/5 concurrent +
  `eth_subscribe` принят). **getLogs заблокирован на этом плане**
  (`"Archive, Debug and Trace requests are not available on your current plan"`)
  — cold/protocol/broadcast, но не logs pool.
- **GetBlock** — новый токен, но аккаунт **сейчас без CU** (`402 Out of CU`,
  не проблема ключа/URL) — не подключён, ждать сброса квоты или новый токен.
- **QuickNode** — пользователь проверил сам: free tier только 1-месячный
  триал, пропущен по решению, не по результату теста.

Плюс: **Nodereal** добавлен обратно по прямому запросу пользователя, несмотря
на исчерпанную месячную квоту (`-32005`) — пулы сами обрабатывают постоянно
падающего провайдера (cooldown+ротация), он просто не будет отдавать трафик,
пока квота не восстановится.

**Эффект после двух волн:** cold/protocol пулы 8→**16**, logs pool 5→**10**,
broadcast 7→**16**. Ключи живут только в `liquidation_engine_base/.env`
(отдельная копия, не общий файл с v3) — тот же принцип, что и с Alchemy в §1;
если переиспользованный ключ когда-то ротируется на Arbitrum-стороне,
Base-сторона ломается синхронно (это одна и та же учётка) — Chainstack и
GetBlock новые и независимые от Arbitrum, этого риска для них нет.

---

## 1.6 Третья волна (2026-08-12, тот же день) — GetBlock(новый токен), Zan, BlockPI

Пользователь прислал новый GetBlock-токен (первый упёрся в CU), Zan (HTTP+WSS)
и BlockPI (keyed) — плюс попытку keyed Thirdweb с буквальным плейсхолдером
`${THIRDWEB_API_KEY}` вместо реального ключа. Все реальные ключи
live-протестированы полной батареей (chainId/latency/getLogs/multicall/write):

| Провайдер | chainId | p50 | getLogs max | MC×100 | write | Итог |
|---|---|---|---|---|---|---|
| **GetBlock** (2й токен) | ✅ 0x2105 | ~480-490ms | ok@1000, fail@10000 (точный потолок не выяснен, где-то 1k-9999) | ✓ | ✓ | cold/protocol/logs/broadcast |
| **Zan** (HTTP) | ✅ 0x2105 | ~1.0-1.1s (медленно) | ok@1000, fail@10000 (та же неопределённость) | ✓ | ✓ | cold/protocol/logs/broadcast — тail по latency |
| **Zan** (WSS) | — | — | — | — | — | 5/5 concurrent + `eth_subscribe` принят; не подключён ни к одному пулу (тот же открытый пункт, что Chainstack WSS) |
| **BlockPI** (keyed) | ✅ 0x2105 | ~380-410ms | **явно заявлен лимит 5000 блоков** сервером (единственный провайдер, чья ошибка называет точное число) | ✓ | ✓ | cold/protocol/logs/broadcast |
| **Thirdweb (keyed, попытка 1)** | ❌ 401 Unauthorized | — | — | — | — | Буквальный `${THIRDWEB_API_KEY}` вместо реального client ID; 401 доказывает, что endpoint существует и требует авторизацию, не то, что URL-паттерн неверен. |

GetBlock (первый, out-of-CU) токен оставлен в `.env` закомментированным под
именем `RPC_GETBLOCK_DEAD_OUT_OF_CU` — для истории, не для использования.

**Эффект после трёх волн:** cold/protocol пулы 8→**19**, logs pool 5→**13**,
broadcast 7→**19**. Тесты: 400/4, без регрессий.

---

## 1.7 Четвёртая волна (2026-08-12, тот же день) — Thirdweb keyed (реальный ключ)

Пользователь прислал настоящие Thirdweb-креды (client ID + secret key) и
пример из документации thirdweb: URL-путь — `https://<chainId>.rpc.thirdweb.com/<client-id>`,
**только client ID**, secret key в URL не нужен (это два разных credential-типа
в их API — secret key используется для других вызовов thirdweb, не для прямого
JSON-RPC). Для Base (`chainId=8453`): `https://8453.rpc.thirdweb.com/<client-id>`.

Live-тест подтвердил: `chainId=0x2105`, **p50 350-364ms** (быстрее no-key
Thirdweb, у которого 423-527ms — тот же провайдер, но выделенный rate-limit),
тот же потолок getLogs — сервер явно называет **1000 блоков**
("Maximum allowed number of requested blocks is 1000"), MC×100✓, write✓.
Добавлен как отдельный провайдер `Thirdweb-key` (не замена no-key варианта —
это отдельный rate-limit bucket, оставлен как дополнительная redundancy) во
все четыре пула.

**Эффект после четырёх волн:** cold/protocol пулы 8→**20**, logs pool 5→**14**,
broadcast 7→**20**. Тесты: 400/4, без регрессий.

---

## 1.8 Аудит покрытия по коду (2026-08-12) — найдены и закрыты 2 пропущенных hot-path пула

Проверка "что реально используется в коде" (не по этому документу, а грепом по
каждому потребителю RPC) нашла, что Phase 6.5 переписала `rpc_cold_pool.py` /
`rpc_protocol_pool.py` / `rpc_logs_pool.py` / `sniper_broadcast.py`, но
**пропустила два самостоятельных, более старых RPC-списка**, которые не
проходят через общие пулы — оба несли дословный Arbitrum-снимок 2026-06-10 и
не были тронуты ни Phase 3 (переименование), ни Phase 6.5 (RPC-карта):

1. **`workers/sniper_oracle.py` → `_ORACLE_LOGS_URL_POOL`** — самый горячий
   путь в системе (`oracle_logs_loop`, 250ms каданс подтверждения раунда
   оракула + sentinel-путь). Держал Arbitrum-латентности в комментариях
   (arb1 249ms) и состав, оптимальный для Arbitrum (Lava/base.org/Tenderly/
   AllThatNode/GetBlock/Infura/Nodereal) — включая уже известные мёртвые
   (Nodereal, квота исчерпана) и медленные (Infura ~1.3s, GetBlock нестабильный
   потолок) записи. **Пересобран** по живым Base-числам из §2/§1.5-1.7: dRPC →
   Lava → Tenderly → Ankr → base.org → Thirdweb-key → BlockPI → AllThatNode.
   Nodereal/GetBlock исключены из ЭТОГО списка намеренно (латентность
   критична, 250ms каданс — заведомо мёртвый/нестабильный провайдер тратит
   цикл ротации; они остаются в общем `rpc_logs_pool`, 14 провайдеров, для
   путей с менее жёстким таймингом). `_ONCHAIN_READ_URL` (base.org first)
   оставлен как есть — обоснование не "самый быстрый", а freshness (то же,
   что у arb1 CDN на Arbitrum: собственный RPC протокола видит новые блоки
   без репликационного лага сторонних провайдеров), прокомментировано явно.

2. **`workers/position_breakdown_worker.py` → `_WARM_POOL_URLS` и
   `_direct_rpc_candidates`** (в `_verify_and_touch_liq_price` / HOT-refresh
   direct-fallback) — та же природа проблемы, тот же класс путей (HOT-приоритет,
   latency-critical retry-once). `_WARM_POOL_URLS` пересобран: dRPC → Lava →
   Chainstack → publicnode → Tenderly → Ankr → base.org (это eth_call/multicall
   путь, не getLogs — Chainstack/publicnode годятся, хотя у них заблокирован
   getLogs). `_direct_rpc_candidates` (3s общий бюджет / 1.5s на кандидата —
   умещается максимум 2 попытки) пересобран так, чтобы заведомо мёртвый
   (Nodereal) и заведомо медленный (Infura ~1.3s, съедал бы весь бюджет одной
   попыткой) не стояли высоко: base.org → Lava → dRPC → Ankr → Infura (последний
   — редко достижимый слот дедупа). Устаревшие комментарии "Ankr — API key
   disabled 2026-06-23" исправлены — тот же v3-ключ реально работает на Base
   через `/base/<key>` (см. §1.5), `config.RPC_ANKR` уже указывает на него.

Плюс точечные исправления вводящих в заблуждение комментариев (не влияли на
поведение, только на читаемость для будущей сессии): `workers/uniswap_ws_worker.py`
(`RPC_WARM` описан как "dedicated Alchemy key" — по факту Lava с Phase 6.5),
`workers/attack_window_refresh_worker.py` ("Alchemy exec2" — ключ с таким именем
удалён из кодовой базы ещё в Phase 6.3-R), `workers/morpho_gate.py`,
`workers/sniper_loop.py`, `workers/price_worker.py`, `workers/hf_batch_worker.py`,
`services/compound_attack_refresh.py` (все называли текущий `RPC_NATIVE`
"arb1"/"Arbitrum full-node" в настоящем времени). Не тронуты: датированные
исторические FIX-narrative комментарии (`services/rpc_cold_pool.py` FIX-S2..S5
и подобные) — они объясняют, почему текущие числа throttle такие, какие есть,
это не искажает текущее поведение, только историю решения.

**Тесты после всех правок этой сессии: 400 passed / 4 failed** — тот же
baseline (`test_morpho_discovery.py`×2, `test_sniper_gates.py::TestHappyPath`×2,
предсуществующие, не в diff'е), ноль регрессий.

**Не сделано в этой сессии (сознательно, тот же принцип "не делать лишнего")**:
полная зачистка остальных исторических "arb1"-упоминаний по всему дереву (ещё
~15 файлов, все — датированные FIX-логи или явно исторические докстринги,
не искажающие текущее поведение) — это COMMENT_ONLY по классификации самого
плана (`2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md` §2), низкий приоритет,
не про RPC-покрытие.

**Общая архитектурная находка, не исправленная (осознанно, требует решения
пользователя, не одностороннего кода):** throttle в каждом пуле (`rpc_cold_pool`
≤3 req/s, `rpc_protocol_pool` ≤3 req/s отдельно, `rpc_logs_pool` HIGH≤4+LOW≤2)
ограничивает только своих вызывающих, не общую нагрузку на конкретный URL —
несколько пулов одновременно держат один и тот же апстрим приоритетным
(base.org: PRIMARY в cold, [5] в protocol, [4] в logs, [4] в пересобранном
oracle-пуле выше; Lava: PRIMARY в protocol, [2] в logs, [1] в oracle-пуле,
[1] в warm-пуле). В штатном режиме это не проблема (разные пулы обычно бьют в
разных провайдеров, `rpc_protocol_pool.py:95` явно на это рассчитан), но при
одновременной деградации нескольких путей реальная суммарная нагрузка на общий
провайдер может превысить то, что предполагает любой отдельный пул. Сами числа
throttle (3 req/s и т.д.) — эмпирика, унаследованная с Arbitrum'овского arb1
CDN, под `mainnet.base.org`/Lava/etc заново не откалибрована. Требует
ревалидации вместе с latency (§7), не тронуто в этой сессии.

---

## 2. Живой тест — полные результаты (2026-08-11, `--http-only` full)

15 HTTP-кандидатов, MC = Multicall3 `aggregate3` batch-размер (все живые
провайдеры прошли ×100, не только ×50 как в исходном précheck):

| Провайдер | p50 latency | getLogs max | MC×100 | Concurrent 10 | Итог |
|---|---|---|---|---|---|
| base.org (`RPC_NATIVE`) | 274ms | 10,000 blk | ✓ | 10/10 | ★ cold PRIMARY, broadcast |
| **Alchemy** (paid) | 279ms | 500,000 blk | ✓ | 10/10 | RECEIPT/WS_ORACLE/preconf only |
| Tenderly | 210-218ms | **500,000 blk** | ✓ | 10/10 | ★ logs PRIMARY (matches Alchemy free) |
| Lava | 158-184ms (до 1.4s под нагрузкой) | 100,000 blk | ✓ | 10/10 | protocol-pool PRIMARY; **write флапает**, не в broadcast |
| publicnode | **178ms — самый быстрый raw latency** | broken (нужен archive-токен) | ✓ | 10/10 | cold только (не logs) |
| dRPC | 158-177ms | 10,000 blk | ✓ | 10/10 | cold + logs + broadcast |
| blastapi | 268-321ms | 10 blk (не годен для logs) | ✓ | 10/10 | cold + broadcast только |
| Thirdweb | 423-527ms (медленный) | 1,000 blk | ✓ | 10/10 | tail fallback везде |
| 1rpc | 440-1021ms (самый медленный) | 50 blk | ✓ (иногда rate-limit на ×50) | 10/10 | last resort |
| warm(llamarpc) | UNREACHABLE | broken | ✗ | 0/10 | **DEAD** — Cloudflare 521 |
| Ankr | 220-232ms | broken | ✗ | 0/10 | **DEAD** — `-32000 Unauthorized`, публичный URL теперь требует ключ |
| meowrpc | 300-387ms | broken | частично ✗ | 1/10 | **DEAD/флаки** — JSON parse errors |
| BlockPI | UNREACHABLE | broken | ✗ | 0/10 | **DEAD** |
| Omniatech | UNREACHABLE | broken | ✗ | 0/10 | **DEAD** |
| Zan | 1249-1333ms | нужна регистрация | ✗ | 8/10 | не годен без аккаунта |

---

## 2.5 Ревалидация из us-east-1 (2026-08-12) — приоритет провайдеров МЕНЯЕТСЯ

Временный `t3.micro` в `us-east-1c` (default VPC, поднят и снесён в рамках этой
сессии — `--http-only` прогон того же `scripts/rpc_stress_test.py`, без
платных/приватных ключей — все протестированные провайдеры используют
захардкоженные в скрипте публичные URL). Закрывает пункт §7 "ревалидация с
сервера" — но **только HTTP RPC-latency**, не P2P bootnode (тот замер уже был,
см. предупреждение в шапке).

| Провайдер | dev-машина p50 | **us-east-1 p50** | Вывод |
|---|---|---|---|
| publicnode | 178ms | **27ms** | теперь самый быстрый raw latency (был и там неплох) |
| base.org | 274ms | **36ms** | ★ было слабое место ordering'а (PRIMARY при p50 хуже Lava/dRPC на dev) — **из Virginia PRIMARY оправдан и по скорости**, не только по no-quota/freshness |
| Tenderly | 210-218ms | **29-40ms** | остаётся хорош, НО ×20 concurrent batch словил rate-limit (8/10) — не менять limits без учёта этого |
| blastapi | 268-321ms | **43ms** | сильно быстрее |
| dRPC | 158-177ms | **48ms** | был топ-2 на dev, здесь уже 5-й — относительный ранг ПАДАЕТ |
| Alchemy (платный) | 279ms | **45ms** | для справки, роль не меняется (RECEIPT/WS_ORACLE/preconf only) |
| **Lava** | **158-184ms (топ-2 на dev)** | **262ms, max 544ms** | **ранг обрушивается** — был PRIMARY в `rpc_protocol_pool`, из Virginia медленнее base.org/Tenderly/publicnode/blastapi/dRPC в 6-9 раз |
| 1rpc | 440-1021ms | 163-1400ms (нестабилен под concurrency, p50 concurrent=1400ms) | остаётся плохим, не меняет позицию |
| Ankr | 220-232ms (уже DEAD) | ошибки auth (тот же DEAD) | подтверждено |
| meowrpc/BlockPI/Omniatech/Thirdweb(free)/Zan | DEAD/плохие на dev | DEAD/плохие и здесь (Thirdweb — flaky JSON, не latency; Zan ~1000ms) | подтверждено, без изменений |

**Главный вывод:** относительный порядок провайдеров **не переносится** между
dev-машиной и Virginia 1:1 — географическая близость к Cloudflare PoP
(Ashburn, физически рядом с `us-east-1`, см. `SEQUENCER_LOCATION_BASE_2026-08-04.md`
§5 п.2) даёт не аддитивный, а **разный по величине** выигрыш каждому провайдеру
в зависимости от того, где физически стоит ЕГО ближайший edge/backend — Lava
явно не в Ashburn или сильно нагружен под 10-concurrent оттуда, тогда как
base.org/Tenderly/publicnode/blastapi выигрывают кратно. Это подтверждает
находку §1.1 `SEQUENCER_LOCATION_BASE_2026-08-04.md`: у Base нет AWS-IP-бэкдора
в обход Cloudflare (в отличие от `arb1-sequencer` на Arbitrum) — весь выигрыш
от размещения в Virginia идёт через близость к Cloudflare edge, не через
физическую близость к самому RPC-бэкенду, и он provider-specific, не общий.

**Practical follow-up (не сделано в этой сессии, отдельное решение):**
`rpc_protocol_pool.py` держит Lava как PRIMARY — на Virginia это, по этим
цифрам, неверный выбор (в 6-9x медленнее топ-4). `rpc_cold_pool`/broadcast
ordering (`base.org → publicnode → dRPC → Tenderly → Lava → ...`) тоже стоит
пересобрать под новые числа — dRPC должен уйти вниз, Lava — сильно вниз, а
не в топ-5/PRIMARY. Throttle-числа (§1.8/§7) по-прежнему не переоткалиброваны
и это отдельный вопрос.
✅ **Обновление 2026-08-12 (тот же день, отдельная сессия): все пулы
пересобраны под эти числа, плюс keyed-провайдеры измерены отдельным методом
(SOCKS-туннель) — см. §2.6.**

WSS (все три подключились 5/5 concurrent + `eth_subscribe("logs")` принят,
события в 20s окне не было — ожидаемо, редкие раунды):

| Провайдер | Роль |
|---|---|
| Alchemy WSS | `WS_ORACLE` (платный, primary) |
| publicnode WSS | резерв |
| dRPC WSS | `WS_ORACLE_FALLBACK` (бесплатный) |

---

## 2.6 Полный пересбор ВСЕХ пулов под confirmed us-east-1 числа (2026-08-12)

Пользователь попросил пересобрать порядок RPC по всем путям, а не только
PRIMARY-позиции (как было сделано в §2.5). Проблема: §2.5 был получен с
временного EC2 БЕЗ `.env` (классификатор заблокировал отправку файла с
реальными платными/приватными ключами на чужой хост) — поэтому покрывал
только бесплатные захардкоженные в скрипте провайдеры (base.org, Lava,
Tenderly, publicnode, blastapi, dRPC, 1rpc, Ankr-public, meowrpc, BlockPI-public,
Omniatech, Thirdweb-public, Zan-public). Keyed-провайдеры (Chainstack,
Ankr-keyed, dRPC-key, Thirdweb-keyed, BlockPI-keyed, GetBlock, AllThatNode,
Infura, Dwellir, Dwellir-2, Nodereal, Tatum) оставались на dev-машинных
числах.

**Метод для keyed-провайдеров:** второй временный EC2 (`t3.micro`, us-east-1c,
снесён сразу после теста) — но вместо копирования `.env` на инстанс поднят
SSH SOCKS5-туннель (`ssh -D 1080`), и сам `rpc_stress_test.py --http-only`
запущен **локально**, с `HTTPS_PROXY=socks5h://127.0.0.1:1080`. Ключи не
покидали машину ни разу, весь HTTP/HTTPS-трафик шёл через Virginia
(подтверждено: `curl -x socks5h://... checkip.amazonaws.com` вернул EC2 IP).
23 из 24 HTTP-кандидатов прошли (`llamarpc`/`Omniatech` дохлые в обоих
прогонах).

**Важная оговорка по числам через туннель:** двойной хоп (локальная машина
↔ Virginia ↔ провайдер, туда и обратно) добавляет фиксированный оверхед
**~590-610ms** поверх реальной latency — сравнение видно по anchor-провайдерам,
измеренным в ОБОИХ прогонах: base.org 36ms direct → 643ms через туннель
(Δ≈607ms), Tenderly 29-40ms → 624ms (Δ≈590ms), publicnode 27ms → 616ms
(Δ≈589ms), blastapi 43ms → 639ms (Δ≈596ms), dRPC 48ms → 647ms (Δ≈599ms).
Оверхед стабилен (±20ms), поэтому **относительный порядок между
keyed-провайдерами внутри туннельного прогона валиден**, а абсолютные числа
через туннель — нет (не использовать как "реальную latency", только для
ранжирования друг относительно друга и относительно anchor-провайдеров).

**Три конкретные находки, которые меняют картину:**

1. **BlockPI и GetBlock были сильно недооценены на dev-машине.** Через
   туннель оба попали в тот же быстрый кластер (610-650ms), что и
   confirmed-топ-5 (base.org/Tenderly/publicnode/blastapi/dRPC) — то есть,
   поправив на оверхед туннеля, они реально быстрые (сопоставимо с топ-5),
   а не средние/медленные, как показывал dev-прогон (BlockPI 382-408ms,
   GetBlock 480-490ms на dev — там они были ЗАМЕТНО хуже топ-5's тогдашних
   чисел, отсюда и низкий ранг). Оба промотированы в топ секции своих пулов.

2. **dRPC-key оказался НЕ близким к бесплатному dRPC**, вопреки
   предположению в предыдущей сессии ("та же инфра, вероятно похожая
   latency"). Через туннель: 931ms — заметно хуже, чем free dRPC (647ms) и
   вообще один из худших в тесте. Ранг исправлен, ошибочный комментарий
   убран.

3. **Ankr(keyed) getLogs-потолок был неверно задокументирован как 10k.**
   Реальный тест (оба прогона независимо) показал: ok на 1000 блоках, ошибка
   на 5000 ("Block range is too large") — потолок 1000, тот же тир что
   Thirdweb-key/GetBlock, а не 10k тир вместе с base.org/dRPC. Плюс latency
   через туннель (888ms) — среди худших. Понижена везде, где раньше стояла
   в 10k-тире.

4. **AllThatNode getLogs-потолок оказался 500k, не 100k** (апгрейд) — тот
   же потолок, что у Tenderly/Alchemy. Latency при этом медленная (915ms
   через туннель), так что не PRIMARY, но ценный глубокий резерв для
   больших диапазонов в `rpc_logs_pool`/`sniper_oracle` — если Tenderly в
   cooldown/rate-limit, AllThatNode — единственная альтернатива с тем же
   потолком.

**Противоречие по Lava — НЕ разрешено, задокументировано открыто:**
direct-прогон (§2.5, низкий шум) показал 262-544ms — заметно хуже топ-5.
Туннельный прогон показал 640ms — в ТОМ ЖЕ кластере, что base.org/Tenderly/
blastapi/dRPC (610-650ms). Возможные причины: (a) Lava рейт-лимитит по IP
и словила это конкретно во время direct-прогона (несколько провайдеров
тестировались подряд с одного EC2 IP); (b) genuine variance — в
RPC_MAP_BASE.md §2 уже отмечено "до 1.4s под нагрузкой"; (c) шум туннельного
метода (±20-50ms по anchor'ам) недостаточен, чтобы объяснить расхождение в
несколько раз, так что вряд ли просто шум. **Решение этой сессии:** доверять
direct-прогону как менее шумному источнику, Lava демотирована во всех пулах,
но не исключена полностью (может быть эффект временного рейт-лимита с
одного IP, не постоянная деградация) — если после деплоя на сервер traffic
покажет, что Lava на самом деле в порядке, это будет наблюдаемо и легко
скорректировать.

**Также найден и починен баг в самом скрипте:** `RPC_THIRDWEB_KEYED`
никогда не проверялся `rpc_stress_test.py` (список кандидатов в скрипте не
включал эту переменную вообще, хотя она провизионирована с 2026-08-11
четвёртой волной, config.py её знает) — то есть Thirdweb-key ни разу не
попадал ни в один реальный прогон, ни dev, ни direct-EC2, ни туннельный. Его
число (350-364ms) — из отдельной ad-hoc проверки в момент провижининга, не
из этого скрипта. Скрипт исправлен (`scripts/rpc_stress_test.py`) для
будущих прогонов; повторный EC2 ради одного этого числа в эту сессию не
поднимался (diminishing returns после двух раундов).

**Что сделано в коде** (все 400/4 теста прошли после каждого изменения,
тот же baseline, ноль регрессий):
- `services/rpc_cold_pool.py`, `services/rpc_protocol_pool.py` — полный
  пересбор всех 20 позиций каждого списка под confirmed-тир
  (direct-топ-5 → SOCKS-туннель-кластер → противоречивая Lava →
  туннель-средний-тир → туннель-медленный-тир → dead/broken). PRIMARY
  диверсифицированы: cold=base.org, protocol=publicnode.
- `services/rpc_logs_pool.py` — пересобран по потолку getLogs (первичный
  критерий) с учётом двух находок выше (AllThatNode 500k апгрейд, Ankr 1k
  даунгрейд), latency — тай-брейк внутри тира.
- `workers/sniper_oracle.py` (`_ORACLE_LOGS_URL_POOL`, 250ms hot path) —
  BlockPI промотирован, Ankr демотирован (было #3, стало #7), Lava
  демотирована, AllThatNode оставлен глубоким резервом под новый 500k
  потолок.
- `workers/position_breakdown_worker.py` (`_WARM_POOL_URLS`,
  `_direct_rpc_candidates`) — GetBlock/BlockPI добавлены (раньше
  отсутствовали в warm-пуле вообще), Dwellir промотирован, Ankr/Lava
  демотированы.
- `workers/sniper_broadcast.py` (`_BROADCAST_URLS`) — **сознательно НЕ
  переупорядочен**: `_do_broadcast_aio` запускает все 20 URL параллельно
  через `asyncio.create_task` + `asyncio.wait(FIRST_COMPLETED)` — истинная
  гонка, порядок в списке не влияет на исход. Добавлена явная пометка об
  этом в файле, чтобы будущая сессия не тратила время на пересортировку
  списка, который функционально инертен к порядку.
- `scripts/rpc_stress_test.py` — добавлена отсутствовавшая проверка
  `RPC_THIRDWEB_KEYED`.

**Что осталось открытым:**
- Lava-противоречие (см. выше) — не разрешено, требует наблюдения в бою.
- Thirdweb-key — по-прежнему не протестирован ни в одном прогоне этого
  скрипта (баг починен, но повторный прогон не делался).
- Throttle-числа (3 req/s и т.д.) по-прежнему не переоткалиброваны под Base
  (§1.8/§7) — отдельный вопрос, не тронут в эту сессию.
- Dwellir-2, Thirdweb(free) не тестировались отдельно от своих "напарников"
  (Dwellir, Thirdweb-key) в туннельном прогоне — их позиции основаны на
  dev-числах/предположении о сходстве.

---

## 3. `eth_sendRawTransaction` — отдельная проверка для broadcast-пула

`eth_blockNumber` не доказывает, что провайдер принимает запись. Каждый
кандидат в `_BROADCAST_URLS` (`workers/sniper_broadcast.py`) отправил
заведомо невалидную (garbage RLP) подписанную tx — критерий: RPC вернул
настоящую JSON-RPC ошибку декодирования (значит метод поддерживается), а не
405/403/HTML/"method not allowed".

| Провайдер | Результат |
|---|---|
| base.org | ✅ `-32602 rlp: value size exceeds available input length` |
| Tenderly | ✅ `-32603 Internal server error` (decode fail, метод жив) |
| dRPC | ✅ `reading transaction object failed` |
| publicnode | ✅ `reading transaction object failed` |
| blastapi | ✅ `failed to decode signed transaction` |
| Thirdweb | ✅ `reading transaction object failed` |
| 1rpc | ✅ `input too short` |
| **Lava** | ⚠️ **флапает**: 1-й запрос → `-32000 method is not allowed on this endpoint`, 2-й запрос → нормальный decode error. Читает отлично, но ненадёжен для broadcast конкретно — сознательно исключён из `_BROADCAST_URLS`, хотя используется в cold/protocol/logs пулах. |
| Ankr | ❌ `-32000 Unauthorized` (тот же ключевой барьер, что и на чтении) |

Итог: 7 надёжных free-провайдеров в broadcast race (было 4 живых из
изначального списка на момент §6.3-R).

---

## 4. Alchemy `newFlashblocks` WS — работает, но не то, что ожидалось

`services/flashblocks_feed.py` (Phase 6 подсессия 2/2) уже установил, что
бесплатный WS-путь к Flashblocks закрыт (405 на upgrade / "Unsupported
subscription"). Эта сессия проверила платный Alchemy-канал:

```
eth_subscribe(["newFlashblocks"])  →  подписка принята, sub_id получен
Каданс кадров: ~0.15-0.45s (совпадает с ~200ms flashblock-интервалом Base)
tx-счётчик внутри блока растёт между кадрами (58→67→71→84→93→112→[новый блок]→1→31→...)
```

**Находка:** payload — полноценный блокоподобный объект (`hash`, `parentHash`,
`transactions: [...]`, ...), **не массив логов**. У каждой tx есть `hash`, но
нет отдельного events/receipts массива. Значит этот канал **не может напрямую
заменить** `eth_getLogs(pending)`-поллинг, на котором построен весь
oracle/competitor-детект в `flashblocks_feed.py` — понадобился бы декодинг
calldata каждой tx под каждый протокол (Aave/Morpho/Comet), то есть именно то
изобретение ABI-маппинга, от которого модуль explicitly предостерегает в
своём докстринге (72%-wrong forwarder→symbol история на Arbitrum).

**Что реально сделано в этой сессии** (`services/flashblocks_feed.py`,
`_flashblocks_ws_loop`/`flashblocks_ws_worker`): WS используется **только**
для собственного сигнала "наша broadcast-tx уже видна в текущем flashblock'е"
— его форма (`transactions[].hash`) идеально подходит под это без всякого
декодинга. Это push-дополнение к уже существующему HTTP-поллу
(`_check_own_tx`), не замена. Гейтится на `config.RPC_FLASHBLOCKS_PRECONF_WS`
(пусто по умолчанию — no-op, если ключ не в `.env`). oracle/competitor-сигналы
остаются на HTTP-пути без изменений.

Открыто на будущее: декодинг tx.input под конкретные protocol-селекторы
(oracle transmit / liquidation calls) как отдельная задача, если понадобится
и появятся боевые данные, что HTTP-полла (200ms armed) недостаточно.

---

## 5. Что было мертво/сломано и как починено

| Что | Было | Стало |
|---|---|---|
| `RPC_WARM` | `base.llamarpc.com` — Cloudflare 521, всегда UNREACHABLE | `base.lava.build` (Lava) |
| `RPC_ANKR` | `rpc.ankr.com/base` — `-32000 Unauthorized` (тот же баг, что нашёл §6.3-R P0-1 для другого файла) | пусто, не переугадан |
| `RPC_LAVA`/`RPC_TENDERLY` | пусто ("unverified on Base") | реальные публичные gateway-URL, оба живые с сильным getLogs-потолком (100k/500k) |
| `WS_ORACLE` | пусто — **push-подписки на оракул не было вообще** | Alchemy WSS |
| `WS_ORACLE_FALLBACK` | пусто | dRPC WSS (бесплатный) |
| Именование в пулах | `"arb1"` для `RPC_NATIVE` (мёртвое название с форка) | `"base.org"` везде (3 файла: `rpc_cold_pool.py`, `rpc_protocol_pool.py`, `rpc_logs_pool.py`) |
| `_BROADCAST_URLS` | 4 живых из 7 в списке (2 мёртвых URL, оставленных "на память" по решению §6.3-R) | **20** живых, Lava исключена по флапу — см. §1.5-1.7 |
| Cold/protocol пулы | 8 провайдеров (7 бесплатных + Alchemy вне scope) | **20** — переиспользованные v3-ключи + Chainstack/GetBlock/Zan/BlockPI/Thirdweb-key, см. §1.5-1.7 |
| Logs pool | 5 провайдеров | **14** |
| `sniper_oracle.py _ORACLE_LOGS_URL_POOL` (250ms hot-path oracle confirm) | дословный Arbitrum-снимок 2026-06-10 (arb1/Lava/Tenderly/AllThatNode/GetBlock/Infura/Nodereal — включая мёртвый Nodereal и нестабильный GetBlock) | пересобран на живых Base-числах: dRPC→Lava→Tenderly→Ankr→base.org→Thirdweb-key→BlockPI→AllThatNode, см. §1.8 |
| `position_breakdown_worker.py _WARM_POOL_URLS` / direct-fallback (HOT retry) | тот же Arbitrum-снимок (arb1/Ankr "disabled 2026-06-23"/Nodereal) | пересобраны: warm-пул добавил dRPC/Chainstack/publicnode, direct-fallback убрал Nodereal и понизил приоритет медленного Infura, см. §1.8 |

---

## 6. HOT Gate Chain — без изменений

Как и в v3/Arbitrum: гейты — in-memory, RPC не касаются кроме редких
borderline-проверок (сейчас на `RPC_NATIVE`). Эта сессия не трогала гейты —
см. `2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md` Phase 6 для истории
редизайна execution-пути.

---

## 6.5 base.org демотирован в rpc_protocol_pool (2026-08-14, диагностика каскада)

По итогу проверки сервера после боевого деплоя 18:34 UTC (см. VIRGINIA.md,
[[project-le-base-virginia-cascade-diagnostics-2026-08-14]]) в первые секунды
после рестарта наблюдалась серия `429 Too Many Requests` от `mainnet.base.org`
(`bootstrap_prices`, `DEX_LIQ getPool`, `PRICE aggregator resolve`, `SVR_SCHED
bootstrap AAVE`) — самовосстановилось за секунды через штатную ротацию
(`RPC_COLD_POOL base.org error — cooldown 120s — switching to publicnode`), но
вскрыло архитектурную находку, уже отмеченную как открытая в §1.8/§7: base.org
был близко к топу сразу в нескольких независимых пулах одновременно —
**PRIMARY** в `rpc_cold_pool` (rank 1, freshness-обоснование), **rank 2** в
`rpc_protocol_pool` (сразу за publicnode), **rank 3** в oracle-пуле
(`_ORACLE_LOGS_URL_POOL`, после dRPC/Tenderly). При одновременном bootstrap
нескольких воркеров это давало ему траффик от трёх пулов почти синхронно —
именно это, а не устойчивая деградация, объясняет пачку 429 сразу после
старта процесса.

**Сделано:** `services/rpc_protocol_pool.py` — base.org демотирован с [2] на
[5], три уже подтверждённых на us-east-1 быстрых свободных провайдера
(Tenderly 29-40ms, blastapi 43ms, dRPC 48ms — все НЕ PRIMARY нигде) поставлены
перед ним. Латентность не страдает: base.org (36ms) остаётся выше всего
SOCKS-туннельного тира (GetBlock/BlockPI/Chainstack/Lava, 600ms+), просто
не второй в очереди сразу за publicnode. `rpc_cold_pool` (PRIMARY, freshness)
и oracle-пул (`_ORACLE_LOGS_URL_POOL`, где среди getLogs-совместимых
провайдеров он и так последний из sub-50ms тира) сознательно НЕ тронуты —
там либо явное архитектурное обоснование (freshness), либо демотировать
дальше означало бы поставить его позади заведомо более медленных
(BlockPI 621ms, Lava 262-644ms) без прироста к диверсификации. Тесты:
527 passed / 4 pre-existing failed (тот же baseline, ноль регрессий).

**Что осталось открытым:** сам bootstrap-всплеск (много воркеров запрашивают
cold_w3() почти синхронно при старте процесса, до первой 429 не знают, что
провайдер уже в cooldown) — это не устранено, только один из трёх
convergence-путей (protocol_pool) снижен. Глобальный per-URL rate limiter
(единый счётчик запросов к конкретному хосту, не per-pool) остаётся
не тронутым (см. §7 ниже) — если после этой правки bootstrap 429 всё ещё
будет наблюдаться регулярно, это следующий кандидат.

---

## 7. Осталось на будущие сессии

- ✅ **Ревалидация HTTP RPC-latency с реального us-east-1 — ПОЛНОСТЬЮ
  СДЕЛАНА 2026-08-12** (два прогона: direct-EC2 для бесплатных провайдеров,
  SOCKS-туннель для keyed — см. §2.5-2.6). Все пулы (`rpc_cold_pool`,
  `rpc_protocol_pool`, `rpc_logs_pool`, `sniper_oracle`,
  `position_breakdown_worker` warm/direct) пересобраны под confirmed числа,
  400/4 тестов, ноль регрессий. `sniper_broadcast._BROADCAST_URLS`
  сознательно не тронут — истинная параллельная гонка, порядок не влияет.
  **НЕ закрыто:** противоречие по Lava между двумя методами измерения (см.
  §2.6) — демотирована по direct-числу, но не разрешено окончательно, нужно
  наблюдение в бою; Thirdweb-key так и не протестирован ни разу (баг скрипта
  починен, повторный прогон не делался).
- ✅ **Throttle — per-pool, не per-provider-URL — частично закрыто 2026-08-12
  (простая диверсификация, решение пользователя).** PRIMARY каждого
  hot-path пула разведены по разным upstream'ам на основе confirmed
  us-east-1 чисел (§2.5): cold=base.org, protocol=publicnode (было Lava),
  logs=Tenderly, oracle=dRPC, warm=blastapi (новый, добавлен в список). Lava
  (была PRIMARY в protocol и высоко в 3 других списках, confirmed 262-544ms
  из Virginia — обрушилась) демотирована везде. 400/4 тестов, без
  регрессий. **НЕ закрыто:** сам глобальный per-URL лимитер не построен
  (сознательно — риск cross-pool synchronization/lock в hot path 250ms
  каданса ради проблемы, которая пока не проявлялась на практике; см.
  обсуждение в сессии 2026-08-12) — диверсификация снижает вероятность
  конвергенции, но не гарантирует её отсутствие при одновременной
  деградации нескольких пулов. Сами числа throttle (3 req/s cold, 4+2 req/s
  logs) — унаследованная с Arbitrum эмпирика, под Base **всё ещё не
  переоткалибрована** — отдельный открытый пункт.
- **Nodereal** — URL-паттерн живой, но конкретный ключ упёрся в месячную квоту;
  ждать сброса или новый ключ (уже включён в пулы по решению пользователя).
- **QuickNode** — сознательно пропущен (free tier только 1-мес. триал, не
  провизионирован для постоянного использования).
- **Dwellir×2 getLogs неубедительный** (пустое тело ответа) — не тестировался
  повторно в §2.6. **GetBlock/Zan getLogs-потолок сужен, но всё ещё не
  точный** (2026-08-12: ok@1000, fail@5000 — было "где-то между 1000 и
  9999", сузилось до "между 1000 и 5000", но точное число не найдено) —
  стоит допроверить отдельно (см. §1.5, §1.6, §2, §2.6). Infura/Ankr/
  AllThatNode/dRPC-key latency теперь confirmed через SOCKS-туннель (§2.6) —
  этот пункт для них закрыт.
- **Chainstack WSS и Zan WSS не подключены ни к одному пулу** — оба
  подтверждены живыми (5/5 concurrent + subscribe), но `WS_ORACLE_FALLBACK` —
  одиночный URL, не ротирующийся список; интеграция как второй/третий
  WS-фоллбэк — отдельная задача.
- **Decode-путь для newFlashblocks oracle/competitor-сигналов** — см. §4,
  сознательно не сделано в эту сессию.
- **Ротация/подтверждение Alchemy-ключа И переиспользованных v3-ключей** перед
  серверным деплоем (см. §1, §1.5) — это те же учётки, что уже работают на
  проде Arbitrum, ротация должна быть скоординирована с v3. Chainstack/GetBlock
  новые и независимые — этого риска для них нет.
- **WSS broadcast** — не тестировался в этой сессии (Arbitrum-эра нашла его
  10-300x медленнее HTTP-race; на Base предполагается то же самое, но не
  перепроверено заново).
- **Явное решение по утечке orderflow** — 16-путевой broadcast race отдаёт наш
  raw-tx поток 16 разным провайдерам до включения в блок; план документ прямо
  просил обсудить этот компромисс явно, не по умолчанию — всё ещё не обсуждено.
- ✅ **BlockReq оживлён (2026-08-15)** — пользователь выдал новый keyed-эндпоинт
  (`RPC_BLOCKREQ`, 3M req/mo заявлено). eth_call/multicall ✓, добавлен в
  `rpc_cold_pool` [21]. getLogs ненадёжен ("historical state is not available"
  / timeout выше ~100 блоков) — в `rpc_logs_pool` НЕ включён, только заметка.
  Тот же ключ на Arbitrum (v3 `ARB_RPC_BLOCKREQ`) подтверждён заметно лучше:
  getLogs 10k блоков, добавлен и в cold, и в logs пул там.
- ✅ **Zan/Thirdweb-keyed перепроверены на Arbitrum (2026-08-15)** — тот же ключ,
  что здесь под Base, работает и там (просто другой путь в URL, новый аккаунт
  не понадобился), добавлены в оба пула v3.
