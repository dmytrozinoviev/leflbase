---
name: project-paid-rpc-hot-path-2026-10-04
description: "Выбор платного RPC для горячего пути v3 (04.10) — критерий R0 STALE_STATE, Chainstack free 9/45 протухших, GetBlock/Ankr 0/17, рекомендация GetBlock Starter $49 + Ankr PAYG"
metadata:
  node_type: memory
  type: project
  originSessionId: 8b8c80e0-07a0-49d1-908f-394371c2cb2e
  modified: 2026-10-04T11:01:34.840Z
---

04.10.2026: документ `liquidation_engine_v4/docs/2026-10-04_PAID_RPC_HOT_PATH.md`. Платный узел нужен только классу «выстрел» (вердикт sim + fresh_reader + nonce), холодные пути остаются бесплатными.

Главный критерий — **R0 согласованность** (свежий номер блока, но `eth_call` по старому состоянию = STALE_STATE), а не латентность. Проба `n4_unlock_state_probe.py` с Ohio: Chainstack free (extra M3) **9/45** (все на 0 мс), publicnode 0/45, **GetBlock 0/17** (лучший импорт, 24 мс), **Ankr 0/17** (21 мс, на 0 мс часто lag). Nodies-ключ 1/7, pokt 11/14.

Рекомендация (после кабинетов Chrome 04.10): **Ankr первым** — ключ прода наш (Default), Freemium 30 req/s + 1M запросов/мес бесплатно → в extra за $0, под шторм PAYG на том же ключе ($20/1M, 1500 req/s, «dynamic regions» — перемерить R0). GetBlock Starter $49 (20 CU/запрос ≈ 4.5M/мес) — запасной; его квота общая с le-base (BASE endpoint). Chainstack Trader node для Arbitrum только lax1/fra1 — отпал; Chainstack free 42% квоты за полпериода (впритык). Allnodes — только хостинг full node $320/мес. Dwellir — новая платформа, старые ключи 403. QuickNode — триал истёк, проверка = $49. До покупки: ≥30 разлоков R0; новые ключи QuickNode/Dwellir/Alchemy-app владельцу → `/home/ubuntu/rpc_candidates.env` (`ENV:CAND_*`, не прод-.env).

**Why:** при N2 (CONFIRM_NEG) отказ Chainstack подтверждается вторым бесплатным; быстрый протухший узел выигрывает гонку именно когда врёт.
**How to apply:** 🔴 горячие узлы делят квоту с фоном (§14): publicnode — attack_window первым/гейты/cold/protocol; Chainstack — WS (там весь расход RU) + receipt; Ankr уже прописан в breakdown/cold/protocol, GetBlock — в logs/sniper_oracle → снятие карантина = узел сам уходит в фон. Решение — механизм `hot_reserved_hosts()` + `[RPC_MAP]` (сессия S2), сессии S1–S12 в §15. План тестов T5–T10 в §13 документа (T8-стенд блокирован anvil). 🔺 `shared.us-east-1.getblock.io` и `rpc.ankr.com` в `config._DEAD_RPC_HOSTS` — роль extra получит ∅, нужен код-деплой (снять карантин). Связано: [[project_paid_rpc_storm_mode_2026-10-01]], [[project_prod_flag_runner_2026-10-03]].

**Статус 04.10 ~12:30 UTC (коммит `bafea76f`):** S1 ждёт пробу T5 на Ohio (старт 11:29 UTC, 240 мин, `/tmp/cand_state_T5_2026-10-04.jsonl`; Ankr, GetBlock, Alchemy=`ARB_RPC_RECEIPT`, Chainstack, publicnode) — разбор после ~15:30 UTC. Пока идёт — доступны S2 (код hot_reserved + `[RPC_MAP]`, нужен при любом исходе), S3 (проба WS/HTTP publicnode), S9 (код `--svr` пробника; прогон после T5 — одна проба на Ohio за раз). S4 сразу после S2; S5–S6 после S1. Сессии владелец начинает в новом диалоге: «сессия SN из 2026-10-04_PAID_RPC_HOT_PATH.md» → читать §0, §14, §15.
🔺 Проверка «проба жива» по ssh: `ps aux | grep "[p]ython3 /tmp/n4_probe"` — `pgrep -f n4_probe_cand` ловит собственную ssh-команду (ложный BUSY 04.10).


**S2 ✅ 04.10 ~12:40 UTC (коммит `dde212c4`, без деплоя):** `ARB_RPC_HOT_RESERVED` (default false) + `config.bg_urls()` в 11 фоновых HTTP-ростерах; `[RPC_MAP] … reserved_on= leaks=` на старте. off = HEAD побайтно (15 ростеров); on (прод-env) → `leaks=0`. `rpc.ankr.com` снят с карантина, но RPC_ANKR явно вычеркнут из breakdown/cold/protocol (иначе утёк бы в фон даже при off); GetBlock вычеркнут из logs/sniper_oracle, карантин остаётся до S7. `SIM_RPC_URLS` НЕ фильтруется (это sim при выключенном E2d). 🔺 RESERVE только при заданном `ARB_RPC_VERDICT_URLS` (пусто → tenderly/pokt горячие и уходят из фона). Режим extra общий на список (раздельного shadow для Ankr нет). Дальше S4 (деплой, тег W3a), S3, S9.

**S9 ✅ код 04.10 ~12:50 UTC (коммит `d5350733`, без прода):** `n4_unlock_state_probe.py --svr` — методы цикла SVR прода (getLogs Dual-агрегаторов по явному U−8…U + цена latest; лог найден → цена на блоке лога). Блок arb1 = `sequenceNumber` фида + **22207817** (сверено по `blockHash`). Классы `LOG_OLD_PX`/`LOG_MISS`/`AT_U_OLD`. Дымовая с ноутбука: 4 разлока, дефектов 0. ⏳ Прогон T6 на Ohio — после конца T5 (~15:30 UTC), команда в S9 документа. 🔺 **S4 отложена владельцем** до приёмки N2 раннером (~09:25 05.10) — не прерывать наблюдение STOP'ом. Сейчас доступна S3; после 15:30 — S1 + запуск T6.

**S5-prep ✅ 04.10 ~14:10 UTC (коммит `d1b93281`, без деплоя):** `ARB_RPC_FRESH_EXTRA_MODES=RPC_ANKR:shadow` / `ARB_RPC_FRESH_EXTRA_CAPS=RPC_ANKR:30000` — режим и квота extra по узлу (пусто = HEAD побайтно); хвост `per_host` в `[RPC_FRESH4]` (≥2 узлов или переопределение); `ShadowGroup`. План раннера `ops/plans/W3_env.json`: RESERVE → ANKR_SHADOW → ANKR_ON. 🔺 S4 (деплой S2+S5-prep) упирается в раннер: после приёмки N2 он сам применит NORETRY (24 ч) — нужен STOP на стыке или ждать ~06.10; решение владельца.

**Раннер с краном HOLD ✅ на Ohio 04.10 13:16 UTC (`6413981c`):** `/opt/radar-ops/HOLD` — текущий шаг принимается, следующий не применяется (STOP замораживает и приёмку, деплой под ним откатывает шаг по PID). Откат раннера: `flag_runner.py.prev-6413981c-before`. ⏰ **До 09:25 UTC 05.10 — `touch /opt/radar-ops/HOLD`**, затем N2 accepted → deploy.sh --tag W3a (S2+S5-prep) → `rm HOLD` → NORETRY на новом коде.

**S3(б) ✅ 04.10 (`ab46e50a`, без кода):** гейты 11/12 (getUserAccountData) и applied-фолбэк (getAssetPrice) — класс «выстрел»; на проде J1 `ARB_GATE_FRESH_READS=true` уже ведёт их через fresh_reader (вердикт + extra, E2d, N2). `_GATE_READ_URLS` и поле `gates=` в `[RPC_MAP]` — лишь запасной список при J1 off. Ничего менять не нужно; J1 не откатывать. **HOLD поставлен на Ohio 04.10 13:20 UTC** — не снимать до деплоя S4.

**S1 ✅ 04.10 15:40 UTC (`1db6eb35`):** T5 29 разлоков; вместе с №1 — 46 (WETH 10). `STALE_STATE` Ankr 0/46, GetBlock 0/46, publicnode 0/46, Chainstack 10/46 (накоплено 15/74, все на 0 мс) → G-R0 пройден, **Ankr принят в S5**. Ankr Freemium: lag на 0 мс 24/46, хвост >60 мс 8/46 (max 144). Alchemy — fail 29/29 (ошибка узла), вердикта нет. **T6 (`--svr`) запущен на Ohio 15:37 UTC, конец ~17:37 UTC** → `/tmp/svr_state_T6_2026-10-04.log` (строки `ИТОГ SVR`, `ДЕФЕКТЫ T6`). 🔺 ssh с `nohup … &` висит до таймаута — добавлять `</dev/null` и не ждать в той же команде.

**T6 ✅ 04.10 17:22 UTC (`559609db`, по 11 разлокам, порог 15 не набран):** старой цены не отдал никто; **pokt `logs_err` 10/11** («toBlock not yet available» при свежем номере) → убрать из `ARB_RPC_SVR_FRESH_URLS` в W3; tenderly rate limit 17/33 с IP Ohio; Ankr 33/33 чисто; publicnode ✅. SVR де-факто = один publicnode → Ankr в SVR (Freemium vs PAYG ~$75/мес) — решение владельца; добор T6 2 ч днём для гейта Ankr.

**W3 план + SVR_NOPOKT ✅ 04.10 (`74fb476f`):** RESERVE → SVR_NOPOKT (`ARB_RPC_SVR_FRESH_URLS=RPC_PUBLICNODE,RPC_TENDERLY`, 180 мин) → ANKR_SHADOW → ANKR_ON. Код N3 уже на проде — шаг только .env, едет с W3 после S4/NORETRY.

**Напоминалка владельцу ✅ 04.10 ~18:10 UTC (`1461aefd`):** `/opt/radar-ops/owner_remind.py`, cron ubuntu `*/10`, лог `/opt/radar-ops/remind.log` — TG «ваш ход» по state раннера (S4/S5/Ankr в SVR/S10/откат/HOLD пропал), ночью 23–09 +03 молчит. Снять: `crontab -l | grep -v owner_remind | crontab -`.

**Готовность к краху (план 04.10, +03):** 05.10 после 12:25 S4 → NORETRY до ~06.10 13:00 → S5 (W3) → RESERVE ~16:00 → SVR_NOPOKT ~19:30 → ANKR_SHADOW → **ANKR_ON 07.10 ~20:00 = целевая конфигурация** → принят по таймеру 08.10 → S10/S6 после первого краха. До 08.10 с движком только S4/S5 + ответ «Ankr в SVR»; не деплоить/не рестартить/не трогать .env/не гонять нагрузочные пробы на Ohio. Таблица — «Где мы сейчас» в доке.

**S4 ✅ 05.10 10:22 UTC (тег `prod-2026-10-05-W3a`, v3 = `1461aefd`, деплой с ветки base/br1-review @3a2c155d):** S2+S9+S5-prep+HOLD/owner_remind/W3_env на проде, флаги off; +10 мин чисто, `[RPC_MAP] reserved_on=False leaks=…publicnode` (при off утечки перечисляются — норма, `leaks=0` ждём в RESERVE). N2 принят 09:26 без событий (races=0, fire_req=0 за 24 ч — польза N2 не доказана). `HOLD` снят 10:32:56 → NORETRY applied 10:33:00 → приёмка ~06.10 10:33 UTC → «сессия S5» (`install.sh plans/W3_env.json`). Прод-теги в origin не пушатся.

**S5 ✅ запущен 06.10 10:38 UTC:** W2d_env завершён (NORETRY принят 10:33, без событий). `install.sh plans/W3_env.json --arm`; RESERVE applied 10:38:45 (рестарт), `[RPC_MAP] reserved_on=True leaks=0`, traceback 0. Дальше раннер сам: SVR_NOPOKT (3 ч) → решение владельца «Ankr в SVR?» → ANKR_SHADOW (24 ч) → ANKR_ON ≈ 07.10 ~16:20 UTC = готовы к краху. Не трогать движок до 08.10.

**06.10:** SVR_NOPOKT принят; ANKR_SHADOW applied ~15:41 UTC, приёмка 07.10 15:41:55 → ANKR_ON ~15:50 UTC. Владелец: «Ankr в SVR?» — **нет** (Freemium не вмещает ~125k/сутки SVR, PAYG $75/мес постоянно дорого, T6 11<15). Не доказано про Ankr: 24 ч каденции (тень), ёмкость T3, Premium-пул T5b, победы в гонке (событие).


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🎯 [Платный RPC горячего пути 04.10: S1 ✅ Ankr/GetBlock 0/46 (Chainstack 10/46) → Ankr; T6 ✅ pokt вон из SVR (шаг SVR_NOPOKT в W3, 74fb476f); TG-напоминалка owner_remind на Ohio (1461aefd); S4 ✅ 05.10 10:22 UTC (W3a); NORETRY ✅ 06.10; S5 ✅ W3_env запущен 06.10 10:38 UTC (RESERVE leaks=0) → SVR_NOPOKT ✅, ANKR_SHADOW с 06.10 15:41 → 🔴 ЛОЖНО откатан раннером 07.10 02:01:36 в крах ETH (traceback=непрочитанный TimeoutError гонки sim) → S5b 8cf7b866 (_drain + раннер traceback_unretrieved_timeout не регрессия) деплой prod-2026-10-07-S5b 05:34 UTC, план W3b_env: ANKR_SHADOW ≈05:44 (3 ч) → **ANKR_ON ≈ 07.10 08:55 UTC = готовы к краху**; открыто: откат раннера рестартует движок посреди рынка; «Ankr в SVR?» — НЕТ (06.10, вернуться после краха+S6, вариант M7) → S10/S6 после первого краха](project_paid_rpc_hot_path_2026-10-04.md)
