---
name: feedback-phantom-module-imports
description: "Три модуля v3, на которые ссылался код и докстринги, никогда не существовали — и все три провалились тихо"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: 18142ee1-631c-4a40-8b04-8aeb3b0be3d3
  modified: 2026-09-25T06:27:19.334Z
---

В `liquidation_engine_v3` нашлись **три** ссылки на модули, которых никогда не было в
истории репозитория (S13, 25.09.2026):

| Фантом | Кто ссылался | Что было сломано |
|---|---|---|
| `analysis.capital_allocator` | `core/unified_opportunity_engine.py`, обычный `import` | UOE не импортировался **ни разу за всё время жизни** |
| `queues.ranked_opportunity_queue` | тот же UOE, в `try` | второй отсутствующий импорт того же модуля |
| `analysis.cascade_detector` | докстринг `analysis/cascade_predictor.py` | у таблицы `cascade_events` не было писателя → команда `/cascade` всегда отвечала «каскадов не обнаружено» |

🔴 **Общее у всех трёх — провал был тихим.** UOE прикрыт `try/except` в
`tg/bot.py::_cmd_strategies`, который честно писал «UOE worker отключён» и выглядел как
штатное отключение, а не как несобираемый код. Отсутствие детектора каскадов выглядело
как спокойный рынок. Ни один не давал traceback в проде.

**Why:** «модуль помечен DORMANT» и «модуль невозможно импортировать» — разные вещи.
Первое обратимо флагом, второе требует написать недостающий код, и разницу не видно
ни из логов, ни из чтения вызывающей стороны.

**How to apply:** импортировать каждый модуль дерева поштучно — это секунды и ловит
класс целиком:

```python
for p in pathlib.Path(".").rglob("*.py"): importlib.import_module(...)
```

🔺 Прогонять **вне** `analytics/` и `scripts/`: там встречаются модули, делающие сетевые
вызовы и пишущие файлы прямо на импорте (`revert_forensics_0610` лезет в Alchemy,
`canary_v3` пишет `results_canary/*.jsonl`). Сам по себе этот факт — тоже находка.
Связано: [[feedback-dead-code-reference-is-a-token]],
[[project-s13-dead-code-2026-09-25]].
