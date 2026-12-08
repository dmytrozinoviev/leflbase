---
name: feedback-oracle-lag-corr-pairs-fix
description: Фиксы oracle_lag для corr-пар и boundary HF threshold (2026-06-02)
metadata: 
  node_type: memory
  type: feedback
  originSessionId: fbc111de-55b9-494f-b42a-69a3b1f0e4ae
---

## FIX-CORR-ORACLE-LAG (2026-06-02)

**What:** oracle_lag fires для corr-пар (weETH/WETH, WETH/wstETH) вызывали not_liquidatable ревёрты.

**Why:** oracle_fresh_block gate в `_try_execute` (sniper_loop.py ~3300) специально ПРОПУСКАЕТ corr-пары (`not is_correlated_debt_pair`). Alchemy WS доставляет AnswerUpdated за 50–200ms до keeper TX → oracle_price_cache обновляется → `_corr_ratio_hf(oracle=True)` < 1.0 → огонь → on-chain oracle не изменился → REVERT.

**Fix:** Добавлен `corr_onchain_not_liq` check в corr-pair path перед `try_claim` (sniper_loop.py ~3073):
- Получаем `_get_onchain_ratio(coll_symbol)` (on-chain ratio из `_onchain_ratios`)
- Если on-chain ratio >= corr_ratio_liq (позиция НЕ ликвидируема) AND `ws_lead > 100ms` → BLOCK
- ws_lead ≈ 0ms (Phase 2 HTTP confirmed) → пропускаем (не блокируем)

**How to apply:** Если видим `trigger=oracle_lag` или `trigger=cache_drift` ревёрты для corr-пар — проверить что этот check активен. Skip reason = `corr_onchain_not_liq`.

---

## FIX-2: CDN soft-block guard (BUG B) — 2026-06-02

**What:** AAVE cluster (b92E53Cc, AAa58bF2, 5f33948b) — Phase 2 confirmed oracle via CDN, publicnode cross-check тоже прошёл, но TX ревертовал (inclusion=-929ms, -900ms).

**Why:** `arbitrum-one.publicnode.com` (бывший `_ONCHAIN_READ_URL_ALT`) тоже транслирует CDN soft blocks с небольшой задержкой (~50ms). Оба CDN и publicnode подтвердили uncommitted block 469269675. Oracle committed только через 929ms после нашего TX.

**Fix:** `_ONCHAIN_READ_URL_ALT` (sniper_loop.py ~714) — приоритет изменён:  
- Было: publicnode → Infura → Ankr → ...  
- Стало: **Infura → Ankr** → Nodereal → Pocket → publicnode (fallback)

Infura и Ankr — независимые провайдеры с собственными full-нодами. Не используют Arbitrum CDN feed. Показывают только committed state. RTT от Ohio: 113ms (Infura), хорошо укладывается в 0.5s timeout.

**Effect:** 
- CDN even-poll видит soft block → cross-check Infura → Infura показывает старый round → `cdn_soft_block_held` → hold 15ms → retry
- CDN even-poll видит committed block → cross-check Infura → Infura тоже видит → fire ✓
- Odd-poll (Infura direct) → committed state only → fire без guard ✓

**Added latency:** ~113ms per Infura cross-check. На фоне 4.8s Phase 2 lag AAVE кластера — незначимо.

---

## FIX-BOUNDARY (2026-06-02)

**What:** HF_EXECUTION_THRESHOLD снижен с 0.9999 до 0.9995 в config.py.

**Why:** Boundary ревёрты (295ACD9B WBTC/USDC, inclusion=+62ms) — liq_price approximation error ~0.01–0.1%. 0.9999 = 0.01% margin, слишком мало для compensate ошибки формулы.

**How to apply:** 0.9995 = 0.05% margin. Пропускаем только позиции где oracle цена на 0.05% ниже liq_price. Небольшой trade-off — пропускаем ультра-граничные позиции.
