---
name: project-lite-live-2026-11-17
description: "17.11 09:34 UTC LITE LIVE: MorphoLiteLiquidator 0x855DBd30 — одиночные tx V6/LEFT/VT2G без флеш-займа (−19% газа к V7), профит owner'у → SWEEP; полосы прежние; TG /lite /lite_stop /lite_start"
metadata:
  type: project
---

LIVE 17.11 09:34:33 UTC, код `a19ff6ef`, доки `6e62cf20`. Контракт `0x855DBd308E54d35B7d83FA4E7d6e1Bb04eAa61Ab` (owner 0x567E, операторы KEY_1–KEY_6, approveMorpho USDC/WETH/cbBTC/EURC). План с ОДНОЙ целью, без maxSeized, хопы V3 → лайт; остальное — V7 0xB94a2a58. Форк: cbXRP 2822 271k/335k, JitoSOL 384k/451k, cbBTC 16195 272k/331k, профит тот же. До победителя 2822 (241k) остаётся ≈25–30k (расчёт размера на цепи — оставлен ради безопасности).

Профит — owner'у в той же tx (решение владельца: «пусть идут на оунера и пополняют полосы»), не копить в контракте. Модель газа: `V6_LITE_GAS_BASE` 185k + ноги, лимит ×1.35; ставка/окупаемость/CB по модели, не долей лимита. Пуши «🪶 лайт», `batch_results.note` `LITE; …`, стоп-файл `data/v6_lite_stop.json`.

**Why:** cbXRP 2822 проигран по газу/чаевым; разбор [[project-gas-light-route-2026-11-17]].
**How to apply:** приёмка по событию — `[V6] vt placed … ·lite` и победа в `/lite`; откат `/lite_stop` или `.env V6_LITE_ENABLED=0`. Прирост ставки меньше сценариев исследования (ставка V7 уже делилась на 0.5 лимита) — не обещать большого роста побед. Полосы: [[project-lanes-map-2026-11-16]].
