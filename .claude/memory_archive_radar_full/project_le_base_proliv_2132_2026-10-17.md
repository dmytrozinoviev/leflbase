---
name: project-le-base-proliv-2132-2026-10-17
description: "le-base пролив 17.10 21:32–21:38: 98.6% ($17.4k) Atlas в своей tx разлока, достижимо ≈$245 бэкрана; PR2132 A+B ab0dcac0 (FAST_PREP / GATE_FAST_EST) — LIVE 18.10 05:54; SEQ 07:35; FBLAT 07:52"
metadata:
  node_type: memory
  type: project
  originSessionId: d2732de6-39fe-449f-b9bd-16bf11895d1f
  modified: 2026-10-18T05:34:06.618Z
---

Пролив 17.10 21:32–21:38 UTC (cbXRP/cbADA/cbDOGE Morpho): 67 ликвидаций ≈ $17.6k. 39 позиций ≈ $17.4k Atlas ликвидировал в самой tx разлока (недостижимо); 28 позиций ≈ $245 — бэкранеры на +3…+7 tx в ТОМ ЖЕ флешблоке (чаевые 1.3–10 gwei). Наши заранее подписанные выстрелы cbADA ушли +5 мс после разлока, но легли флешблоком позже (idx 841→1013).

Причины опоздания: A — `arm_live` фид→refresh_once пулов→confirm последовательно, узлы в 429/таймаутах → ~5 с, Atlas разлочил через 3–3.7 с → 0 подписей на раундах 23/32 цели; B — гейт строил план v5 в цикле событий до проверки preconf_liquidated (LOOP_STALL до 1 с).

Фикс `ab0dcac0` (флаги SVR_SHOT_FAST_PREP, MORPHO_GATE_FAST_EST, по умолчанию 1), разбор `liquidation_engine_base/docs/fixes/2026-10-18_PROLIV_2132.md` (`2b982243`). LIVE 18.10 05:54:11 UTC, бэкап `backups/pre_PR2132_20261018_055342/`; деплой сначала блокировал auto mode — [[feedback-auto-mode-blocks-prod-writes]]. Деплой-скрипт в heredoc: ssh без `-n` съедает stdin.

SEQ `3599ce64` (выстрел в секвенсер своими потоками, ack ~10 мс вместо send p50 82/p90 401) — LIVE 07:35 (деплой владельца, с MW-REST). FBLAT `b6e17ef1` LIVE 07:52: кадр потока приходит через ~30 мс (index 0 p50 32 от ts−2), разбор <1 мс, recv→seen 1–9 мс → путь кадр→секвенсер ≈ 40–50 мс = следующий флешблок.

**Why:** реакцией на кадр не встать в флешблок Atlas; если бэкранеры там же — у них доступ раньше кадра. Проверка — пробник `data/probes/fblat_6h_20261018.jsonl` (поле `all` у кадров с метаколом) на первой ликвидации.
**How to apply:** приёмка по событию — `[SVR_SHOT] prep_steps … fast=on signed>0`, `[MORPHO_GATE] est_stats`. Связано: [[project-le-base-proliv-1303-2026-10-15]].
