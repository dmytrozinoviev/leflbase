---
name: feedback-replay-rpc-failure-is-not-a-verdict
description: "Реплей реверта: ответ узла авторитетен только если он ПРО КОНТРАКТ — перечислять способы сломаться бесполезно, это третий рецидив"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 06e20a05-3234-44b5-8e1d-86ca1085dd3c
  modified: 2026-09-15T15:07:40.291Z
---

Классифицировать причину реверта по тексту ошибки RPC — рецидивирующий баг. Три
случая одного класса в `services/receipt_collector.py::_classify_revert`:

* **D1 (14.08)** — Morpho-строки не матчились вовсе, `position is healthy` уходило
  в generic `revert`;
* **READINESS #1 (14.08)** — реплей type-2 tx с `gasPrice` И `maxFeePerGas` →
  `-32602` вместо revert-строки, «весь D1 отменён фиксом C1 с другой стороны»;
* **H1 (15.09)** — реплей на отставшей реплике → `{'code': -32001, 'message':
  'block not found'}`; этой строки не было в перечне rpc_error-признаков → снова
  generic `revert`, хотя причина была читаема на другом эндпоинте.

**Why:** одна неверная категория гасит всю цепочку постмортема — терминальность,
запись в `executions` (а значит kill switch и daily-loss, они читают эту таблицу),
форензику конкурента (`_maybe_detect_competitor` только на
`not_liquidatable`/`competitor`), ретраи. 15.09 шесть ревертов подряд не оставили
в БД ни строки. Перечень способов сломаться неполон ВСЕГДА — он не может быть
единственной защитой.

**How to apply:** дискриминатор делать положительным — вердикт авторитетен только
при признаке контрактного ответа (`execution reverted`, `VM execution error`,
`Reverted 0x`, селекторы `0x08c379a0`/`4e487b71`) либо при успешном `eth_call`.
Всё остальное = ответа НЕТ: перечитать на другом эндпоинте (`_replay_across_endpoints`,
до 3 попыток), и только потом — `rpc_error`, не `revert`. Это тот же принцип, что
[[feedback-transient-rpc-error-must-not-be-a-verdict]] и
[[feedback-rpc-silent-truncation]]: сбой RPC ≠ отрицательный ответ.
