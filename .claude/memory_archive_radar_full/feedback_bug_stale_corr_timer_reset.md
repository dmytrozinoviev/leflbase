---
name: bug-stale-corr-timer-reset
description: "BUG-STALE-CORR: emergency refresh timer resets for corr-pair positions when point HF oscillates ≥1.005 but ratio_hf stays in danger zone"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: e4d59862-75c4-49ac-b120-d82f6b1f244c
---

Emergency timer в STALE_BLOCK блоке (sniper_loop.py ~2107) сбрасывался когда `hf >= 1.005`, даже если `_corr_stale_block = True` (ratio_hf ∈ [0.997, 1.001)).

**Симптом:** wstETH/WETH позиция (0x006C...A991, HF≈0.9997, profit ~$139) блокировалась на 1000-1300s без единого `[SNIPER] STALE_EMERGENCY_REFRESH`. При HF=1.0050 timer сбрасывался, нужно было ещё 300s — а HF снова падал.

**Почему:** `if hf < 1.005:` использует point HF от hf_worker (in-memory), который oscillates. Corr-pair narrow-exempt работает по ratio_hf (цена коллатерала / цена якоря), который остаётся опасным даже когда point HF прыгает выше 1.005.

**Fix (2026-05-25, pid 1293051):** `sniper_loop.py:2107`
```python
# BEFORE:
if hf < 1.005:
# AFTER:
if hf < 1.005 or _corr_stale_block:
```

**How to apply:** Для corr-pairs (wstETH/WETH, rETH/WETH, weETH/WETH, tBTC/WBTC) — `_corr_stale_block` должен участвовать во ВСЕХ условиях emergency tracker, не только в gate condition. Если добавляются новые `else` ветки в STALE_BLOCK — проверять что `_corr_stale_block` учтён.
