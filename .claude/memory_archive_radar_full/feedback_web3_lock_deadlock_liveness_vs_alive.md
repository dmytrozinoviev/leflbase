---
name: feedback-web3-lock-deadlock-liveness-vs-alive
description: "Дедлок web3 парализовал v3 на 4 суток при внешне живом сервисе; «поток жив» ≠ «поток работает», проверять py-spy"
metadata: 
  node_type: memory
  type: feedback
  originSessionId: ab206765-6b9d-4874-8db8-62432689abf8
  modified: 2026-09-06T07:03:17.527Z
---

Движок может быть **полностью парализован при идеальных внешних признаках**.
Инцидент Ohio 2026-09-01 10:11 → 2026-09-05 18:41 (4 суток): 27 потоков,
включая `sniper_loop`, `sniper_receipt` и все 4 `breakdown`, стояли на
`with self._lock` в `web3/_utils/http_session_manager.py:89`. При этом
`systemctl` — active, `NRestarts=0`, цены шли, Telegram слал алерты.

**Why:** два дефекта web3 7.14.1, которые срабатывают только вместе и только на
нашей конфигурации (синхронные `HTTPProvider` + `AsyncHTTPProvider` в одном
процессе): `HTTPSessionManager._lock` — атрибут КЛАССА (один лок на процесс), а
`async_caching.async_lock` теряет захват при отмене корутины и вдобавок
освобождает лок, которого не брал. Закрыто патчем `core/web3_lock_fix.py`
(применяется в `main.py` до первого провайдера) + тесты `test_web3_lock_fix.py`,
которые упадут, когда апстрим починят — тогда патч можно снимать.

**How to apply:**
- «Молчит в логах» — НЕ доказательство, что воркер корректно бездействует.
  Первым делом `sudo py-spy dump --pid <pid> --locals` (py-spy стоит на Ohio в
  `/usr/local/bin`). Два-три дампа с интервалом ~12 с: одинаковый состав
  залипших = вечная блокировка, не контенция. `--locals` даёт endpoint, метод и
  `start` — момент залипания каждого потока.
- **`thread.is_alive()` ловит смерть, а не паралич.** Супервизор в `main.py`
  проверяет именно его, поэтому 4 суток молчал. Живость проверяется только
  heartbeat'ом — теперь этим занят `workers/liveness_watchdog.py`.
- Дешёвый детект того же класса без SSH: расхождение свежести таблиц. Если
  `price_updates` текущая, а `positions`/`pipeline_latency` замерли на одной и
  той же секунде — встал `position_breakdown_worker`, а с ним, скорее всего, и
  остальные. У `watchlist_live` тогда 100% строк с протухшим `liq_price_updated_at`.
- Побочный симптом паралича — фантомные `CROSS_UP_DEBT` и Telegram-спам по
  одному заёмщику: `debt_liq_price` протухает вместе с ончейн-якорем, и защита
  `FIX-DEBT-PHANTOM` (требует свежий якорь) перестаёт работать. См.
  [[project-ohio-web3-deadlock-2026-09-01]].
