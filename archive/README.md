# Архив — устаревшие документы (11.10.2026)

Здесь лежит то, что описывает прошлое состояние проекта и **не должно читаться как текущее**. Ничего не удалено — только
перенесено, история сохранена в git (`git log --follow`). Актуальная карта проекта — [`../README.md`](../README.md).

| что | было | почему в архиве | что вместо |
|---|---|---|---|
| `codex-context_2026-03/` | `.codex-context/` | снимок контекста для Codex на 29.03 (до v3) | `../README.md`, `.claude/OHIO.md`, `liquidation_engine_v4/docs/` |
| `ПЕРЕЕЗД-С-AWS.md` | корень | выбор площадки для le-base (21.09), «решение не принято» — решено: le-base на Lightsail с 27.09 | `.claude/VIRGINIA.md` |
| `V3-РЕСУРСЫ-И-СЕРВЕР.md` | корень | ресурсы v3 на c6i.large (21–23.09); с 26.09 — c8g.medium. Замеры из него цитируются в `liquidation_engine_v4/docs/02–04` и в комментариях `liquidation_engine_v3/config.py`, `main.py` | `.claude/OHIO.md`, `liquidation_engine_v4/docs/02_MEASUREMENTS.md` |
| `market_map_2026-08/` | `market_map/` | срез TVL лендингов на 03.08 | `liquidator_market_analysis/market_scan_2026-10/` |
| `STRATEGY_EXPANSION_RESEARCH_2026-06-12.md` | `liquidation_engine_v3/` | исходная карта стратегий (июнь) | `liquidator_market_analysis/market_scan_2026-10/ИТОГ_2026-10-11.md`, `new_directions/README.md` |
| `paperclp.md` | корень | заметка о запуске paperclip (март) | — |

Удалено совсем (11.10, решение владельца): `.claude/my-skill/` — мартовские skills и референсы (roadmap, PRD, Blueprint,
ADR и др.) периода до v3; в git-истории до коммита этой уборки.
