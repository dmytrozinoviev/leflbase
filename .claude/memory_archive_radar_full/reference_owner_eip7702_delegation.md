---
name: reference-owner-eip7702-delegation
description: le-base owner 0x567E (PRIVATE_KEY, получатель профита контрактов) с 07.11 — EIP-7702 смарт-аккаунт MetaMask; ETH на него с gas 21000 откатывается
metadata:
  type: reference
---
Owner le-base `0x567E0065…` (PRIVATE_KEY; получатель профита V5/V6/MoonwellV3; HOT_MAIN primary) 07.11.2026 ≈02:33–04:55 UTC при ручном свапе в MetaMask получил делегирование EIP-7702 (код `0xef0100` + `0x63c0c19a…dae32b`).

**Why:** приём ETH на owner теперь стоит ~21 220 газа — перевод с gas=21000 откатывается (tx `0x6d2408fb`, status 0, 07.11). Подпись с owner работает как раньше.
**How to apply:** переводы ETH на owner — с gas ≥ 40k или через estimate_gas; на owner запас SWEEP_KEEP_ETH = 0.0045 ETH ≈ $10 (SWS 07.11, скрипт owner_profit_sweep), ручные переводы «макс» его съедают → [[project-mw-review-mvt-2026-11-06]].
