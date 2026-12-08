---
name: reference-base-eth-call-pending-snapshot
description: "Base (с ≤04.10.2026): eth_call@pending = снимок раз в 5 блоков (0–5 блоков старше latest) у ВСЕХ узлов, включая mainnet-preconf; getBlockByNumber/nonce на pending честные"
metadata:
  node_type: memory
  type: reference
  originSessionId: 28164160-7d24-4578-9913-b0e49b444a70
  modified: 2026-10-05T05:31:17.657Z
---

Замер BR2a-1 (04.10, 150 мин, 40 раундов SVR) + прямая проверка 05.10 с Lightsail le-base:
- `eth_call(..., "pending")` исполняется на **снимке состояния, который обновляется раз в 5 блоков (~10 с)**
  (block.number в вызове: 131→136→141→146 при latest 134…148) — у mainnet-preconf.base.org, mainnet.base.org,
  publicnode, Infura, Tenderly, blastapi, dRPC-key одинаково. После блока применения SVR N* ответы pending
  со СТАРОЙ ценой 53–57% на 0.3–4 с; `latest` — 100% новая цена уже на +0.3 с, STALE 0.
- `eth_getBlockByNumber("pending")` — настоящий флешблок (L+1, tx растут внутри блока).
- `eth_getLogs(pending,pending)` — логи нескольких блоков (от снимка до pending) → нужен дедуп.
- `eth_getTransactionCount(addr,"pending")` — честный (≥ latest), nonce-пути не затронуты.
- 01.09 было иначе (eth_call@pending давал N+1) — поведение узлов Base изменилось между 01.09 и 04.10.

Следствие для le-base: голова confirm `preconf*@pending` (162/164 вердиктов на проде) читает старый снимок,
а «здорова» с pending — терминальна → живые цели в окне SVR снимаются. Применено 05.10 06:19 UTC:
`MORPHO_CONFIRM_PRECONF=0` + `MORPHO_CONFIRM_RPC_URLS` (publicnode, dRPC, dRPC-key, Tenderly); код BR3 — впереди. Документ: `liquidation_engine_base_v2/docs/2026-10_BASE_PROGRAM/2026-10-04_BR0_BASE_REVIEW_AND_PLAN.md` §5.4a.
Связано: [[project-le-base-br0-review-2026-10-04]], [[feedback-probe-the-path-not-the-chain-id]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- [🔴 Base: eth_call@pending = снимок раз в 5 блоков у всех узлов (≤04.10) — confirm на pending снимает живые цели SVR](reference_base_eth_call_pending_snapshot.md)
