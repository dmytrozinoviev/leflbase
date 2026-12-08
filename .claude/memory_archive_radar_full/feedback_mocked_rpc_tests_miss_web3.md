---
name: feedback-mocked-rpc-tests-miss-web3
description: Тесты с подменённым RPC-вызовом не ловят ошибки web3 (checksum и т. п.) — перед деплоем нового воркера нужен дымовой старт против живого узла
metadata:
  type: feedback
---

13.10 Moonwell shadow на проде упал на первом же eth_call: `InvalidAddress` (адрес не checksum в `moonwell_worker._call`), хотя pytest
23/23 и полный набор были зелёными — во всех тестах `_call` подменён. Откат через `MOONWELL_ENABLED=off` за 3.5 мин.

**Why:** подмена транспорта в тестах вырезает ровно тот слой (web3, провайдер), где ломается первый реальный вызов.
**How to apply:** перед выкаткой нового воркера/адаптера — дымовой старт локально против живого бесплатного узла (~1 мин до строки
«started»), и хотя бы один тест, где RPC-обёртка идёт через настоящий web3 с фейковым провайдером. См.
[[project-moonwell-mw0-plan-2026-10-12]], [[feedback-enabled-feature-must-produce-rows]].
