---
name: reference-v3-local-venv
description: Локальный venv для liquidation_engine_v3 (тесты/импорты без деплоя) + pre-existing падающие тесты
metadata: 
  node_type: memory
  type: reference
  originSessionId: bb410794-069b-4850-b009-02b02834ab86
---

Локальная проверка кода v3 БЕЗ деплоя на сервер.

**venv:** `/Users/tehnoezh/Documents/Radar/liquidation_engine_v3/venv/` (Python 3.11, создан 2026-06-17).
В `--exclude='venv/'` деплоя — на сервер не уезжает. Зависимости: `requirements.txt` + `requirements-test.txt`.

**Команды:**
- импорт-чек всего графа: `./venv/bin/python -c "import main"` (исполнение под `if __name__` guard — безопасно)
- адаптеры/реестр: `./venv/bin/python -c "from core.adapters import registry; registry.init_adapters()"`
- тесты: `./venv/bin/python -m pytest -q`

**Pre-existing падающие тесты на чистом HEAD — baseline S2 (проверено 2026-09-23, `90a2e22a`):
`4 failed, 447 passed` (451 собрано).** Поимённо и с корнями — `liquidation_engine_v4/docs/08_BASELINE.md` §1.

1. `tests/test_sniper_gates.py::TestHappyPath::test_live_mode_calls_fire_async_coro`
2. `tests/test_sniper_gates.py::TestHappyPath::test_live_mode_records_fire`
   🔺 **Прежняя запись о причине была НЕВЕРНОЙ.** Не «локально патч `config.SNIPER_DRY_RUN`
   не пробрасывается» — патч пробрасывается, внутри фикстуры значение `False`, модуль один.
   Корень: `_run_aio` (`test_sniper_gates.py:48`) открывает **свой** `gates_open()` с
   `dry_run=True` по умолчанию и перекрывает внешний контекст вместе с его моками.
   Доказано: `run(_run_aio(dry_run=False))` проходит. Дефект теста, падает везде,
   а не только локально. Фикс — одна строка на тест (сессия S14/R4).
3. `tests/test_morpho_discovery.py::test_census_run_once_graceful_when_api_down`
4. `tests/test_morpho_discovery.py::test_census_zombie_prune_guarded_on_small_response`
   Тесты патчат `census._fetch_borrowers`, которого нет с 20.07 (`a485972c`: стал
   `_fetch_market_borrowers() -> dict[str, set]`). Проверяемое поведение в коде на месте.

**Устаревшие числа, которые больше не цитировать:** «2 failed, 223 passed» и
«2 failed + 3 corr-теста». Три corr-теста починены 04.07 (`cb0a30c7`), сюита выросла
225 → 451 теста. Связано с [[project-v3-adapter-layer]].
