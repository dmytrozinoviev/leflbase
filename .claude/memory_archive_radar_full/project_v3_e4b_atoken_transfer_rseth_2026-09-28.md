---
name: project-v3-e4b-atoken-transfer-rseth-2026-09-28
description: v3 E4b 28.09 — перевод aToken → HOT-пересчёт (флаг ARB_EVENT_RECOMPUTE); LiquidationCall в aave_event_listener не распознавался с hexbytes 1.x; rsETH «ZOMBIE» в config неверен → карточка E3b
metadata:
  node_type: memory
  type: project
  originSessionId: 8e85ee41-3142-48d9-9983-7c568279bf5b
  modified: 2026-09-28T18:42:19.860Z
---

E4b (28.09, ревью v3 §10) закрыта кодом за флагом `ARB_EVENT_RECOMPUTE` (дефолт false, прод ⬜ — общий деплой §10.5).
- Событийный пересчёт по событиям пула УЖЕ был (Stage 5, `services/aave_event_listener.py`, опрос 30 с, только вотчлист).
  Кейсы 15.09/24.09 — смарт-кошельки переводят aWETH (`BalanceTransfer` aToken, не событие пула), HF → ровно 1.0000.
- Фикс: aToken'ы (`getAllATokens`) + топик в ТОТ ЖЕ getLogs, отправитель → HOT без фильтра вотчлиста. 0 новых RPC, ~32 отправителя/ч.
- Реплей `scripts/e4b_transfer_replay.py`: 24.09 (28 с) — в очереди до K в 83–90% фаз; 15.09 (4 с) недостижим опросом.
- 🔺 Попутно: на hexbytes ≥1.0 (прод 1.3.1) `.hex()` без «0x» → сравнение с "0x…" ложно → `LiquidationCall` в
  `aave_event_listener` не распознавался никогда, брался адрес долгового актива. Исправлено `_norm_topic`.
  **Why:** тот же класс бага может сидеть в любом коде, сравнивающем `topics[0].hex()` со строкой "0x…".
  **How to apply:** при чтении/ревью разбора логов проверять нормализацию префикса.
- 🔺 rsETH: «ZOMBIE — не задеплоен» в `config.COLLATERAL_WHITELIST` неверно (код есть); `liq_threshold 0.001` — базовый LT,
  позиции в e-mode 5 (LT 95%, бонус 1%): `0x0F8Dd218` долг $30M HF 1.035 — невидимы. Адаптер «Capped rsETH/ETH/USD», база
  = ETH/USD WETH → ложится в модель E3. Рынок 01.06–28.09: 0 ликвидаций (хвост: нужен депег курса ≥2.5–3.5%). → сессия **E3b**.

Связано: [[project-v3-e4-stable-collateral-invisible-2026-09-28]], [[project-v3-e3-corr-model-aave-source-2026-09-28]],
[[project-v3-arbitrum-full-review-2026-09-28]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- ✅ [v3 E4b 28.09: перевод aToken → HOT-пересчёт (ARB_EVENT_RECOMPUTE); LiquidationCall в event_listener не распознавался (hexbytes 1.x); rsETH «ZOMBIE» ложь → E3b ($30M в e-mode 5 невидим)](project_v3_e4b_atoken_transfer_rseth_2026-09-28.md)
