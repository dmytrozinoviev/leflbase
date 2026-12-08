---
name: cpu-throttle-root-cause
description: "Кризис свежести watchlist (attack_refresh таймауты, stale liq_price, медленный Phase2) на Ohio вызван CPU-голоданием/троттлингом t3.medium, а НЕ RPC или логикой кода"
metadata: 
  node_type: memory
  type: project
  originSessionId: 7ac1fe6a-9ca1-4ad8-8b80-6287810ca871
---

**Корень кризиса свежести (обнаружен 2026-05-26): radar CPU-starved на t3.medium (2 vCPU), инстанс троттлится AWS по исчерпанным CPU-кредитам.**

Симптомы, которые два дня лечили патчами в `attack_window_refresh_worker.py` (26+ BUG-фиксов: circuit breaker, fallback pool, nested ThreadPoolExecutor, direct-fallback, Connection:close): attack_refresh циклы 6–25s + `0/15`/`0/5` timeouts, `stale_positions` растёт до ~870/910, Phase2/sentinel 10–31s, и регрессия через 2–3 минуты после КАЖДОГО рестарта.

**Доказательства (прямые пробы с Ohio, 2026-05-26):**
- `aggregate3(15)` keep-alive провайдером = **0.3–0.4s**; воркер-стайл (Connection:close, свежий провайдер) = 1.5–1.8s. Живой воркер = 6–12s timeout.
- ВСЕ читающие endpoint'ы здоровы: RPC_NATIVE/ANKR/INFURA/NODEREAL/WARM/Alchemy дают `aggregate3(5)` за 0.6–0.9s. Гипотеза «мёртвые endpoint'ы в fallback-пуле» — ОПРОВЕРГНУТА.
- `vmstat`: **CPU steal `st` = 34→63→80→80%** (AWS отбирает CPU), run queue `r`=12–36 на 2 ядра, idle→0.
- Процесс radar: **141 тред, ~150% CPU из 200%**, load average 2.6–2.9 постоянно, uptime 7 дней. radar — доминирующий потребитель (113%); делит 2 vCPU с leadshub-main/subscription, linkedin-bot, nginx (см. [[MEMORY]] OHIO).

**Механизм:** Python GIL + перегруженные 2 ядра → тред attack_refresh не успевает получить CPU/GIL, чтобы за/раскодировать ABI → `result(timeout=12)` истекает по WALL-CLOCK, хотя сам RPC <1s. Рестарт не добавляет CPU-кредитов → регрессия неизбежна. Накопленная timeout/circuit машинерия (брошенные треды) УХУДШАЛА contention.

**Why:** инстанс t3.medium (burstable) недоразмерен для latency-бота на 141 тред + делится с 3 другими проектами; sustained 150% CPU выжигает кредиты → standard-mode throttle.

**РЕШЕНО 2026-05-26:** ресайз in-place `t3.medium`→`c6i.xlarge` (4 dedicated vCPU, не burstable → нет credit-троттла). Результат: steal 0, idle 71%, attack_refresh циклы 0.7–0.9s (было 6–25s), 0 timeouts, HOT gate_stale=0 (p95 13s), WARM рассасывается, RTT 2ms сохранён. Привязан Elastic IP `3.21.95.71`. Детали: [[MEMORY]] OHIO + docs/2026-05-26_ROOT_CAUSE_CPU_THROTTLE.md.

**How to apply:** НЕ добавлять фикс №27 в attack_refresh, пока CPU не починен. Реальный фикс — инфраструктурный: перенести radar на dedicated-CPU инстанс (c-family, ≥4 vCPU, не T-series burstable), желательно на отдельную машину. ПОДТВЕРЖДЕНО CloudWatch 2026-05-26: `CPUCreditBalance`≈0.0019 (пришпилен к нулю весь час, не копится), surplus=0 → standard mode + нулевой баланс = троттл до baseline. Вторично — снизить CPU-footprint самого бота (141 тред, 15ms busy-poll loops). Перед любым новым патчем attack_refresh сначала проверять `vmstat 1` (steal) и `ps -o nlwp,%cpu`.

Связанный вторичный баг: Phase 2 `_oracle_poll_and_fire` (sniper_loop.py:577,621) шлёт `latestRoundData()` (eth_call) на RPC_EXEC_PRIMARY=arb1-sequencer, который возвращает -32601 на любой eth_call → HTTP round-poll структурно не работает, молча деградирует в WS-only. Killer-фича sequencer'а (2ms RTT) валидна ТОЛЬКО для sendRawTransaction (broadcast), не для чтений.

## Update 2026-06-10: GIL/event-loop contention на c6i.large — ложные SENTINEL_LAG

SENTINEL_LAG алерты («arb1 CDN degraded?») оказались НЕ про RPC: замер curl с Ohio
(реальная форма запроса sentinel) — все провайдеры 60–230ms, а wall-time вокруг await
внутри бота — спайки 1.1–4.9s. Это ожидание GIL/event-loop: одиночный hot_main-тред
конкурирует с десятками sync-тредов на 2 vCPU (c6i.large после даунгрейда 2026-06-03).
Фиксы: FIX-READ-W3-SHARED (общий кэш тёплых AsyncWeb3, slow-cooldown по URL),
_READ_ROTATE_SLOW_MS=2500. Правило диагностики: SENTINEL_LAG с РАЗНЫМИ URL в алертах =
CPU contention (думать про c6i.xlarge), с одним URL = реальная деградация провайдера.
