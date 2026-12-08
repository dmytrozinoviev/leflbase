---
name: reference-base-preconf-no-getlogs
description: mainnet-preconf.base.org режет eth_getLogs (429 -32011 на 100%), getBlockByNumber pending работает; pending getLogs с флешблоком — blastapi и шлюз Tenderly
metadata:
  type: reference
---
Проверено 15.10.2026 с le-base: `mainnet-preconf.base.org` и `mainnet.base.org` на `eth_getLogs` (fromBlock/toBlock pending) отвечают `429 {"code":-32011,"message":"request limit reached"}` всегда — даже раз в секунду с 5 адресами; `eth_getBlockByNumber("pending")` — 200. Pending getLogs с учётом флешблоков (pending − latest = 1) отдают `base-mainnet.public.blastapi.io` и `base.gateway.tenderly.co`; nodies — pending = latest (без флешблоков), 1rpc отстаёт на ~16 блоков, publicnode/drpc/llama/omniatech — блок/таймаут/403/521. Официальный push-поток флешблоков — `wss://mainnet.flashblocks.base.org/ws` (brotli, сырые tx без логов). Связано с [[project-le-base-confirm-pool-deadlock-2026-10-15]].
