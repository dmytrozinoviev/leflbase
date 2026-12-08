---
name: project-v3-gas-floor-overpay-2026-10-08
description: v3 Arbitrum — the 0.5 gwei fire-gas floor is charged in full (not refunded); every fire costs ~$1 at base 0.02 gwei
metadata:
  node_type: memory
  type: project
  originSessionId: 3ed1948a-9d7f-49f7-ac29-083ce8b9f4bb
  modified: 2026-10-08T12:15:46.377Z
---

On 08.10.2026 at 11:11:47 UTC v3 liquidated 0xAF6d…5B4C WETH/DAI on the `svr_apply_window` path (tx 0xd51526d0…, block 512863170). The model profit was $0.03. Gas cost $1.07, so the fire **lost ~$1.04**.

- The tx is legacy type-0 with gasPrice 0.5 gwei, while the block base fee was 0.020 gwei. The receipt's effectiveGasPrice is 0.5, and the sender's balance dropped by exactly 846622×0.5 gwei. **Arbitrum charges the full gasPrice; the overage is not refunded.**
- The source is `config.GAS_FIRE_FLOOR_WEI = 0.5e9` (FIX-S5c), used in `cache/gas_cache.get_fire_gas_price_wei`. Its docstring says "overpaying gasPrice on Arbitrum is free". **That premise is false.**
- The sniper path uses min_profit = 0 (`MIN_PROFIT_USD=0.0`). The DECISION path rejected the same target with `< $0.75`. Profit gates count gas at the base fee from `get_gas_price()`, not at the signed price.
- The operator had ~0.0035 ETH left after the fire.

**Why:** at the 0.5 gwei floor, any fire with profit under ~$1 is a guaranteed loss. The floor overpays ~25× base on every fire.
**How to apply:** before changing the floor, decide the trade-off with the owner: a spike reserve (the 06-05 rejections with "max fee per gas less than block base fee") vs overpay. Count gas in the profit gate at the signed price.

**Fixed 08.10 12:39 UTC:** commit 6cdad671, tag prod-2026-10-08-GFLOOR. The floor is now 0.1 gwei (`ARB_GAS_FIRE_FLOOR_GWEI`). `ARB_PROFIT_SIGNED_GAS` is on: the sniper gate subtracts the gas extra (850k × signed price − estimate × base) before the min_profit check, skip reason `signed_gas_low_profit`. The batch path (`_try_execute_batch_aio`) is not covered. Next: check that `signed_gas_low_profit` shows up in the skips counters and that the next fires' effectiveGasPrice is ≤0.1 gwei.

**Round 2, 08.10 13:09 UTC:** commits 5f4fe857 + 053ed920, tag prod-2026-10-08-GTIER.
- B-5g: the batch is judged by signed-price gas too (`batch_signed_gas_low_profit` → members fire as singles).
- G-TIER (`ARB_GAS_FIRE_FLOOR_BY_PROFIT`): the floor depends on the prize. The tier is the largest of 0.1/0.25/0.5/1.0 gwei whose cost on 850k gas is ≤5% of the prize; ≥ ~$43 → 1.0. The prize is passed into presign and into the fire, so the cache keys match.
- G-CAP (`ARB_GAS_FIRE_CAP_FOLLOWS_BASE`): the 3 gwei cap no longer cuts the signed price below base × headroom.
- On-chain base fee: crash 07.10 max 0.108 gwei; spike 06-05 max 0.051; **crash 10.10.2025 — 10–41 gwei** (with the old 3.0 cap no fire would have gone through).
- Lane balances 08.10: 0.0035–0.0045 ETH. At base 10–40 gwei, a 3M gas limit needs 0.03–0.12 ETH, so in a 10.10.2025-style crash the lanes are short of capital regardless of code → owner decision.
- `healthcheck.sh` counts any line containing "FIRE" (startup logs too) — a FIRE count of 1 after a restart is not a fire.


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🔴 [v3 08.10: пол газа 0.5 gwei списывается целиком (база 0.02) — выстрел $0.03 стоил $1.07; ✅ пол по призу 0.1–1.0 + G-SIGNED (одиночный+батч) + потолок за base, прод 13:09 (053ed920)](project_v3_gas_floor_overpay_2026-10-08.md)
