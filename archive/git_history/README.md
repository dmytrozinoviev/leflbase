# История git le-base (из репозитория Radar, снято 08.12.2026)

- `le_base_git_log_2026-12-08.txt` — все 784 коммита, трогавшие `liquidation_engine_base/` и сводки `.claude/` (хеш, дата, тема, файлы).
  По нему находить коммиты, на которые ссылаются VIRGINIA / MORPHO_PATHS / память (`ad75c744` и т.п.); сами коммиты — в `Radar/.git`
  (ветки `master` и `arb-engine-base`; для le-base они совпадают по коду).
- `stash0_WIP_br15_2026-10-30_le_base.patch` — незакоммиченная заначка `stash@{0}` от 30.10 (правка LY2 в `sniper_loop.py` / `sniper_oracle.py`
  + тест), часть про le-base. LY2 в текущем коде уже есть (`workers/sniper_oracle.py`, `sniper_loop.py`, `tests/test_ly_loop_yield_2026_10_29.py`) — заначка сохранена только для истории, применять не нужно.
- Удалённые из дерева каталоги (`liquidation_engine_base/analytics/` и др. арбитрумовские артефакты, Phase 4, авг.) — только в истории Radar.
