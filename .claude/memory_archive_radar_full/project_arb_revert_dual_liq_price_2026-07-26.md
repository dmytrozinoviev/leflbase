---
name: project-arb-revert-dual-liq-price-2026-07-26
description: "Реверт ARB/LINK 2026-07-26 — рецидив FIX-LIQ-FORMULA-DUAL, фикс не покрыл fetcher и attack_refresh"
metadata: 
  node_type: memory
  type: project
  originSessionId: 16900730-4281-4757-80c3-18328849e7a0
  modified: 2026-07-26T19:09:49.313Z
---

Реверт not_liquidatable 2026-07-26 16:26:20 UTC (0x027DD3b7, ARB/LINK, tx 0x3115f91e..., attempt id=826): позиция on-chain никогда не была ликвидируема (HF=1.000661 во всех блоках вокруг). liq_price оказалась завышена на 0.11%: пересчитана как Chainlink-раунд 0.08274 ÷ on-chain HF, тогда как AaveOracle (SVR-агрегатор 0x339a6669...) читал 0.082649 (лаг 2м41с). Верная liq=0.0825944, записанная=0.0826854. Gate 12 пропустил через FIX-GATE12-DUAL-BYPASS (applied 0.082649/завышенная liq = 0.99956 < 0.9997). Выстрел разбужен ложным «oracle pending → ARB» — на деле APT/USD transmit через shared-forwarder fallback-маппинг (P1-4, неавторитетный). inclusion=-50ms — артефакт (ARB-раунда не существовало).

**Рецидив** кейса attempt 765 (2026-06-24, FIX-LIQ-FORMULA-DUAL): applied-override поставлен ТОЛЬКО в `position_breakdown_worker._try_direct_hf_update` (строки ~713-727). НЕ покрыты сайты с той же формулой:
- `services/aave_positions_fetcher.py:262-290` (полный breakdown — вероятный автор завышенной записи)
- `workers/attack_window_refresh_worker.py:453-474` (attack refresh)
- `workers/attack_window_refresh_worker.py:696-698` (same-asset seed, get_oracle_price напрямую)

**Why:** для DUAL_AGGREGATOR_ASSETS (WETH/WBTC/LINK/ARB/AAVE) числитель liq_price-формулы обязан быть applied-ценой AaveOracle, не Chainlink-раундом — иначе liq завышается на величину SVR-гэпа и обе стороны Gate 12/12s «подтверждают» фантом.

**How to apply:** фикс внесён 2026-07-26 (коммит 28affc3a): applied-override (`get_applied_oracle_price`, max_age_s=10.0) продублирован во все три сайта; **задеплоен на Ohio** (md5 сходятся 2026-07-26 19:0x). Ущерб инцидента: газ 361,277 (~$0.01-0.02).

**Хвост 16:29:51 закрыт (расследован 2026-07-26): это НЕ промах.** Конкурент 0xd12810b1 = Atlas SVR solver ([[project-atlas-net-economics]]). tx 0x0d659591… → Atlas EntryPoint 0x8ad1ae9d….metacall(0x4317ca01); log[0] = `SecondaryRoundIdUpdated(round 37532)` на LINK-агрегаторе 0x4c76F02E → LINK 8.5931→8.61979 и `liquidationCall` в ОДНОЙ транзакции. On-chain HF заёмщика = 1.0014–1.0018 во всех блоках 487967300…487967403 (AaveOracle LINK = 8.5931 < debt_liq 8.61) → окна в 13с не существовало ни для кого вне этой tx. Наш debt-side гейт (`oracle_not_ready`, sniper_gates.py:1162) сработал **правильно**; `HF_DEBT/HF_CROSS 0.9973/0.9956` считались по WS/DEX-цене $8.63–8.65, а не по applied. Связано: [[project-contested-market-audit-2026-07-19]], [[feedback-bootstrap-liq-price-timestamp]], [[feedback-gs-ctx-leak-gate-skips]].
