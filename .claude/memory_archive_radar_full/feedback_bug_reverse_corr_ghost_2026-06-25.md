---
name: feedback-bug-reverse-corr-ghost-2026-06-25
description: "Ghost WETH/wstETH reverse-pair fires not_liquidatable (cache_drift label) — три бага в sniper_gates.py Gate 11, фикс 2026-06-25"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: d1adbd5c-4db3-497f-98ba-ddd54f207e69
---

Три бага создавали "призрак" для WETH/wstETH (reverse corr pair):

**Bug 1 — `corr_onchain_not_liq_reverse` silent bypass:**  
`_get_onchain_ratio("wstETH")` возвращал None (временная RPC-ошибка или cold start) → `if (_on_r_d and ...)` = False → guard молча пропускался → on-chain защиты нет.

**Bug 2 — `_corr_hf_confirmed` bypass без on-chain guard:**  
15-секундный stale onchain_hf<1.0 из `attack_refresh` → `_corr_hf_confirmed=True` → `corr_deep_verify` (getUserAccountData) пропускался полностью. Если при этом `_on_r_d=None` (Bug 1) — оба защитных слоя одновременно молчали → выстрел вслепую.

**Bug 3 — CRL_DIVERGE не работал для reverse-пар:**  
`_get_onchain_ratio("WETH")` всегда None (WETH не в `_RATIO_CONTRACTS`) → первый CRL_DIVERGE блок (`if _on_r and ...`) не запускался → stale `corr_ratio_liq` никогда не корректировался инвариантом.

**Ghost loop:**  
mismatched oracle_price_cache (новый WETH / stale wstETH) → false HF<1.0 → выстрел → not_liquidatable → _reverify_onchain_hf возвращает тот же false HF<1.0 (те же mismatched цены) → re-arm → _corr_hf_confirmed=True снова → repeat (до 3×/60s).

**Фикс (2026-06-25, sniper_gates.py):**
- Добавлен `_on_r_d_ok` флаг: True только когда `_get_onchain_ratio(debt_symbol)` реально вернул данные
- CRL_DIVERGE_REV: когда `_on_r is None` и `_on_r_d` доступен и `onchain_hf` свежий (<30s) → корректировать `corr_ratio_liq = 1/(R_debt × HF_oc)` при расхождении >0.1%
- `_corr_hf_confirmed` теперь требует `(_on_r is not None or _on_r_d_ok)` — хотя бы один on-chain guard отработал

**Why:** Mismatched prices не проблема — это нормально при oracle round boundaries. Проблема в том что три guard'а по отдельности валидны, но вместе создают дыру именно для reverse-пар.

**How to apply:** При debugging любых cache_drift ghost-паттернов для WETH/wstETH — проверять наличие _on_r_d_ok в логах. CRL_DIVERGE_REV показывает `[SNIPER] CRL_DIVERGE_REV` принт когда корректирует.
