---
name: feedback-gs-ctx-leak-gate-skips
description: "liq_gate_skips врёт: _GS_CTX не сбрасывается → loop-уровневые скипы пишутся на предыдущего заёмщика"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 9811631c-54b4-4b8a-8c51-76fc61cd7d52
  modified: 2026-07-26T20:16:29.131Z
---

`_GS_CTX` (`workers/sniper_gates.py:213`) ставится в начале `_try_execute_aio` (:742) и **никогда не сбрасывается**. `_try_execute_aio` — это `await` внутри корутины `sniper_loop._scan_loop`, поэтому ContextVar остаётся в контексте вызывающего. Любой `_skip()` вне gate-chain — `sniper_loop.py:427/430/433/441/444` (`executing`/`cooldown`/`contract_revert_blocked`/`size`/`low_profit`), :689 — пишет в `liq_gate_skips` **borrower/pair/hf/profit/t_wake от предыдущего прогнанного заёмщика**.

Симптом: 11 811 строк `GATE5_profit low_profit` за сутки с profit до $24 306 (при полу 0.0 / 0.5 в aggression), `GATE2_pool` с profit $15k–49k, `gate_to_skip_ms` сотни-тысячи мс (t_wake тоже чужой).

**Why:** при разборе промахов эти строки читаются как «гейт заблокировал ЭТУ позицию» — это ложь, она уводит расследование (стоила времени в разборе ARB/LINK 2026-07-26). Реальные gate-chain скипы (GATE9/11/12/12s и т.п.) корректны — они внутри `_try_execute_aio`.

**How to apply:** ✅ починено 2026-07-26 (коммит e6247538, задеплоено): `_try_execute_aio` стал тонкой обёрткой (set/reset в `finally`) над `_try_execute_aio_inner`, плюс `gate_skip_ctx()` — контекст-менеджер, которым обёрнуты пре-фильтры `sniper_loop` (:433, :673, :697). Тесты `tests/test_gs_ctx_and_atlas.py`. 🔴 **Данные ДО 2026-07-26 20:14 остаются испорченными** — при разборе старых промахов строкам GATE0_*/GATE4_size/GATE5_profit из path 'A' не верить. Связано: [[project-arb-revert-dual-liq-price-2026-07-26]], [[project-gate-logging-patch-a]].
