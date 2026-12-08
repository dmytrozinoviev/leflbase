---
name: project-gate-logging-patch-a
description: "Патч A (2026-06-13) — движок теперь логирует ВСЕ гейт-скипы, а не только GATE0"
metadata: 
  node_type: memory
  type: project
  originSessionId: 116cb86f-d8ed-4c0e-834b-52234ec85bfa
---

**Патч A — полное логирование гейт-скипов в движке** (2026-06-13, второй санкционированный патч «замороженного» движка после G1 — см. [[project-dashboard-no-engine-changes]]).

**Зачем:** до патча `liq_gate_skips` персистил ТОЛЬКО `GATE0` (revert-блок/кулдаун). Остальные ~55 reason'ов (Gate 1/2/5/6/7/9, oracle 12/12b/12s, corr 11, pool, borderline, …) шли через `_skip(reason)` — это **in-memory счётчик**, печатался в консоль строкой `[SNIPER] skips/60s:` раз в 60с и обнулялся. → невозможно было узнать, КАКОЙ гейт нас заблокировал, и эффект прятался в статусе `WATCHED_NO_ATTEMPT` (на дашборде ~200 «тихих пропусков»), а `GATE_BLOCKED` показывал лишь ~6.

**Что сделано** (`liquidation_engine_v3/workers/sniper_gates.py`, деплой хирургический — scp одного файла + `systemctl restart radar`):
- `_GS_CTX: ContextVar` ставится в начале `_try_execute_aio` = `(borrower, coll, debt, hf, t_wake, pos)`;
- `_REASON_GATE` — карта 55 reason'ов → имена гейтов (`GATE9_stale`, `GATE12_oracle`, `GATE11_corr`, …; незнакомые → `GATE_<reason>`);
- `_skip(reason)` теперь дополнительно зовёт `_log_gs(...)` через контекст (та же очередь/throttle 8с/HF<1.008-фильтр, что у GATE0) — hot-path-safe, fire-and-forget, **логика гейтов не тронута**;
- удалены 2 дублирующих явных `_log_gs("GATE0_*")` (теперь их делает `_skip`).

**Проверено:** после рестарта в `liq_gate_skips` пошли `GATE11_corr`, `GATE7_no_precompute` и т.д., ошибок нет.

**Не покрыто:** batch-путь `_try_execute_batch_aio` не зовёт `_skip` → его скипы пока не логируются (меньшинство).

**Дашборд:** ничего менять не нужно было — `gate_skips_archive` + outcome-логика работают с любыми именами гейтов. Виджет «Скипы по гейтам × исход» на странице «Исполнения» теперь наполняется всеми гейтами; outcome (`competitor_took` = гейт стоил денег / `recovered` = защитил) даёт ответ «верно ли гейт блокирует». Данные накапливаются с 2026-06-13 (старые периоды в БД — только GATE0).
