---
name: reference-hyperevm-bridge-block-ts-publicnode
description: HyperEVM — мост EVM→Core 0.03 с, блок строится в момент метки, publicnode игнорирует номер блока в eth_call (27.10)
metadata:
  type: reference
---

Замеры hyperarb_paper S1/S2, 27.10.2026 (Hetzner):
- **Мост EVM→Core (HYPE, событие Received у 0x2222…)**: зачёт на Core через 0.033 с после метки блока (p90 0.067, макс 0.109; 80/80). Core→EVM — 0.6 с (замер 0 P5, ждёт следующий блок).
- **Блок HyperEVM строится в момент своей метки** (+0.03 с); голову на publicnode видим через 547–773 мс (мед 638) → ts — точное время постройки, а не «±1 с».
- 🔴 **publicnode игнорирует номер блока в eth_call** (просил N → посчитал на N+5, без ошибки); drpc и hyperlend соблюдают. Вывод S0 «прошлые блоки доступны» на publicnode ложный. Номер/метку брать из того же вызова (Multicall getBlockNumber).
- Режим «только USDC, обе ноги тейкером» на 5 пулах HYPE/USDC: ≈ $15/сут потолка (30 мин S1) против $378 single — выкуп HYPE тейкером съедает разрыв.

Связано: [[reference-hl-ws-l2book-5s-bbo]], [[feedback-no-1000-capital-new-directions]]
