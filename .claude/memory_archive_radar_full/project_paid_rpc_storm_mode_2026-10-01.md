---
name: project-paid-rpc-storm-mode-2026-10-01
description: "v3 01–02.10 — платный RPC/шторм: M0–M3 ✅ (Chainstack = свежий №4, код c36f9c71 off); M4 ✅ 02.10 стенд: лимиты денег не стоят, смерть publicnode −58% из-за слепоты SVR-планировщика (SPOF), extra не лечит; фикс прогрева a8109805; M4b ✅ 02.10 (7a5a1c99, ARB_SVR_RPC_FAILOVER off): D′ 79/93 ≈ A; следующая M5"
metadata:
  node_type: memory
  type: project
  originSessionId: b18dee06-39e7-40dc-8cc3-c23ca68fcc7e
  modified: 2026-10-01T14:20:03.249Z
---

Документ `liquidation_engine_v4/docs/2026-10-01_PAID_RPC_STORM_MODE.md` (01.10, без кода). Повод — предварительный L3 «каскад»:
в пиковую минуту 68% запросов выстрела → 429, 20% «не знаю» (порог L4 5%); CPU не узкое место.

- Alchemy отсеян **по свежести, не по задержке**: free-ключ с Ohio p50 24 мс, но на голове 25% (−1 блок в 74%, E2d 29.09).
  Память владельца «Alchemy не подходит по задержкам» — неточна.
- Настоящий PAYG: dRPC $6/1M (крипта, предоплата), Alchemy $0.525/1M CU (Usage Limit), Ankr $20/1M, QuickNode x402 $0.001/запрос.
  Подписки-потолки: Chainstack Growth $49 (250 RPS), QuickNode Build $49, Dwellir $49; Infura — дневная квота, в шторм кончится.
- Шторм стоит $3–10 на PAYG против $15–21k краха → выбор по свежести ≥95% → p50 ≤30 мс → ≥50 батч/с.
- Этап 0 (бесплатно): free-ключи Chainstack/Infura/dRPC в .env прода по свежести не мерили ни разу → `e82_sim_head_lag_probe.py --nodes`.
- Рекомендация: платный всегда в классе «выстрел» (в тишине он пуст ≈ $0) + шторм-режим для переноса фона и бюджета.
- Grove (Pocket) закрывается — следить за `arb-pokt.nodies.app`.

**Why:** решение S26 «платных не используем» принималось по тишине; крах на 1 vCPU его опровергает.
**How to apply:** рабочая сессия — §5 (замеры) → §7 (PR0–PR6). Капканы: `_is_paid_rpc` молча откатывает Alchemy; `svr_apply`
тоже читает `SIM_RPC_URLS_FRESH` (нужен отдельный `RPC_PAID_FRESH`); агрессия капается 10 мин — не триггер «держать».
Связано: [[project-v3-review-round6-2026-10-01]], [[feedback-alchemy-quota-exhausted-free-rpc-faster]], [[feedback-probe-the-path-not-the-chain-id]].

**M0 (01.10 ~17:30 UTC) — план §11 заменяет §7.** Итог L3: «не знаю» 8.9–12.8%, но по деньгам 0 (87/93 = без лимитов). Однако
CAS шёл **без соперника и с L2 off** → открыто (стенд M4: матрица a–f с adversary B, L2 on, «publicnode мёртв»). Прод после L1:
fire_req=0, фон на свежих 0.1–0.4 req/s (L4 увёл его на blastapi) → шторм-режим (M7) понижен в условные. Новые капканы:
`SIM_PARALLEL_FRESH=3` срезает 4-й узел в sim; `SIM_RPC_URLS_FRESH` зашит в код; dRPC-key в ростерах фона (туда L4 уводит фон
в каскаде). Порядок: M1 свежесть всех ключей (.env прода — 14 keyed/free) → M2 ёмкость с ноутбука → M3 роль `ARB_RPC_FRESH_EXTRA`
→ M4 стенд → M5 окно 3 (тень → по событию). Платные (M6) — только если G0 «никого свежего».

**M1 (01.10 17:30–17:45 UTC, коммит `1439fc3e`)** — свежесть 16 узлов с Ohio, $0. На голове: GetBlock 99.8% (24 мс), Chainstack
98.5% (23 мс), publicnode 97.8% (контроль = E2d), tenderly 96.9%, Ankr 93.9% (резерв). Отпали: dRPC-key/dRPC 0.2% (агрегатор,
всегда −1 блок), Infura 13.5%, blastapi 26%. NodeReal/Tatum — без батча; Dwellir×2/BlockReq/thirdweb мертвы (перевыпуск — владелец).
🔺 Карантин `config._DEAD_RPC_HOSTS` устарел: Ankr и GetBlock ожили — для GetBlock роль extra в M3 должна обойти карантин;
GetBlock free уже кончался в сентябре (постоянный фон на нём нельзя). Пробник: `e82 … --nodes ENV:ARB_RPC_X --no-quarantine`.
Soak 30 мин на Ohio `nohup` → `/tmp/m1_soak.txt` (19:40–20:10 UTC) — дописать в §11 документа. Далее M2 (ёмкость с ноутбука).

**M2 ✅ 01.10 18:05 UTC (ноутбук, $0):** Chainstack free держит 10/с 100%, 12/с 99.9%, 20/с 96.5% → **4-й свежий = Chainstack** (G3 пройден).
Лимит Chainstack = `-32005` в ЭЛЕМЕНТЕ батча при HTTP 200; движок fail-closed, но считает это `err`, а не `429` → правка в M3.
**GetBlock free отпал по квоте**: 50k CU/сутки ≈ 1 500 батчей → `402 Out of CU` (soak M1 у GetBlock = 402 из-за M2, не деградация).
Квота Chainstack 3M RU/мес делится с WS прода — владельцу проверить расход в кабинете. Далее M3 (код роли extra).

**M3 ✅ 01.10 (c36f9c71, не выкачен):** `services/fresh_extra.py`, `ARB_RPC_FRESH_EXTRA=RPC_CHAINSTACK` + `_MODE=off|shadow|on`.
fresh_reader / sim (3+extra) / nonce; svr_apply только за `_SVR`; фон на extra → RpcShed; DEGRADED по квоте 150k/сутки,
frozen, ошибкам, отставанию; строка `[RPC_FRESH4]` всегда; `-32005` в элементе батча теперь 429. Для M5: на проде сначала
shadow ≥ 24 ч (lag0 ≥ 95%, frozen=0, `would_rescue` — главная метрика), потом on. Следующая — M4 (стенд, гейт G1).

**M4 ✅ 02.10 (стенд L3, коммиты a8109805 + 68077741):** соперник на всех 93 целях через 2.5 с (не «B 30%» — тот бьёт мгновенно,
ничего не меряет). A без лимитов 75/93 $30.7k; B лимиты 73 $29.8k (b ≈ a); **D publicnode мёртв 52 $12.8k (−58%)** — выстрелы на тик
позже, т.к. **SVR-планировщик слепнет без publicnode** (scheduled=0, pre-seed 0/8, ротаций 0, svr_applied_unknown 211) — publicnode
голова цикла SVR (G2 SVR_FRESH_READS, svr_apply_scheduler.py:1645), на 403 цикл встаёт. E (D + Chainstack on) «не знаю» 83→18, но
денег не вернул. G1 = «страховка» → **M4b: SPOF SVR-цикла** (приёмка — повтор D/E, svr_applied_unknown=0). Баг M3 исправлен:
прогрев брал голову после ответа → ложный DEGRADED без выхода (без a8109805 тень M5 катить нельзя). pokt (свежий №2) на голове
70–80% (soak). Побочно: кулдаун sim-реверта на границе применения попутного актива стоит цели (0x4c2f4042, B) — в ревью.

**M4b ✅ 02.10 (код 7a5a1c99 флаг `ARB_SVR_RPC_FAILOVER` off, док 03d55f3d):** слепоту SVR без publicnode давали 4 механизма —
ротация только на 429/timeout, чтения цены глотали ошибку, **web3 7.x HTTPProvider повторяет вызов 5× (≥1.9 с на мёртвый узел)**,
возврат к голове A4 вслепую. Стенд: D′ 79/93 $32.3k p50 1.7 (D 52 $12.8k; A 75 $30.7k), svr_applied_unknown 211→0; E′ (+extra on)
72 $29.4k. В M5 катить ОБА: тень extra + `ARB_SVR_RPC_FAILOVER=true`. Побочное для ревью: повторы web3 по всему движку
(eth_sendRawTransaction тоже в allowlist web3). Тестовый стенд H5: хеш tx `bytes([b%256])` повторяется каждые 256 блоков —
для прогонов > 60 с нужен уникальный хеш, иначе дедуп «теряет» логи.

**M5 шаг 1 ✅ 02.10 18:41 UTC (окно 2a, код 03d55f3d, тег prod-2026-10-02-W2a):** код M3/M4b на проде, флаги off; в том же окне
ARB_K2_SAME_PASS=true + ARB_FEED_CONN_RACE=true. 🔺 tenderly с Ohio 130 мс > бюджета sim 60 мс; pokt (публичный Nodies) 429 при
≥ 2 req/s с IP → в шторм живой свежий sim-узел ОДИН (publicnode) = сценарий D стенда. Шаг 2 (только .env + рестарт):
ARB_RPC_FRESH_EXTRA=RPC_CHAINSTACK, ARB_RPC_FRESH_EXTRA_MODE=shadow, ARB_SVR_RPC_FAILOVER=true — ждёт решения владельца
(план — окно 3, довод — раньше). Часы ноутбука 02.10 отставали на 3 ч — время сверять по `date -u` прода.

**M5 шаги 2–3 ✅ 02.10 18:57 UTC (решение владельца — сразу on, без тени):** ARB_SVR_RPC_FAILOVER=true + Chainstack extra on.
+5 мин чисто (lag0 100%, node_err 0). Открыто: приёмка по событию; pokt — бесплатный ключ Nodies (владелец); tenderly 130 мс → заменить в sim.


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🟡 [Платный RPC/шторм: M0–M4b ✅ — Chainstack свежий №4; M4b 7a5a1c99 ARB_SVR_RPC_FAILOVER снял SPOF SVR на publicnode (D′ 79/93 ≈ A); M5 шаг 1 = окно 2a 02.10 18:41 (03d55f3d), флаги off; tenderly/pokt слабы → свежий sim-узел один; M5 ВКЛ 02.10 18:57 — FAILOVER + Chainstack on](project_paid_rpc_storm_mode_2026-10-01.md)
