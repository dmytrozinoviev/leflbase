---
name: project-le-base-atlas-leftovers-2026-10-30
description: "Разбор 30.10 18:53 cbBTC (блок 53298519) — 12 «ревертов» = no-op по целям Atlas; хвост $64; SIB2+CSK e464480f; поток без квитанций, calldata metacall = список взятых"
metadata:
  node_type: memory
  type: project
  originSessionId: 0c6d19e9-bab9-4c28-b5c3-b0ba64a001ea
  modified: 2026-10-30T19:15:54.021Z
---

30.10 18:53 UTC, Morpho cbBTC/USDC, блок 53298519: Atlas metacall (idx 289) разлок + 33 ликвидации ($266.5k погашено, приз ≈$11.4k) в ОДНОЙ tx. Наши 12 выстрелов по разлоку — все по целям Atlas, на цепи status=1 gas 39 671 (MorphoSkipped, ≈$0.01) — в журнале «REVERT cause=competitor».
Хвост ≈$64: $58 — 0x4da50cda tip 1.5 в ТОМ ЖЕ флешблоке 7, что разлок (реактивно недостижимо); ≈$5 пыли — 0x20f63594 (много EOA, tip ≤0.045) во fb9; мы — голова fb10 (+3 tx в след. блок: одна полоса, 12 nonce подряд).

Факты:
- Поток wss://mainnet.flashblocks.base.org/ws: квитанций НЕТ (metadata = block_number, prev_flashblock_id) — перепроверено 30.10.
- calldata metacall содержит ВСЕХ 33 взятых и лишь 2/50 оставшихся. Но 13.10 cbXRP: 13 из calldata Atlas НЕ взял ($7.1k) → по calldata не отбрасывать, только приоритет.
- Окно: fb k строится ~200 мс, кадр приходит к нам ~100–136 мс после конца сборки; до старта следующего-за-видимым кадра было ~64 мс, наш recv→ack 92 мс (seen 43 мс — GIL кадра, ack 49).
- v5: legs = ноги свопа, не заёмщики → пачка ликвидаций = новый контракт.

Сделано: e464480f — SIB2 (множитель разлока cbBTC×? → общий на агрегатор под фидом; хвост уходил в ARMED при hf 1.0006/0.9975) + CSK (второй ключ Chainstack, см. [[reference-chainstack-two-keys]]). LIVE 30.10 19:26:45 (рестарт по команде владельца): active=#2, quota 0, WEB3_RETRY err 14.5% → 3.3%.

**Why:** владелец спрашивал «почему опять реверты / почему не взяли хвосты».
**How to apply:** «REVERT cause=competitor» по разлоку Atlas — сначала сверить, не в tx ли разлока цель; пыль после Atlas — гонка по скорости кадра, не по tip.
