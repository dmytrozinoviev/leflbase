---
name: reference-base-denim-no-flashblocks
description: Base mainnet since Denim (05.11.2026) — no flashblocks, canonical 200 ms blocks, no preconfirmations; flashblocks WS closed 19.11
metadata:
  type: reference
---
Base Denim (mainnet 05.11.2026 18:00 UTC): флешблоки не производятся, `wss://mainnet.flashblocks.base.org/ws` закрыт 19.11
(DNS не резолвится), каждые 200 мс — полный канонический блок; «pending» = последний блок, предподтверждённых квитанций нет;
валидити-tx — без предиката flashblock_index, только block_number. Источник: docs.base.org «Migrate From Flashblocks».
Старые записи про «push флешблоков» ([[reference-base-preconf-no-getlogs]]) устарели. Связано: [[project-layer-rplain-2026-11-30]].
