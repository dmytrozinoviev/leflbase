---
name: compound-oracle-discrepancy
description: "Compound Comet's WBTC price feed is a composite oracle (+1.2% vs Chainlink), causing model/gate mismatch"
metadata: 
  node_type: memory
  type: project
  originSessionId: c272a55b-4b9c-416b-be3f-5fe739fdae84
---

Comet's WBTC price feed (`0xcc392d2c3b37520e01712320bE331D41F7661013` on Arbitrum USDC market) is NOT the standard Chainlink WBTC/USD aggregator. It is a composite feed (likely WBTC/BTC × BTC/USD), which gives a price ~1.2% higher than the raw Chainlink WBTC/USD round.

**Example from 2026-06-28 incident:**
- Chainlink round 125770: $59,293
- Comet oracle at same time: $60,014 (+$721, +1.2%)
- Position 0x132b1cc3E53495c5b1be2e2efd9DdE599eabdBE0 liquidatable when Comet < $59,222
- Our model HF = 0.9996 (based on $59,293), Comet HF = 1.0134 (based on $60,014)

**Why:** Comet's feed is not updated on every Chainlink WBTC/USD round — it lags by 1–2 rounds, and uses a different source.

**Fixes applied (2026-06-29):**
1. `compound_gate.py`: fail-CLOSED (is_liq=None → skip, was fail-OPEN) — primary fix
2. `compound_gate.py` + `price_cache.py` + `sniper_oracle.py`: sentinel_persist block — secondary fix. During sentinel_persist (oracle confirmed, waiting for next round), Compound ORACLE path fires are blocked. SWEEPER path (from Comet's own isLiquidatable) is NOT blocked.

**How to apply:** When diagnosing Compound reverts or false candidates, always compare our oracle_price vs Comet.getPrice(priceFeed) — not just vs standard Chainlink WBTC/USD.
