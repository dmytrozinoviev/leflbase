---
name: project-v3-rpc-revision-2026-09-27
description: RPC-ревизия v3/Ohio ЗАКРЫТА 28.09 — A1–A6 приняты (12.3 ч: 41→19.5 req/s, chainId 18→0, CPU 16→12.5%), хотфикс 545266f6 на проде 05:21 (oracle_tx/SVR возврат к голове)
metadata:
  node_type: memory
  type: project
  originSessionId: a221961f-b457-4899-b920-ce227af60758
  modified: 2026-09-27T16:02:18.772Z
---

Ревизия RPC Arbitrum-движка по образцу le-base R0–R8. Документ:
`liquidation_engine_v3/docs/2026-09-27_RPC_REVISION_V3.md`, проба `liquidation_engine_v3/scripts/rpc_probe_prod.py`
(запуск через stdin на Ohio, есть `--soak VAR --hz N`).

Главное из A0 (только код + локальный прогон):
- 🔴 `sniper_oracle.oracle_logs_loop` берёт адреса ПРОКСИ Chainlink → 0 событий (агрегаторы — 214 за 20k блоков),
  ~8 req/s впустую с 06.06. План — выключить флагом, не чинить (был бы второй 4-Гц поллер как в le-base R8).
- 🔴 `arb1` CDN первым/единственным почти у всех путей — нагрузка на проде не измерена (`logs/rpc_profile.json`).
- Те же 8 ключевых мертвы, что 24.09; карантина по хосту в v3 нет. `arb1-sequencer` send-only, но в кандидатах чтения price_worker.

A0b (замер с прода, §1b): arb1 держит 29 req/s без системных 429 (гипотеза «arb1 = base.org» опровергнута);
перегружен Tenderly (11.8 req/s, почти всё от attack_window); eth_chainId 18 req/s = 44%, парой к каждому eth_call;
13:00 27.09 warm-пул HOT прошёл весь каскад до мёртвых. Решение пользователя: oracle_logs_loop — выключить флагом.

**Why:** «до» для A1–A6 снято на коде b15466f8 (22 ч без рестарта) — после общего деплоя сравнивать с §1b.5.
**How to apply:** A1 код готов 27.09 (2350bdfa, флаг ARB_ORACLE_LOGS_LOOP дефолт false, ждёт общего деплоя); A2 код готов (карантин по хосту, AllThatNode оставлен — квота); A3 код готов 47a235b2 (патч ValidationMiddleware web3 v7 — 2× chainId на eth_call; attack_window publicnode→blastapi→dRPC-key→Tenderly по soak; warm/SVR резерв); A4 код готов 34f69bb6 (гейты 11/12 _gate_eth_call, price_worker без sequencer, oracle_tx repick); A5 код готов (services/ws_rotator, SVR newHeads/burn/uni/borrow); A6 код готов 7001e69b (маска ключей в core/logger, [RPC] строка, RPC_MAP §0 из кода). СЛЕДУЮЩЕЕ — общий деплой A1–A6 по чек-листу §2.1 документа, по «да» пользователя; приёмка по §1b.5 через ≥2 ч. Всё ждёт ОДНОГО общего деплоя на Ohio. Чтение прода — вне auto mode.
Связано: [[project-le-base-rpc-revision-2026-09-27]], [[project-s26-rpc-revision-2026-09-24]].

Факты 27.09: Chainstack v3 — отдельный аккаунт (орг. LEFL, 1 узел), не общий с le-base. Infura: раньше ОДИН ключ 4db6a5… на оба
движка; теперь v3 645b55…, le-base 2a575e… (секрет не требуется), .env на обоих хостах обновлены с бэкапами; le-base
перезапущен 16:34 (Infura в пулах, 0 ошибок); Ohio — подхватит при общем деплое.

Деплой 27.09 16:53:47 UTC. Первые 300 с: 41.16 → 22.73 req/s, eth_chainId 18.27 → 0.02/s, ключей в журнале 0.
Найден дефект A4: repick oracle_tx через score-выбор logs-пула застревал на Tenderly (score arb1 после 429 не
восстанавливается) — хотфикс 493f89d2 (get_head_logs_w3, по порядку), НЕ задеплоен (правило 2 ч, не раньше ~18:54).
Урок: score-выбор без «исследования» никогда не вернёт упавшего лидера — возврат к голове делать по порядку списка.

Приёмка 28.09 05:15 (окно 12.3 ч на 7001e69b): 41.16 → 19.52 req/s, TCP 6.4 → 1.7/с, host TX/RX −10/−27%, CPU 16 → 12.5%,
ключей и мёртвых хостов 0. Приёмка нашла второй дефект того же класса: SVR HTTP-ротация только вперёд (6.5 ч на Tenderly).
Хотфикс 545266f6 (тег prod-2026-09-28-RPC-A4-hotfix) на проде 05:21:06: oracle_tx на arb1, SVR вернулся за 62 с.
Открыто: repick oracle_tx живьём ещё не срабатывал (проверить при первом 429 arb1 в logs-пуле); теги prod-* не запушены.
