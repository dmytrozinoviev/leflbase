---
name: project-s24-arm-graviton4-faster-than-x86
description: "S24 (23.09.2026) — ARM годен для горячего пути, но только Graviton4; c7g хуже x86, а «ECDSA 8 мс» оказалось наполовину GIL"
metadata: 
  node_type: memory
  type: project
  originSessionId: 945dcb76-2768-446b-9426-37f92a35d243
  modified: 2026-09-23T19:38:37.640Z
---

Сессия **S24** плана `liquidation_engine_v4/docs/07_SESSION_PLAN.md`, закрыта 23.09.2026,
коммит `58dd6b89`. Замер на трёх одноразовых инстансах us-east-2 (`c6i.large` x86 = тип прода,
`c7g.large` Graviton3, `c8g.large` Graviton4), прод не тронут, машины погашены.

**Три факта, которые не надо перепроверять:**

1. **Сборки под ARM нет вообще.** Все C-расширения проекта приехали готовыми колёсами
   `manylinux_2_17_aarch64` — `coincurve`, `ckzg`, `cytoolz`, `bitarray`, `pycryptodome`,
   `pydantic_core` и `psycopg2-binary`. `build-essential` не понадобился, установка 6.7 с.
   Тесты на ARM: `483 passed / 0 failed`, как в baseline.
2. **Семейство важнее архитектуры.** `_try_presign` целиком (10 подписей), p50:
   x86 **3.69 мс** · Graviton3 `c7g` **4.03 мс (+9%, ХУЖЕ x86)** · Graviton4 `c8g`
   **2.50 мс (−32%)**. «ARM» без указания поколения — не ответ.
3. 🔴 **`c6i.large` = одно физическое ядро с HT; `c8g.large` = два настоящих ядра.**
   Для сплита на два процесса (Блок C) это весомее, чем 32% на подписи.

**Что опровергнуто:** число «ECDSA ~8 мс» из `01_PIPELINE.md` §4.1 завышено — на пустой
машине того же типа весь presign стоит 3.7 мс. Примерно половина наблюдаемых 8 мс — **GIL
и очередь на нагруженном интерпретаторе**, а не криптография. Это довод *за* сплит.

**Ловушка, которую проверять всегда:** `eth_keys` без `coincurve` не падает, а тихо уходит
на чистый Python (~10× медленнее, **ни одной ошибки в логе**). Проверять активный бэкенд
(`get_backend_class().__name__` → `CoinCurveECCBackend`), а не факт импорта. Родня
[[feedback-transient-rpc-error-must-not-be-a-verdict]] — успешный импорт ≠ рабочий бэкенд.

**Инструмент:** `liquidation_engine_v3/scripts/bench_sign_arch.py` (движок не импортирует).

🔺 **Обновлено 26.09:** Cost Explorer у `ec2-temp-test` **работает**; `pricing:GetProducts` и `savingsplans:*` — нет. Обход: on-demand — публичный прайс `b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/US East (Ohio)/Linux/index.json` (gzip), RI — `aws ec2 describe-reserved-instances-offerings`. Таблица цен — 07_SESSION_PLAN, карточка S25.
Связано: [[project-v4-refactor-plan-2026-09-22]], [[project-ohio-egress-cost-breakdown-2026-08-12]].
