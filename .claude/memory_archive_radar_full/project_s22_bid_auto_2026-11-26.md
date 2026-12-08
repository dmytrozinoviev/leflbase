---
name: project-s22-bid-auto-2026-11-26
description: "S22 26.11 регулятор ставки по чистым engine/bid_auto.py — код готов, ВЫКЛ; ждёт сетку s20_tip для коридора, затем выкладка с pour_bid ВЫКЛ"
metadata:
  node_type: memory
  type: project
  originSessionId: da591352-dc03-4242-88de-b176e653bcb3
  modified: 2026-11-26T17:18:34.710Z
---

S22 26.11 ≈17:40 UTC: `arb_engine_base/engine/bid_auto.py` + поток в `orders.py`, `config/engine.json orders.bid_auto.enabled false`, ✅ LIVE 26.11 17:46:18 UTC (`c2746ed7`, per_level: доля L0–L7 + общий cap ≤ 1.2), pour_bid ВЫКЛ. Сетка s20_tip ✅: модель «не поднимать кроме пролива», cap 1.5 ≈ 1.11 → maxFee 1.3/ключи не трогать (владелец помнил верно).
Оценка на живой aeb.db (p_land 0.5): лучший узел share 1.1–1.2 + cap 1.0–1.1, +$2…9/сут; поднимать только share при cap 0.74 бесполезно.
Сетка-модель (s20_tip) недооценивает ставку: в ней lost_tip 9–10% срабатываний против 68% упущенного в бою.

**Why:** владелец хочет чистые $, ставка соперников ×3–8 с 25.11 ([[project-s20-bid-war-2026-11-26]]).
**How to apply:** после итога сетки — коридор/p_land в конфиг, `bid_auto.enabled true` + `pour_bid.enabled false`, рестарт ≥30 мин после прошлого и вне пролива; приёмка по событию (первый ход + пролив). CLI: `venv/bin/python -m engine.bid_auto --since-h 24`. Детали — `docs/sessions/S22_2026-11-26_bid_auto.md`.

S22 §9 исполнение (≈18:00 UTC): подпись на 150 мс раньше ≈ +$1.5…3.5/сут — переписывать поток не стоит; зрелые невставленные SW ≈ $9/сут — сторона секвенсера; поток флешблоков убран Base Denim 05.11 (не предлагать).

🔄 27.11 S23: cap зафиксирован 1.3, share_hi 1.0 → [[project-s23-cap13-2026-11-27]].
