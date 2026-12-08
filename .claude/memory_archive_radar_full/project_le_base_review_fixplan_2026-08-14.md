---
name: project-le-base-review-fixplan-2026-08-14
description: Ревью пайплайна le-base 2026-08-14 нашло блокер (неверная формула repaid → revert на каждом файре); работаем по чек-листу в docs/fixes/
metadata: 
  node_type: memory
  type: project
  originSessionId: 9a7ea9c2-2d07-4366-8493-4d62f9f8f9c6
  modified: 2026-08-14T08:51:33.855Z
---

2026-08-14: ревью пайплайна `liquidation_engine_base` по фактическому коду. Рабочий план фиксов —
`liquidation_engine_base/docs/fixes/2026-08-14_PIPELINE_REVIEW_FIXPLAN.md` (13 пунктов, чек-лист
внизу файла). Идём по нему последовательно в следующих сессиях — **читать его в начале любой
сессии по le-base**.

Главный вывод: 🔴 движок к бою не готов. Блокер **B1** — `morpho_adapter.build_liquidation:227`
считает `repaid = seized × price × lltv`, а Morpho Blue считает `seized_quoted / LIF`, где
`1/LIF = 0.7 + 0.3·lltv`. Правильная формула уже есть в том же репо
(`morpho_positions_fetcher._bonus_from_lltv`) — два места противоречат друг другу. Итог: flash
недобирает 4-10%, `approve(MORPHO, amount)` не покрывает pull → **revert на каждом файре** на
cbBTC/USDC ($1.28B) и USDe/USDC ($318M). `tests/test_morpho_calldata.py` закрепляет тот же баг.

Прочие блокеры: B2 (буфер flash 1% съедает incentive при lltv≥0.965), B3 (нет гейта глубины
пула — cbBTC/USDC маршрут всего $8.37M на UniV3), B4 (deadline 30s == TTL precalldata 30s → ноль
запаса на инклюзию).

**Пока B1 не закрыт — `SNIPER_DRY_RUN` держим `true`.**

**Why:** документ собран за одну сессию глубокого чтения кода + сверки с blue-api и CloudWatch;
пересобирать его заново дорого, а без него следующая сессия начнёт с нуля.

**How to apply:** перед работой по le-base открыть файл плана, взять первый незакрытый пункт
чек-листа, после фикса отметить ✅ прямо в таблице документа.

Связано: [[project-le-base-pipeline-doc-2026-08-14]] (описание пайплайна, ревьюится этим планом),
[[project-virginia-le-base-instance-2026-08-12]] (статус LIVE и инфра-риски — риск CPU-троттлинга
уже реализовался, см. C3), [[project-cpu-throttle-root-cause]],
[[project-le-base-phase6-dex-venue-research-2026-08-11]] (Aerodrome — пункт B3в).
