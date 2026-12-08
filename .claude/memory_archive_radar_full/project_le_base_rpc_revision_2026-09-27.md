---
name: project-le-base-rpc-revision-2026-09-27
description: "Ревизия RPC-пула le-base после переезда на Lightsail 27.09 — 10 из 20 провайдеров мертвы, morpho_attack мёртв с 28.08, oracle-логи жгут квоты по очереди"
metadata:
  node_type: memory
  type: project
  originSessionId: 2aab17d2-4d88-4a85-943d-b77c89518f19
  modified: 2026-09-27T10:27:58.199Z
---

Ревизия 27.09 (лог 06:52–10:17 UTC + замер с прода `100.60.101.139`, Alchemy не трогали). Код `c142e306`.

- **Мертвы 10 из 20** провайдеров пулов: Ankr 401, Thirdweb-key 401, BlockPI 402, Tatum 402, Dwellir×2 403, BlockReq 403, AllThatNode 429 (квоту выжег наш oracle-луп), Nodereal 429, 1rpc лимит, Thirdweb 429. Lava пуст. Живы: base.org, preconf, publicnode, Chainstack, dRPC-key, GetBlock (квота плавает), Infura, blastapi, dRPC, Tenderly (+Zan, медленный, ~1 с).
- 🔴 **`morpho_attack` (near-liq HF<1.1, каденция 8 с) мёртв с 28.08**: `_ATTACK_URL_CANDIDATES=[RPC_LAVA(пуст), RPC_NATIVE]` → только base.org; base.org пропускает **2 тяжёлых aggregate3 подряд, третий = 429** (замер seq15: base.org 2/15, publicnode 15/15, Chainstack 15/15, blastapi 14/15). Проход = 1+N вызовов → каждый 8-с проход обрывается (ровно 75 строк `[RPC_PROTOCOL_POOL] base.org error` за 10 мин). Ошибка глотается, rotate возвращает тот же узел, лога нет.
- 🔴 `oracle_logs_loop` (sniper_oracle, 4 Гц getLogs): в пуле 4 мёртвых из 7; обходит их по одному (19 с слепоты 07:17), выжег AllThatNode за ~2 ч 19 мин, в 09:40:10 сел на base.org → **в ту же секунду** начались сбои `[FLASHBLOCKS]` по всем 3 источникам (~6/мин). Гипотеза: preconf и mainnet.base.org делят бюджет на IP (доказано только совпадением по времени).
- Протокольный пул упирается в свой троттлинг 3 rps (`throttle_wait`≈окно, цикл admission 44–56 мин), в голове (первые 4 живых) Tenderly/blastapi/dRPC, которые отдают 429; лучшие Chainstack/dRPC-key стоят на 8-м и 15-м месте.
- SVR scheduler держит base.org по 4 req/s; `applied_fired=0 / timeouts=53/53` — проверка «цена применилась» идёт через AaveOracle, которого нет у Morpho-фидов (это логика, не RPC).
- Alchemy всё ещё в `.env` (`WS_ORACLE`, `RPC_RECEIPT`) → ~25 с без WS цен на каждом старте. В journald пишутся полные URL с ключами (Ankr/BlockPI/Thirdweb).

План по сессиям R1–R7: `liquidation_engine_base/docs/2026-09-27_RPC_REVISION.md`, замер — `scripts/rpc_probe_prod.py`. 🔴 Alchemy не используем (решение пользователя) — но пустой `WS_ORACLE` в `.env` молча выключает `price_feed_loop` (sniper_oracle:1399) и супервизор `morpho_ws` (main.py:1000): сначала код (R4), потом `.env`.

**Прогресс 27.09 (код, НЕ задеплоен — общий деплой после R7):** R1 `0cadad2f`, R2 `5669625d`+`837fa476`, R3 `db45ecbe`, R4 шаг 1 `f1bd2623` (Alchemy-хост в карантине R3 → переменные пусты даже со старым .env; .env чистить — шаг 2, по «да»), R5 `7bd9b73e` (ступени RPS — env после деплоя), R6 `e271ba0d`, R7 `b3f93d03` (services/url_mask, строка `[RPC]` из services/rpc_health, RPC_MAP_BASE.md §0 снят из кода). R8 `8da58fbd` (хвост: oracle_tx_worker — второй 4-Гц поллер — на порядке/кулдаунах лупа; logs-пул без base.org, cold — base.org в хвост; soak blastapi ≈15 req/s — 8896/8897). **ЗАДЕПЛОЕНО 27.09 12:26:37 UTC (`8da58fbd`).** Приёмка 10 мин: FLASHBLOCKS poll error 79→0, attack failed 100%→0%, base.org в логе 0, ключей 0. Не на хосте: `bc64d2ff` (строка [RPC] печаталась каждый проход — ехать со следующим рестартом). R4 шаг 2 (.env) сделан 12:56 (бэкапы .env.bak.20260927_125631_*). 🔴 Квота Chainstack: Developer 3M RU/мес, 44% к 27.09, extra выключен, бюджет ≈121k/сут; после R1–R8 оценка 95–140k/сут — на грани, ступени RPS R5 невозможны; замену Chainstack в голове пула искали замером 13:19 — нет (Tenderly 429, blastapi на пределе, dRPC-key 429 на всплесках), код не меняли. **Следующая сессия 28.09: чек-лист в `2026-09-27_RPC_REVISION.md` §4a** (факт RU Chainstack за 28.09 vs 121k/сут, steady state, 429 blastapi, probe через 24 ч). Осталось: 2 ч steady state (cycle/admission), blastapi 4×429/10 мин — следить. 🔴 Найдено: `price_worker._RATIO_CONTRACTS` — 0 байт кода на Base по всем 3 адресам (ratio-guard не работал никогда). Открыто (RPC_MAP_BASE §0.2): confirm-цепочка (eth_call@pending) ещё на base.org/publicnode. Итог: oracle-луп и SVR → blastapi (4 Гц чисто, вместе 3194/3194), sentinel/attack/preconf-фолбэк/WS → Chainstack (⚠️ квота Chainstack — проверить до ступеней RPS), confirm-цепочка `morpho_gate` не тронута (eth_call@pending не проверен). publicnode на фильтрованном getLogs(pending) — ReadTimeout 20/20. Лаг: луп стартовал с пустой картой агрегаторов на 5 мин — исправлено.

**Why:** RPC_MAP_BASE.md (12.08) устарела; с переездом IP новый, но причины не в IP.
**How to apply:** перед правками пулов сначала перезамерять тем же способом (probe с прода, без Alchemy); см. [[feedback-probe-the-path-not-the-chain-id]], [[project-s26-rpc-revision-2026-09-24]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🟡 [le-base RPC-ревизия 27.09: R1–R8 ЗАДЕПЛОЕНО 27.09 12:26, preconf-ошибки 79→0; 28.09 → чек-лист §4a ревизии; луп/SVR → blastapi, Chainstack — квота?](project_le_base_rpc_revision_2026-09-27.md)
