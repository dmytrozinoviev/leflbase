---
name: project-v3-e4-stable-collateral-invisible-2026-09-28
description: E4 28.09 — v3 не видел залог в стейблах (цена USDC=None в fetcher) с 15.06; 408 заёмщиков/день «untracked pair»; фикс ARB_STABLE_PRICE_FALLBACK; сценарный допуск опровергнут
metadata:
  node_type: memory
  type: project
  originSessionId: 38c05f78-9796-4fde-b724-d97050b4ab00
  modified: 2026-09-28T15:27:01.383Z
---

E4 (v3 Arbitrum, 28.09): посылка «шорты ETH не проходят порог вотчлиста» ОПРОВЕРГНУТА — порог в коде HF<1.40
(не 1.05 из SKILL.md), шорты 19.08 за час были на HF 1.01–1.06.

Настоящая причина: `price_cache` только из CHAINLINK_FEEDS → `get_price("USDC")=None`; `aave_positions_fetcher`
стейбл-ДОЛГ считает по $1, стейбл-ЗАЛОГ пропускает → `[]` → breakdown «untracked pair» → вон из вотчлиста
(с пылью WETH → liq_price<0 → mark_borrower_inactive). Поддержка стейбл-залога от 15.06 не дала ни одной строки
в `positions` за 3.5 мес. 28.09: 408 заёмщиков/день, 78 с HF<1.05. Рынок (E2b): 24 события/$924, >половины
тихих месяцев. Фикс — фолбэк $1 в `get_price` за флагом `ARB_STABLE_PRICE_FALLBACK` (дефолт false), реплей
19.08: 0/4 → 4/4 в вотчлисте. rsETH — та же дыра ($30M rsETH/WETH HF 1.035 невидим) → зона E3.
15.09/24.09 — смарт-кошельки переводом aWETH (не Withdraw) → E4b через BalanceTransfer, $117/квартал — низкий приоритет.

**Why:** тесты fetcher'а и реплей E2b подменяли цену USDC=1.0 — баг был вне их поля зрения.
**How to apply:** в окне общего деплоя включить флаг и проверить `untracked pair`/ч и строки стейбл-залога в
`positions` (§10.5.1). См. [[project-v3-arbitrum-full-review-2026-09-28]], [[feedback-enabled-feature-must-produce-rows]].


**Перенесено из индекса MEMORY.md 11.10.2026 (полная строка):**
- 🎯 [v3 E4 28.09: залог в стейблах невидим (USDC=None в fetcher) с 15.06 — 408 заёмщиков/день; фикс ARB_STABLE_PRICE_FALLBACK, реплей 19.08 0/4→4/4; сценарный допуск опровергнут](project_v3_e4_stable_collateral_invisible_2026-09-28.md)
