---
name: project-cross-pool-arb-contract
description: CrossPoolArbExecutor contract deployments history + Kairos setup
metadata: 
  node_type: memory
  type: project
  originSessionId: caa197c0-9096-48a9-8084-3cdea862eec3
---

## CrossPoolArbExecutor — история деплоев

### v2 (АКТИВНЫЙ, 2026-06-01)
- **Адрес: `0x533cBBFA4151D7dE5E511BD018F539CafBed6e59`**
- Owner: `0x02b10d9Fbb2B0153f6C941Edd2C808bf9020331A` (ARB_STRAT_PRIVATE_KEY)
- ETH баланс: **0.00508 ETH** (~$10 при $1969/ETH, депозит 2026-06-01)
- `kairosPaymentWei`: **1e15 wei (0.001 ETH)** — Kairos Express Lane ВКЛЮЧЁН
- `GATTACA_ENABLED=true` в cross_pool_arb/.env
- Имеет: `executeArb` (7 params + deadline C-4), `setKairosPayment`, `receiveFlashLoan`, `withdraw/All`, `withdrawETH`
- deploy TX: `c4c4fa9680ba551bb46c9a935326bb5d5839e85249cd566e2775860c1bc48f31`

**Why:** v1 был задеплоен без H-4 (Kairos) и C-4 (deadline). Воркер ожидал 7-параметровый `executeArb`, а контракт имел 6-параметровый → неверный selector → все вызовы тихо падали.

**How to apply:** Использовать адрес v2 везде. При добавлении нового `setKairosPayment` bid — вызывать onlyOwner с `ARB_STRAT_PRIVATE_KEY`. При истощении ETH (< 5 TX): пополнить через `receive()`.

### v1 (deprecated, 2026-06-01)
- Адрес: `0x4Fe4316ce7726549b828d279759f187627C48f28`
- Проблема: `executeArb` без `deadline` (6 params), нет `setKairosPayment`
- ETH выведен через `withdrawETH()` 2026-06-01
