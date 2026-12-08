---
name: project-atlas-unmapped-feeds-2026-11-16
description: "16.11 разбор «aggregator not mapped» солвера Atlas Base за 3 дня — кто за чужими фидами (Aave, Comet, экзотика Morpho) и сколько ставок"
metadata:
  node_type: memory
  type: project
  originSessionId: 8a43897d-0140-41b6-bdef-9ebd4787dfd0
  modified: 2026-11-16T09:50:45.230Z
---

16.11 (блоки 56.91–58.16M, ≈3 сут, 514 metacall, вкл. пролив 13–14.11, ETH ≈ $1 797), ставки победителей `SolverTxResult` по фиду разлока:
- Наши фиды Morpho — 94.7% ставок (1 343 ETH).
- Morpho на экзотике без наших пулов (не замаплены): SOL-2 `0x43151d66` 27.6 ETH, ADA `0x540e67a1` 8.9, DOGE `0x243d5582` 5.9, LTC `0xd175aa4e` 3.7, HYPE `0xaa768940` 1.0, ZEC `0xb00e68fb` 0.7 → **47.8 ETH ≈ $86k (3.4%)**.
- **Aave** ETH `0xd772f6d9` 18.4 + BTC `0x13723399` 7.9 → **26.3 ETH ≈ $47k (1.9%)**; раунды мелкие (медиана премии $57 за 7 мес после SVR).
- «Неизвестные» ETH/BTC = **Compound III (Comet USDC `0xb125e668`)**: ETH `0x83f3425a` — 4 absorb, 0.31 ETH; BTC `0xeb3ad439` — только разлоки без ликвидаций, 0 ставок. Скрытого протокола нет; оценка «$150k на неизвестных» (§19.1) была ошибочной — это экзотика Morpho.

**Why:** владелец спрашивал, правильно ли отбросили Aave и есть ли деньги за чужими фидами.
**How to apply:** Aave в солвер — ≈$100–500/мес, 3–5 дн работы; Comet — не идти. Экзотика Morpho упирается в пулы (JitoSOL — не наш, см. [[project-review-corrections-2026-11-15]]). Связь: [[project-atlas-solver-strategy]], [[reference-atlas-auction-competition]].
