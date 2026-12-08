---
name: reference-base-validity-pool-maxfee
description: "⚠ 02.12 20:30 UTC (Q1): сейчас ВКЛЮЧЕНИЕ решают ЧАЕВЫЕ — порог ≈1.6–1.8 gwei (0.05–1.5 не встают даже с истинным условием при maxFee до 2.5; обычная tx 0.3 встаёт); порог плавает (днём 02.12 входили 0.055). Ранее 22.11: Base validity pool: ADMISSION and RETENTION decided by maxFee, not tip — 0.75 is accepted but evicted (0/4 land); maxFee ≥ 1.0 → 16/16 land same block after trigger (MF probe 22.11.2026 19:40 UTC)"
metadata:
  node_type: memory
  type: reference
  originSessionId: 64212c34-9372-449e-b16e-5c7744e16623
  modified: 2026-12-02T20:57:02.826Z
---

✅ 02.12 20:45 UTC в бою: пол чаевых k ≥ 5 (ab_war.floor_k/floor_gwei 1.95) + автозамер порога раз в час
(`ops/validity_floor.py`, таймер arb-vfloor → data/engine/validity_floor.json, движок: пол = оценка + 0.1 ≤ 2.0). Кошелёк
замеров probe_key.json 0x8CaA…B084 пополнен 0.002 (02.12 20:5x, OK владельца). 20:54 `e002d718`: тот же замер
(engine/vfloor) для A-PP (пол = порог+0.1, ступень $0.3 не ставится при пороге ≈1.8) и R-plain «по бирже» гибрид
(порог+0.1 ≤ 0.5 → условные, иначе обычные tx как до 18:20).

🔴🔴 **02.12 20:00–20:40 UTC проба Q1 (`arb_engine_base/docs/sessions/Q1_2026-12-02.md`, `research/q1/validity_floor_probe.py`):**
условие «только block_number ≤ голова+140», свежий кошелёк, mainnet-sequencer: чаевые 0.05/0.3/1.0/1.2/1.5 (maxFee 1.3–2.5) —
0 за 32 с; **1.8 → +2 блока, 2.0 → +3**; обычная tx 0.3 → +2. Фон наших ≈400 ордеров не причина (STOP — то же).
Ошибки проб: (1) повтор той же tx при незакрытом nonce даёт тот же хэш → «ок», но не встаёт — B на пару всегда свежий;
(2) голова из пула бесплатных узлов бывает устаревшей → срок условия уже в прошлом («already expired»).
Последняя сделка стоячего ордера 02.12 — 17:31 (днём входили чаевые 0.055–0.16) → порог плавает; мерить во времени.

🔴 **22.11 19:40 UTC проба MF (arb_engine_base S7 §11): «ok» при приёме ≠ доживёт.** maxFee 0.75 → 0/4 легли; **1.0 → 8/8, 1.5 → 8/8 в тот же блок за триггером** (чаевые 0.012 → ровно idx+1, 0.001 → ниже в том же блоке). Пул вытесняет ожидающие по maxFee; порядок в блоке — по чаевым. Победители: maxFee ≥ 1.0 у 128/150, часть выжимает gasLimit×maxFee = 0.9 баланса. Ставить maxFee ≥ 1.3; P1 ниже мерил только приём. 0 побед S6–S7 = maxFee 0.75.

«txpool is full» (−32003) for `base_sendRawTransactionValidity` depends on **maxFeePerGas**, not priority fee.
P1 v3 22.11.2026 07–08 UTC: maxFee ≥ 0.75 gwei → Mac 40/40, Hetzner 86/86 even at tip 0.001; maxFee = 4·base+tip (≈0.02) → 27/40 and 37/44.
B2 (20–21.11, ≈100% rejects in peak) and P1 v1/v2 used maxFee = 4·base+tip — the earlier «0.15 gwei threshold» was a maxFee effect.
Cost is still base + tip; maxFee only sets key collateral (gas limit × maxFee: 400k × 0.75 = 0.0003 ETH). Rivals run maxFee 0.6–1.0.
Peak 09–15 UTC not yet re-checked with `--maxfee`. Script: `arb_engine_base/research/k1/p1_pool_acceptance.py --maxfee`.
Hetzner: publicnode refuses reads from that IP → read via Ankr (`~/research/k1/.p1_read`, 600).
Related: [[reference-base-validity-transactions]], [[project-arb-engine-base-2026-11-21]].

**✅ Пик 22.11 09 UTC (S1, воскресенье):** maxFee ≥ 0.2 → 183/183 (Mac + Hetzner), 4·base + tip → 48/63. Будний пик — сухой прогон S6.
