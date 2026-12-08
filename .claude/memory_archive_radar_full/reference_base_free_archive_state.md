---
name: reference-base-free-archive-state
description: Архивное состояние Base (getCode/getBalance/nonce на любом блоке) бесплатно у drpc, mainnet.base.org, blastapi, Tenderly; publicnode требует токен
metadata:
  type: reference
---
Проверено 29.10.2026 (W2 H2): `base.drpc.org`, `mainnet.base.org`, `base-mainnet.public.blastapi.io`, `base.gateway.tenderly.co`
отдают `eth_getCode`/`eth_getBalance`/`eth_getTransactionCount` на старых блоках (бинпоиск возраста — ≈26 вызовов). publicnode:
«Archive requests require a personal token». Blockscout Base — за Cloudflare; Etherscan v2 free и Routescan Base не дают.
S9 (28.10) писал «архива Base нет» — устарело. Дата первой tx на Arbitrum/Robinhood через drpc — HTTP 400 на бисекции.
Связано: [[project-w2-h2-young-arb-operators-2026-10-29]].
