---
name: project-mw-cash-push-minus-2026-11-13
description: "13.11 13:32 Moonwell −$16.8: 3 реактивных выстрела cash push по сухому cbETH ревертнули ProfitTooLow (кэш съели за 1–3 блока), классификатор принял custom error за rpc_error, kill switch на паузе до конца суток"
metadata:
  node_type: memory
  type: project
  originSessionId: 71e419ab-8f19-43bd-af7b-d5b46b1a03a2
  modified: 2026-11-13T19:26:53.741Z
---

13.11 13:32:47 (после рестарта MWTIP 13:02:54, TIP_PROFIT_PCT 0.30) — 3 выстрела KEY_1 0x1C13 (nonce 351–353, блоки 56931961–63) по 0x3772/0xc828/0x33a7, все залог cbETH (mcbETH 0x3bf93770…a5e5). Цепь: кэш cbETH 0 → Mint в 56931956 дал 0.0495 cbETH (~$109), конкуренты 0x5301c7dd (тем же tx, что Mint), 0x5ac9bc14 (+2 бл.), 0x20f63594 (+3 бл.) выбрали до 0.00003; мы сели на +5…+7 блоков (≈1–1.4 с). Контракт урезал repay до кэша (~$0.56) → `ProfitTooLow(got, need)` (0x88215f9c). Комиссия 0.008487 ETH ≈ $16.8, на 99.5% чаевые (30% от est $16 на каждый из трёх). Три выстрела делили ОДИН кэш $109, каждый считал repay $227.

Баг классификатора: web3 отдаёт custom error как tuple-строку `('0x88215f9c…', …)` без «execution reverted» → `_REVERT_ANSWER_MARKERS` не узнаёт → «rpc_error» на всех 3 узлах, хотя все три ответили одинаково. TG «сбой RPC» — ложь.

Kill switch: «daily technical loss $16.77 > $5» → MOONWELL SOFT PAUSE до конца UTC-суток (перевзводится каждые 45 мин), MVT тоже в skip. В 15:12 отменил 4 выстрела по тому же шаблону (кэш $57 жил 2 блока, цель N+5) — спас.

**Why:** cash-push выстрелы по сухому залогу — гонка в 1–3 блока, а мы в 5–7; на Base реверт = полные чаевые.
**How to apply:** см. [[project-mw-crp-cash-push-2026-11-09]], [[feedback-replay-rpc-failure-is-not-a-verdict]]; ✅ фиксы LIVE 13.11 20:05:35 `3570bf55` (MWCL леджер кэша Mint/Repay/Redeem/Borrow + общий бюджет + abort cash_gone + reason 5 в предпроверке + tip cash push 0.15; MWCE custom error; MWACK `/resume`/`MOONWELL_KS_ACK_SINCE` квитирует лосс). Приёмка по событию — следующий cash push fire≥1. Остаток риска «кэш выбран в том же блоке» закрыт контрактом V4 20:24 — дешёвый Skipped(5/9), см. [[project-mwv4-contract-2026-11-13]].
