---
name: feedback-v3-rpc-lava-dead-quarantine
description: v3/Arbitrum — arbitrum.lava.build мёртв (410 Gone) с 28.08; карантин _DEAD_RPC_URLS портирован в v3, WARM→Tenderly, WS_ORACLE→publicnode
metadata:
  type: feedback
---

`https://arbitrum.lava.build` (и его `wss://…/websocket`) отдаёт **410 Gone** на любой метод
непрерывно с **2026-08-28 09:06 UTC**. Обнаружено 2026-08-31 при разборе пролива.

Он сидел одновременно в `ARB_RPC_WARM` (это ещё и broadcast-путь [2]), `ARB_WS_ORACLE` и
`ARB_RPC_LAVA` (PRIMARY в `rpc_cold_pool`/`rpc_logs_pool`/`rpc_protocol_pool`,
`position_breakdown_worker`, `sniper_oracle`, `attack_window_refresh_worker`).

**Why:** трое суток ~165k строк ошибок/сутки; `COMPOUND_WS` и `MORPHO_WS` (их WSS берётся из
`WS_ORACLE`) не поднимались ВООБЩЕ; свип near-liq позиций p90 15.3s и 480 «sweep exceeded 10s»
за 3 часа. Сам пропуск ликвидации 30.08 это не вызвало (там был Atlas), но деградация реальная.

**How to apply:** карантин `config._DEAD_RPC_URLS` + `_rpc_env()` портирован из le-base в v3
(коммит после 2026-08-31): мёртвый URL из `.env` откатывается к живому дефолту, пулы фильтруют
пустое. Единственное место с голым присваиванием было
`attack_window_refresh_worker._PRIMARY_URL` — там теперь явная цепочка Lava→Tenderly→arb1
(и её зеркало `rpc_protocol_pool._ATTACK_URL_CANDIDATES`).
Новые значения (только бесплатные, Alchemy трогать нельзя — платный):
`ARB_RPC_WARM=https://arbitrum.gateway.tenderly.co` (p50 155ms, MC ✓, getLogs 500k ✓),
`ARB_WS_ORACLE=wss://arbitrum-one.publicnode.com` (гонка 7 бесплатных WSS с Ohio: выиграл
338/363 блоков, лаг p50/p90 = 0ms; Chainstack +15ms, dRPC +106, Dwellir +168/p90 1435, ZAN +291).
`ARB_WS_ORACLE_FALLBACK` тоже снят с платного Alchemy → Chainstack в `.env` (2-е место
в гонке, +15ms), дефолт в коде — бескючевой `wss://arbitrum.drpc.org` (URL с ключом в
исходник не зашиваем). Пока primary лежал 3 суток, price/oracle WS молча сидели именно
на Alchemy и жгли CU — вот зачем фолбэк тоже должен быть бесплатным.
После рестарта: 0 ошибок 410, свип p90 3.3s, «sweep exceeded» = 0. Коммит `f33e39f3`.
Ревалидация дешёвая — `eth_chainId` должен вернуть `0xa4b1`.
Тот же класс бага уже был на Base → [[feedback-le-base-rpc-lava-dead-quarantine]].
