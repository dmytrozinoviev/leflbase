---
name: reference-hl-ws-l2book-5s-bbo
description: HyperCore WS l2Book приходит раз в 5.4 с (спот и перп), bbo — 0.13–0.2 с; квотер пулов HyperEVM — свой RevertQuoter через stateOverride
metadata:
  type: reference
---

Замер S0 27.10 с Hetzner (hyperarb_paper/data/s0_20261027_report.md):
- WS `l2Book` (@107 и HYPE перп) — шаг **5.44 с**; `bbo` — 0.13–0.2 с, лаг приёма ≈ 375 мс; `trades` — по событию.
  Верх книги брать из `bbo`, глубину — из `l2Book`. Наблюдатель P5 судил по `l2Book` (на 5 пулах ≈10% $ при книге ≥ 2 с).
- API Core (Токио) с Hetzner: RTT 257–273 мс (info и exchange).
- Квотер HyperEVM: `hyperarb_paper/contracts/RevertQuoter.sol` — `eth_call` + stateOverride, v3 и Algebra одним кодом;
  stateOverride держат publicnode/drpc/hyperlend/stakely/rpc.hyperliquid.xyz, блок −300 доступен.
- Блоки HyperEVM: малые 1 с / 3M газа, большие 30M раз в минуту.

Связано: [[feedback-probe-the-path-not-the-chain-id]]
