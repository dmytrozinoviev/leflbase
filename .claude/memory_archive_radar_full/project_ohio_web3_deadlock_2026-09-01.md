---
name: project-ohio-web3-deadlock-2026-09-01
description: "Ohio 01-05.09 — 4 суток паралича из-за дедлока web3; закрыты патч, сторож живости, persist decision_misses, фантом debt-side"
metadata: 
  node_type: memory
  type: project
  originSessionId: ab206765-6b9d-4874-8db8-62432689abf8
  modified: 2026-09-06T07:03:35.703Z
---

**Инцидент 2026-09-01 10:11:11 → 2026-09-05 18:41 UTC (4 дня 8 ч).** Ohio не мог
выстрелить: 27 потоков в дедлоке web3. Найдено случайно при разборе пролива
04.09 — по вопросу «почему нет ни одной строки `[SNIPER]`». Полный разбор и
дампы py-spy: `liquidation_engine_v3/docs/incidents/2026-09-01_WEB3_LOCK_DEADLOCK.md`.
Коммит `b5f7a7ea`, задеплоен и перезапущен 2026-09-06 06:59 UTC.

**Why:** механика дедлока и правило проверки — в
[[feedback-web3-lock-deadlock-liveness-vs-alive]]. Здесь — что именно закрыто и
что осталось.

**How to apply:**

Закрыто (всё в v3, задеплоено):
- `core/web3_lock_fix.py` — лок поэкземплярный + корректный `async_lock`.
- `workers/liveness_watchdog.py` — опрос `unhealthy_workers()` раз в 60 с,
  запись в `worker_health`, Telegram на переходе «жив → молчит». Тег `[LIVENESS]`,
  не путать с `[SUPERVISOR]` из `main.py` (тот респавнит мёртвые потоки).
- `analysis/replay_simulator.record_miss` — был заглушкой `pass` при 5 местах
  вызова; теперь пишет в `decision_misses` через очередь + демон-тред.
  🔴 На проде строк ещё НЕ было (нужен реальный reject) — проверить после
  первого пролива, что таблица наполняется.
- `config.DEBT_LIQ_MAX_AGE_SEC = 900` — fail-closed скип долгового пересечения
  по протухшему порогу; `cache/hf_cross_cache` теперь ключуется `(borrower, side)`.

Открыто:
1. `position_breakdown_worker` — 4 потока под ОДНИМ именем: смерть части не
   видна сторожу живости.
2. `sniper_loop`, `sniper_receipt`, `ff_worker_*` heartbeat не шлют вовсе.
3. Завести issue в апстрим web3.py; следить за версией.
4. Долговое пересечение — уровневый тест (`debt_hf < 1.0`, cooldown 5 с), а
   коллатеральное — рёберное. Исполнение намеренно не трогали, расхождение
   стоит решить осознанно.
