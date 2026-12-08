---
name: project-cross-pool-arb-no-edge
description: поиск flash-loan арб-edge на Arbitrum закрыт — атомарного edge нет; проекты в /Radar/noedge/
metadata: 
  node_type: memory
  type: project
  originSessionId: f69c7586-b565-49c2-bb08-af54581663e5
---

**2026-06-15: поиск flash-loanable арбитражного edge на Arbitrum закрыт. Edge нет.** Три проекта
перенесены в `/Users/tehnoezh/Documents/Radar/noedge/` (`cex_dex_arb/`, `cross_pool_arb/`,
`cross_venue_arb/`). Итог и все замеры — `noedge/README.md` + `noedge/cross_venue_arb/docs/`.

**Главный вывод (мета):** на Arbitrum любой ценовой gap, который flash loan снимает АТОМАРНО,
заарбитражен до <10 bps даже в каскаде. Персистящие gap'ы держатся именно потому, что атомарность
заблокирована на закрывающей ноге (cooldown redeem, погашение на L1, CEX-аккаунт, удержание позиции).
→ Единственный flash-loanable edge — **ликвидации** (бонус 5–10% фиксирован протоколом, при HF<1,
не предв-арбитражится) = ров основного `liquidation_engine_v3`.

**Проверено и отвергнуто (on-chain):** cross-fee PENDLE/ARB (глубина≪спред); cross-venue spot
волатильные (1.7–4 bps штиль, 9 bps пик каскада < breakeven ~10bps); cross-venue peg WBTC/cbBTC,
USDC/USDT, wstETH, weETH по ВСЕМ AMM вкл. Fluid (0.5–1.6 bps); NAV-арб sUSDai (gap 9bps но redeem
закрыт → атомарный mint→sell −4.8bps); CEX-DEX/oracle-lag Tier-2 (не атомарно).

**Урок:** edge мерить ТОЛЬКО round-trip через QuoterV2/реальную in-range глубину, НИКОГДА не по
TVL/24h-объёму (исходный ресерч обещал $7900/нед — артефакт TVL≠глубина, расхождение до 1700×).
`cross_pool_arb` технически исправен (movable шасси). Reusable мульти-AMM ридеры (V3/V4/Curve/Fluid/
ERC4626) — в `noedge/cross_venue_arb/analysis/`. См. [[feedback-core-principle]].

**2026-09-13 — вывод подтверждён независимой корректной метрикой.** Пункт «CEX-DEX
directional / oracle-lag (Tier-2)», закрытый тогда рассуждением «не атомарно», теперь
ИЗМЕРЕН по деньгам: 18 пулов на Arbitrum и Base, обе площадки, 7 суток — плацебо со
сдвинутой во времени ценой CEX зарабатывает больше реального замера в 18 случаях из 18.
Заодно выяснилось, ПОЧЕМУ исходный ресерч обещал edge → [[feedback-mid-gap-equals-pool-fee]].
Полный разбор → [[project-cex-dex-roundtrip-research-2026-09-13]] и
`noedge/cex_dex_arb/2026-09-13_ROUNDTRIP_STATUS.md`.
