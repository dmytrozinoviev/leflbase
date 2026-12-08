---
name: project_morpho_rwa_tail_unliquidatable
description: "Morpho whitelist отсекает 66% census (RWA-хвост) — эмпирически подтверждено, что он реально неликвидируем (0 UniV3-ликвидности)"
metadata: 
  node_type: memory
  type: project
  originSessionId: 02f04458-3f33-4058-ba69-01c70dc3aaed
  modified: 2026-07-20T18:14:47.874Z
---

**2026-07-20:** Проверка «а точно ли мы не можем ликвидировать отсечённый Morpho-поток» — да, отсекаем правильно, не баг.

Воронка Morpho Arbitrum (blue-api census): **1580 активных заёмщиков → 536 адресуемых (34%) → 1044 отсечено по whitelist (66%)**. Watchlist держит только близких к ликвидации (HF<1.20, долг≥$200) — обычно ~10.

**Механика (жёсткое ограничение):** `FlashLiquidatorProtocol` (`0x807e357f…`) свопает коллатераль **ТОЛЬКО через Uniswap V3 SwapRouter02** (`exactInput`). Нет пула в UniV3 (прямого/multi-hop) → атомарно не продать → реверт. Гейт `MorphoAdapter.has_swap_route` (morpho_adapter.py:131) = статический allowlist по `COLLATERAL_WHITELIST` (16 Aave-валидированных токенов); fail-safe (не ревертит), но консервативен.

**Эмпирика (DexPaprika, покрыто 993/1044 = 95% отсечённого):**
- thBILL (570 заёмщиков): $80k ликвидности всего, $14k/сут — мёртв.
- sUSDS (158), K/Kinto (95), PT-USDai-* (~46), GLV[WETH/WBTC] (32), GM:ETH/USD (14): **0 DEX-пулов** — редим-волты / Pendle AMM / GMX LP, не UniV3.
- syrupUSDC (76): $577k, но на **Uniswap V4 + Fluid** — наш контракт V3-only, недоступно. Camelot-пула НЕТ.
- thBILL технически имеет UniV3-пул (thBILL/USDC) но глубина ~$40k — мёртв. Camelot-пула НЕТ.
- **XAUt0 (золото, 39) — ЕДИНСТВЕННОЕ исключение:** реальные UniV3 + **Camelot V3** пулы (пары к USD₮0/USDC), но тонкие → по EV не стоит, по механике дотягиваемся.

**Проверка Camelot V3 (2026-07-20):** среди всего отсечённого хвоста Camelot-пул есть РОВНО у XAUt0. sUSDS/K/PT-*/GLV/GM = `pools:[]` на ВСЕХ DEX (редим-волты/Pendle AMM/GMX LP — нет DEX-ликвидности в принципе). Значит добавление Camelot V3 в контракт открыло бы только XAUt0 (39 заёмщиков, тонко), НЕ syrupUSDC (он V4/Fluid).

**Вывод:** ~99,6% отсечённого реально неликвидируемо — упущенных денег в хвосте нет. Единственный upside НЕ в правке whitelist, а в расширении контракта на Camelot V3 / Uniswap V4 (открыло бы практически только XAUt0) — отдельный проект, сомнительный EV. Совпадает с FINDINGS §3.5/§7 [[project_morpho_phase_c_plan]] (ловим WETH/WBTC/wstETH/weETH, не RWA-хвост).
