---
name: project-vtr2-lanes-2026-11-08
description: Пролив 08.11 21:47–21:58 разобран; VTR2+VTW3 LIVE 22:15 (80e21157) — полосы VT6 освобождаются после разлока, VTS2 со слабой полосы не ставится, SWEEP малые полосы первыми
metadata:
  type: project
---
Пролив 08.11 21:47–21:58 UTC (по цепи): Atlas ≈$636k, чужие вне Atlas ≈$163k, мы ≈$297 Morpho (V6 VT ×3) + MVT $176.
Главная потеря — 17 раундов `vt_busy`: полосы VT6 держались до N*+10 (≈30 с) и после разлока; 0xEdbd (0.0039 ETH) ставила VTS2 по 1.6–1.9 gwei; SWEEP лил всё в V6.
WETH 12517 (без разлока): пачка 0xd9d8 по 8.2 gwei взяла ≈$15k в N* — мы были vt_busy. cbBTC 54922955: одиночные за metacall 225–282 gwei ($60.6k) — капитал, не код.
MVT 21:17 промах — запас `MW_VT_PRICE_MARGIN_BPS` 10 bps (цена 1.1440 между истинным порогом 1.1444 и 1.1433) — калибровка, не трогали.
TG `[MW_TG] liquidation foreign … by=0xb6af8c9a` — `by` = обёртка, не ликвидатор (наше MVT-взятие помечено чужим) — не исправлено.

**LIVE 22:15:23** `80e21157`: `V6_VT_RELEASE_AFTER_UNLOCK_SEC`=1.0, `V6_VTS2_WEAK_SKIP`=1; `.env` SWEEP_TARGETS малые первыми + `SWEEP_SURPLUS_TO`=V6. Бэкап `backups/pre_VTR2_20261108_221503/`.
**Why:** полосы — узкое место VT6 в пролив. **How to apply:** приёмка по событию — `[V6] vt release` на разлоке с целями и нет vt_busy у следующего раунда; дальше — 3+ полосы VT (ключи+ETH), см. [[project-als-atlas-failure-singles-2026-11-07]].

**22:25:52 VTM2+VTN LIVE** `d127e927`: средние ≥$100 вне VTS2 — своими tx (≤16, ≤100 gwei, `V6_VT_MID_MAX_ITEMS`); раунд без разлока — `vt nstar_full` крупные цели в N* (VTS2 nonce заменяется), `V6_VT_NSTAR_MAX_ITEMS`. Риск — пустые посадки средних (в пролив 9/12 раундов средние брал Atlas); следить `план→старт` и суточный убыток VT.

**22:45:26 PF+PLE LIVE** `94925ba7`: перебор раунда в пролив 4–6.8 с (доля GIL, горячий цикл 1993×/мин перепроверял ликвидированных) → фильтр по якорю (`SVR_SHOT_PREFILTER_HF` 1.10, сверка `prefilter check miss=`) + ранний выход гейта по preconf (`MORPHO_PRECONF_EARLY_SKIP`). cbBTC 14506 разлок +0.2 с после transmit — реактивный VT6 не успеет никогда → MSV (план `.claude/MORPHO_STANDING_R1_PLAN.md`, P0–P2 без денег, P3 ждёт полосу владельца).

**22:51:38 MSV P2 тень LIVE** `4c9002a5` (`MSV_MODE=shadow`, cbBTC): P0 ✅ (Dual (0xD,17) для cbBTC 0xe5ec87a3), P1 ✅ реплей 14506 — лестница ≤64 ≈$13.4k / все ≈$23.5k. Строка `[MSV] shadow … легли бы`. P3 (живой код по образцу mw_vt + полоса владельца: ключ, setOperator на V6 от owner, ≈0.10 ETH) — не сделан. PF первые раунды: cbBTC перебор 139 мс (до: p50 364, p90 3654 мс), pf отсекает ≈36% (часть записей без якоря).
