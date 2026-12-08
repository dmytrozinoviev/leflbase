"""PSW2 (06.11): профит owner → полосы СРАЗУ после взятия, а не cron раз в 6 ч.

Владелец: «чтоб сразу переносилось назад на полосы … чтоб мы не пропустили из-за недостаточного баланса».
cbXRP 2301 (07:04): VT6 принесла $65 USDC на owner, а ставку следующего раунда резал баланс полосы V6 (хочу 25 → 7.74
gwei) — до ближайшего cron (`17 */6`) профит лежал бы мёртвым.

kick(why) — из мест, где движок фиксирует взятие с профитом (пачка V6, VT2, одиночные). Отдельная нить ждёт
SWEEP_KICK_DELAY_SEC (взятия одного раунда — одним запуском) и запускает `scripts/owner_profit_sweep.py <.env> --go`
отдельным процессом: подписывает только owner, nonce полос и движок не трогает; параллельные запуски (cron/руками)
режет flock самого скрипта. Пришло новое взятие во время запуска — ещё один запуск после него. Не бросает.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import config

_ev = threading.Event()
_lock = threading.Lock()
_started = [False]
_stats = {"kicks": 0, "runs": 0, "last_rc": None, "last_why": ""}

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def enabled() -> bool:
    return bool(getattr(config, "SWEEP_ON_PROFIT", True)) and not bool(getattr(config, "SNIPER_DRY_RUN", False))


def kick(why: str = "") -> None:
    if not enabled():
        return
    with _lock:
        _stats["kicks"] += 1
        _stats["last_why"] = why
        if not _started[0]:
            _started[0] = True
            threading.Thread(target=_loop, daemon=True, name="owner_sweep").start()
    _ev.set()


def _cmd() -> list:
    env_path = os.path.join(_ROOT, ".env")
    return [sys.executable, os.path.join(_ROOT, "scripts", "owner_profit_sweep.py"), env_path, "--go"]


def _run_once() -> int | None:
    log = str(getattr(config, "SWEEP_LOG", "") or os.path.expanduser("~/probes/sweep/cron.log"))
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        with open(log, "a") as f:
            f.write(f"--- kick {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} ({_stats['last_why']})\n")
            f.flush()
            p = subprocess.run(_cmd(), cwd=_ROOT, stdout=f, stderr=subprocess.STDOUT,
                               timeout=float(getattr(config, "SWEEP_TIMEOUT_SEC", 300.0)))
        return p.returncode
    except Exception as e:  # noqa: BLE001
        print(f"[SWEEP] запуск не удался: {type(e).__name__}: {str(e)[:120]}")
        return None


def _loop() -> None:
    while True:
        _ev.wait()
        time.sleep(float(getattr(config, "SWEEP_KICK_DELAY_SEC", 3.0)))
        _ev.clear()                        # взятия за задержку — этим же запуском; новые после — следующим
        rc = _run_once()
        with _lock:
            _stats["runs"] += 1
            _stats["last_rc"] = rc
        print(f"[SWEEP] профит owner → полосы: запуск по взятию ({_stats['last_why']}) rc={rc}")


def stats() -> dict:
    with _lock:
        return dict(_stats)
