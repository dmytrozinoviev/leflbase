---
name: reference-morpho-hf-onchain-script
description: Скрипт liquidation_engine_base/scripts/morpho_hf_onchain.py — реальный HF заёмщиков Morpho Base по цепи, p_liq, приз; сверка книги движка
metadata:
  type: reference
---

`liquidation_engine_base/scripts/morpho_hf_onchain.py` (30.10, локально, нужен `cast`):
`python3 scripts/morpho_hf_onchain.py [--market <id>] [--rpc <url>] [--block <n>] <borrower> ...`
- По умолчанию рынок cbBTC/USDC `0x9103c3b4…`, RPC publicnode, блок latest; `--block` — HF в прошлом блоке (N* раунда).
- Печатает HF, долг, залог, p_liq (цена залога при HF=1), приз = долг × (LIF−1), «⚠️ ПОД ВОДОЙ», итог.
- Долг без начисления процентов с lastUpdate (занижен на доли bps). Приз сходится с `[SVR_SHOT] would fire` до доллара.
- Адреса заёмщиков брать из журнала le-base (`would fire`, `live skip hf_round_ge_1`).

Когда: пуш «Наш раунд»/крупный приз без ликвидаций — сверить книгу с цепью; «кто под водой / насколько близко». Повод — [[project-le-base-sib-phantom-our-round-2026-10-30]].
Для eth_getLogs без адреса publicnode не годится — tenderly/blastapi; drpc free отказывает даже на малых диапазонах.
