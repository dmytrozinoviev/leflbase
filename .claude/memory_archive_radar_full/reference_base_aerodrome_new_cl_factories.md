---
name: reference-base-aerodrome-new-cl-factories
description: Base Aerodrome CL — кроме SlipStream 0x5e7BB104 и SlipStream-3 0xf8f2eb49 есть фабрики 0x9cb22058 и 0xade65c38 (глубокие пулы с 10.2026); b5b до 05.11 их не видел
metadata:
  node_type: memory
  type: reference
  originSessionId: d5498e3f-cc52-491b-b1ae-cca78705c912
  modified: 2026-11-05T16:38:24.631Z
---

Фабрики Aerodrome CL на Base (все — `getPool(address,address,int24)`, slot0 6 полей, код пула SlipStream):
- `0x5e7BB104…` (slipstream), `0xf8f2eb49…` (slipstream3) — были в `scripts/b5b_discover_pools.py`;
- `0x9CB22058…` (slipstreamN, ~586 пулов) и `0xaDe65c38…` (slipstream2, ~2300) — добавлены 05.11 (NF `eb306e37`), плюс tickSpacing 10.
На новых фабриках с октября 2026 лежат самые глубокие пулы ряда залогов (cbHYPE/USDC $614k vs наш $10k, cbXRP, cbLTC, cbETH, SOL, EURC, LST). Пропуск = «нет маршрута» на крупных позициях.

**How to apply:** при любом новом залоге/проверке маршрутов — сверять наш список пулов с DexPaprika `pools/search?token_address=…&order_by=liquidity_usd` (ловит новые фабрики), а не только с перебором фабрик в b5b. Связано: [[reference-base-dual-cutoff-30s]].
