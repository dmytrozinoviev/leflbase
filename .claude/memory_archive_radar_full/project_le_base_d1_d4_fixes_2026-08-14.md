---
name: project-le-base-d1-d4-fixes-2026-08-14
description: "le-base 2026-08-14 — D1 (Morpho в классификаторе ревертов) и D4 (мелочи) закрыты; весь код-периметр ревью пройден, открыты только C3/C4"
metadata: 
  node_type: memory
  type: project
  originSessionId: e3b1d749-1fb2-4964-a3ab-b87ba97d35a2
  modified: 2026-08-14T13:30:21.341Z
---

2026-08-14, `liquidation_engine_base/`: закрыты **D1** и **D4** из `docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md`. D2/D3 перепроверены — были закрыты раньше. Тесты **463 passed**, 4 падения — прежний baseline (`test_morpho_discovery` ×2, `test_sniper_gates::TestHappyPath` ×2).

**D1 — `services/receipt_collector.py` научен Morpho.** `_classify_revert` / `_detect_competitor` / `_oog_threshold_for_batch` / `_reverify_onchain_hf` получили параметр `path` (из `PendingTx.path`, у Morpho там `protocol_morpho`); Aave-ветки не тронуты.
- `"position is healthy"` (проигранная гонка) → `not_liquidatable` вместо generic `revert`. Это и был главный смысл пункта: generic шёл в consecutive-счётчик kill switch и в `MAX_DAILY_LOSS_USD` — движок глушил бы себя обычными проигрышами.
- `"FLP:"` не ловился проверкой `if "FL:" in raw` (в `"FLP:"` нет подстроки `"FL:"`) → profit insufficient = `swap_unprofitable`, EXPIRED = retryable `revert`, остальное `contract_revert`.
- Panic(0x11) на Morpho = over-repay, а не пустой резерв Aave → больше нет ложного 6h asset-блока коллатераля.
- Газовые эвристики: OOG-порог = 90% от `MORPHO_GAS_LIMIT` (1.26M), а не общие 900k; эвристика «<100k → not_liquidatable» на Morpho отключена (там так ревертит только пре-флеш часть контракта).

**Найдено попутно, вне списка ревью:** `_reverify_onchain_hf` (FIX-2.3) спрашивает Aave `getUserAccountData` — у Morpho-заёмщика позиции в Aave нет → HF=max(uint) → re-arm не срабатывал бы **никогда**, каждая проигранная гонка копилась в `NOT_LIQ_BLOCK` (до 6h бана). На единственном живом здесь протоколе защита FIX-2.3 была мертва. Сделана Morpho-ветка: один Multicall3 через `confirm_liquidatable` (HF теперь отдаётся в его `state`), re-arm взводит `morpho_watchlist` + `morpho_scan_worker.enqueue_priority_admit` — общие `positions_queue`/`sniper_targets` читает только Aave-путь.

**D4 — четыре мелочи.**
1. Morpho-блок в `workers/sniper_loop._scan_loop` перенесён **выше** проверки `pool_exhausted` — флаг ставится по Panic(0x11) из Aave IRS и к ликвидности Morpho-рынка отношения не имеет, а глушил файры на 6h. Побочно: Morpho теперь тратит `effective_max_tx` по активу первым (на Base безразлично, Aave выключен).
2. Стейл-комментарии «нужен редеплой C1, OP=8 dead core» убраны из `sniper_loop.py` и `main.py`.
3. `cache/price_cache._STATIC_PRICE_FALLBACK` расширен `config.STABLECOINS`; `get_price` считает нулевой плейсхолдер отсутствием цены. Живой фид перебивает фолбэк (депег виден), неизвестный тикер по-прежнему `None`.
4. OOG-порог следует за `MORPHO_GAS_LIMIT` (см. D1).

Новые тесты: `tests/test_receipt_classifier_morpho.py` (23), `tests/test_morpho_not_gagged_by_aave_pool.py` (2, гоняет настоящий `_scan_loop`), `tests/test_stable_price_fallback.py` (9).

**Итог по ревью:** локально закрыт весь код-периметр (B1–B4, C1–C2, D1–D4); открыты только C3 (инстанс t3.micro, отложен решением) и C4 (прямой замер — после деплоя). 🔴 Сервер по-прежнему на коде 11–12 августа с багом B1 при `SNIPER_DRY_RUN=false` — см. [[project-le-base-c1-c2-c4-fixes-2026-08-14]] и VIRGINIA.md.
