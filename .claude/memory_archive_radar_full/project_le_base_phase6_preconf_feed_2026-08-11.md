---
name: project-le-base-phase6-preconf-feed-2026-08-11
description: "le-base Phase 6 подсессия 2/2 — Flashblocks-WS недоступен, preconf-фид на HTTP pending даёт ~2с форы; попутно два бага слепого лог-детекта оракула на Base"
metadata: 
  node_type: memory
  type: project
  originSessionId: 404641a8-0e09-467c-ad3a-cefe3b75660a
  modified: 2026-08-11T20:31:37.896Z
---

2026-08-11, `liquidation_engine_base/` (Phase 6 подсессия 2/2, коммит `fe41d760`).

**Flashblocks-WS на бесплатном контуре не существует** — проверено живьём:
`wss://mainnet-preconf.base.org` → HTTP 405 на upgrade (mainnet и sepolia), dRPC →
`Unsupported subscription (code 23)` на `eth_subscribe(["newFlashblocks"])`; доки Base:
«public Base endpoints are HTTP only, WS — через keyed-провайдера». **Работает вместо
него:** тот же хост по HTTP, тег `pending` = состояние текущего flashblock'а
(`eth_getLogs{fromBlock:"pending"}` с фильтрами работает; нужен браузерный User-Agent,
иначе Cloudflare 403 — [[feedback-web3py-hex-and-cloudflare-gotchas]]).

**Замер выигрыша:** 8 раундов оракула за 25 мин, все 8 видны в preconf на **1.69–2.91 с
раньше** запечатанного блока (среднее ≈2.05с ≈ целый блок Base). Ноль «увидели в pending,
в блок не попало».

**Два бага, из-за которых лог-детект оракула на Base был слеп** (оба существовали и на
Arbitrum, но там их прикрывал `oracle_tx_worker`):
1. `oracle_logs_loop` фильтровал `AnswerUpdated` по адресам **прокси**, а событие эмитит
   **агрегатор** — на окне 1000 блоков прокси-фильтр дал 0 логов, агрегаторный 4.
2. `toBlock = head − 4` (запас под soft-блоки CDN arb1, ~1с) на 2-секундных блоках Base =
   **8 секунд** слепоты подтверждения. Заменено на `toBlock = head` + перекрытие 2 блока и
   дедуп по `(symbol, round_id)`.

**Структурное ограничение Base:** из 12 фидов whitelist'а `AnswerUpdated` эмитят только
**3** — WETH, tBTC(=BTC/USD), AAVE. Остальные (cbETH, wstETH, weETH, wrsETH, EURC, LBTC…)
— Aave capped/composite адаптеры: `aggregator()` реверта, событий нет вообще. Для LST
частично закрыто композитом (ratio × WETH), для EURC/LBTC — дыра. Не путать со случаем
«RPC не ответил»: первый живой прогон записал 5 здоровых фидов в адаптеры из-за 429/521,
резолвер теперь разделяет эти классы.

Подробности и что осознанно не сделано — §6.3-B в
`liquidation_engine_base/docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md`.
Дальше по плану: Phase 6.5 (RPC-карта, там же зафиксировано что `RPC_WARM`=llamarpc
мёртв — Cloudflare 521) и Phase 7 (контракт + Aerodrome SlipStream).
См. [[project-le-base-arbitrum-decoupling-plan-2026-08-04]],
[[project-le-base-phase6-flashblocks-oev-research-2026-08-11]].
