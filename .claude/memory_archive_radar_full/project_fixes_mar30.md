---
name: Фиксы после пролива ETH 2026-03-29 (сессия ~64)
description: Все 11 фиксов из ФИКСЫ_ХРОНОЛОГИЯ.md — статус и детали реализации
type: project
---

Все фиксы из ФИКСЫ_ХРОНОЛОГИЯ.md реализованы 2026-03-30. Деплой предстоит.

**Why:** После пролива ETH до $1938 — 0 ликвидаций из-за стухшего liq_price, nonce рассинхрона, дублирующихся ретраев, отсутствующих маршрутов WBTC.

**How to apply:** Перед деплоем не забыть rsync с --exclude='*.db'.

## Сделано:
- FIX-1: `liq_price_updated_at` поле в Position (cache/position_cache.py). position_breakdown_worker ставит при каждом breakdown. sniper_loop._try_execute() блокирует fire если age > 60s. execution_worker DEEP_ATTACK тоже проверяет.
- FIX-2: receipt_collector на REVERT вызывает presigned_tx_cache.invalidate(borrower) → следующий retry делает новый tx
- FIX-3: position_refresh_worker drift-trigger: HOT позиции (HF<1.005) с liq_price_age>20s ставятся в PRIORITY_HOT каждые 10s
- FIX-4: диагноз weETH — корректное поведение (стухший liq_price), покрыто FIX-1
- FIX-5: receipt_collector при tx=FAIL: reset_nonce(item.nonce) если item.nonce < current_hint
- FIX-6: ready(<1.0) → ready(<1.0)≈ в REFRESH логе
- FIX-7: oracle_tx_worker уже использует rpc_cold_pool (исправлено ранее)
- FIX-8: MULTI_HOP_PATHS в config.py для WBTC долга: wstETH/WBTC, rETH/WBTC, weETH/WBTC, LINK/WBTC, ARB/WBTC через WETH(fee_in)→WBTC(500)
- FIX-9: WBTC/WETH fee: 3000→500 + WETH/WBTC:500 явный entry в UNISWAP_FEE_TIERS
- FIX-10: HF_CROSS для коррелированных пар подавлен (уже было)
- FIX-11: debt-side execution в sniper_loop: debt_hf = debt_liq_price/price вместо coll HF. Oracle gate для debt-side: oracle_debt_price >= debt_liq_price. Параметр is_debt_side=True.

## Изменённые файлы:
- config.py
- cache/position_cache.py
- workers/position_breakdown_worker.py
- workers/sniper_loop.py
- workers/execution_worker.py
- services/receipt_collector.py
- workers/position_refresh_worker.py
- docs/Фиксы последовательно/ФИКСЫ_ХРОНОЛОГИЯ.md
