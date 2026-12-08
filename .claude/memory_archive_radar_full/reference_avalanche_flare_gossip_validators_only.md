---
name: reference-avalanche-flare-gossip-validators-only
description: "avalanchego/coreth/go-flare — узел-не-валидатор чужой мемпул не получает (push только валидаторам, pull только у валидаторов); Flare-бэкран берут спреем"
metadata:
  node_type: memory
  type: reference
  originSessionId: 0917363d-362f-4de6-890a-4fae0802fb7b
  modified: 2026-10-26T13:10:58.842Z
---

По коду (go-flare 2b489c9, 26.10.2026; upstream avalanchego тот же): push-gossip tx → только валидаторам
(`PushGossipNumPeers: 0`), pull — `ValidatorGossiper` работает только если мы валидатор, запросы принимаются только от
валидаторов. Свой узел-наблюдатель на Flare/Avalanche C-chain НЕ увидит чужие pending tx (R1a: 0/5066 `submitAndPass`).
Мемпул — только своим валидатором (Flare: ≥1M FLR, 60 дн.).

**How to apply:** не предлагать «свой узел ради мемпула» на Avalanche-семействе. Flare Morpho «бэкран» = спрей за
апдейтами FTSO (лидер 0x17b56818: 99% ревертов, ≈$0.002 шт). Детали — `market_scan_2026-10/УЗЛЫ_2026-10-26.md` §6a.
Связано: [[project-market-scan-new-engine-2026-10-08]].
