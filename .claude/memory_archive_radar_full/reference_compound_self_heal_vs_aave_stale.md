---
name: reference-compound-self-heal-vs-aave-stale
description: Compound сам эвиктит погасивших (не имеет Aave-бага stale-фантома) + анализ on-chain confirm латентности
metadata: 
  node_type: memory
  type: reference
  originSessionId: 0f4fe1a1-536b-4944-9570-36b7a650c9f9
---

Контекст: 2026-06-19 разбирали Aave-баг «фантомный stale-фантом» (заёмщик `0x9c95…96CC`
погасил долг $1712→$33, on-chain HF=6.88, но watchlist держал старые суммы → синтетический
`hf=price/liq_price≈0.98` спамил TG-алерты `notify_liquidation_found`; `onchain_hf` протух на
14ч т.к. main sweep его не трогал). Фикс Aave — петля `stale_hf_evict_loop` в
`workers/attack_window_refresh_worker.py` + эвикция при `total_debt==0` в самом sweep.

**Compound НЕ подвержен этому багу — и его НЕ надо патчить так же.** Причины:
- `services/compound_positions_fetcher.py:562` `_build_records`: `if borrow_usd<=0 or hf_equiv>=at_risk_hf(1.30): out[addr]=[]` → `compound_scan_worker._scan` на пустой ответ зовёт `_evict(borrower)`. Т.е. эвиктит и полное погашение, И частичное (HF восстановился ≥1.30) — на КАЖДОМ рефреше.
- emergency-watchdog `COMPOUND_EMERGENCY_AGE_SEC=300s` (`compound_scan_worker._is_due`) форсит on-chain рефреш ЛЮБОЙ записи раз в ≤5 мин → `onchain_hf` не может протухнуть на часы.
- нет персиста watchlist (нет аналога `watchlist_live.db`) → stale-записи не переживают рестарт.
- Compound вообще НЕ шлёт `notify_liquidation_found` (только `notify_update` будит снайпер) → нет TG-спама «Возможность».
- Прод-доказательство 2026-06-19: `[COMPOUND_REFRESH] watchlist=85 liquidatable=0 evicted=95` — активно вычищает, фантомов нет.

**On-chain `isLiquidatable()` confirm перед огнём (`compound_gate.py:202`) — РЕШЕНО ОСТАВИТЬ:**
юзер спросил, не убрать ли (как у Aave, ради латентности). Анализ:
- confirm УЖЕ условный: только в borderline-полосе `0.995 < trigger_hf < 0.9997` (`COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR=0.995`), fail-open, ~34-38ms на arb1 CDN (cap 250ms). Глубоко-sub-1 стреляет на полной скорости без RPC. Deep-fire латентность = как у Aave.
- **Почему Aave может без confirm, а Compound нет:** Aave oracle-гейт цены против ТОГО ЖЕ Chainlink-агрегатора, что Aave читает on-chain → model HF ≡ on-chain HF, нулевая ошибка модели. Compound считает HF из СОБСТВЕННЫХ Comet `getPrice`-фидов, движок их лишь аппроксимирует через `comet_basis_price` → остаточная ошибка модели ровно в borderline-полосе. Это уже вызвало РЕАЛЬНЫЙ revert первого live-fire (B9, `Comet.NotLiquidatable()` 0xddeb79ba).
- Латентность сейчас не платится вообще: Compound за 2 дня **0 fire** (рынок не дал ликвидируемой Compound-позиции). Убирать защиту ради теоретической экономии при отсутствии данных — нецелесообразно.
- Если позже захочется ускорить: не удалять, а сузить полосу (поднять `_CONFIRM_HF_FLOOR` к 0.997) или поднять `COMPOUND_HF_EXECUTION_THRESHOLD`-маржу → confirm реже триггерится. Решение пересмотреть, когда накопятся реальные fire-данные о точности Comet-basis модели в borderline.

Связано: [[project-v3-adapter-layer]] (B9-FIX, SafetyGateFloor).
