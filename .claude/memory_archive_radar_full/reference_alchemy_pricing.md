---
name: Alchemy pricing & CU rates
description: Actual Alchemy plan pricing — use when estimating RPC call costs
type: reference
---

Тариф Alchemy (актуально 2026-04-05):

- **Throughput:** 10,000 CU/s
- **Base rate:** $0.45 / 1M CUs

## Стоимость методов (CU):
- `eth_call` (latestRoundData, getUserAccountData): 26 CU
- `eth_getLogs`: 75 CU
- `eth_blockNumber`: 10 CU

## Примеры расчёта:
- price_worker HTTP poll: 10 feeds × 26 CU = 260 CU / 30s → ~750K CU/month → **$0.34/мес**
- cold pool fallback (3 req/s × 60s cooldown × 26 CU = 4,680 CU/cooldown) → при 20 cooldown/день = ~2.8M CU/мес → **$1.26/мес**
- execution broadcast eth_sendRawTransaction: ~250 CU → только при реальных TX, нечастые

**Вывод:** фоновые воркеры дёшевы. Основной расход — исполнение TX и getLogs в bootstrap/scan.
