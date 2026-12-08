"""LV (15.10): сторож живости Morpho-снайпера на уровне логики.

DL-c (`morpho_gate.confirm_pool_watchdog`) ловит только заклинивший пул confirm. Снайпер может замолчать и по другой
причине при живом процессе и живом event loop: 15.10 корутины гейта ждали вечно, `LOOP_LAG` был в норме, процесс жив,
пробуждения шли — а отбора кандидатов и выстрелов не было 2.5 ч. Два прямых признака:

  A. вход в гейт (`try_execute_morpho`) висит дольше MORPHO_LIVENESS_GATE_STUCK_SEC;
  B. после пробуждения Morpho (`MORPHO_WAKE`) за MORPHO_LIVENESS_WAKE_SEC не было ни одного прохода отбора кандидатов.

Признак держится порог (A/B) → строка `[SNIPER_LIVENESS] 🔴` + TG; A дольше EXIT с → выход процесса (systemd поднимет).
B по умолчанию только алерт (исторически проходы не логировались — проверить ложные тревоги на прошлом нельзя);
перезапуск по B — MORPHO_LIVENESS_EXIT_ON_WAKE=1. EXIT=0 — только алерты. Отметки — счётчики под локом, без I/O: вызываются из горячего пути.
"""

from __future__ import annotations

import itertools
import threading
import time

import config

_lock = threading.Lock()
_inflight: dict = {}                 # id → (monotonic входа, метка)
_ids = itertools.count(1)
_last_wake = 0.0                     # monotonic последнего MORPHO_WAKE
_last_pass = 0.0                     # monotonic последнего прохода отбора кандидатов Morpho
_t_start = time.monotonic()


def note_wake() -> None:
    global _last_wake
    with _lock:
        _last_wake = time.monotonic()


def note_pass() -> None:
    global _last_pass
    with _lock:
        _last_pass = time.monotonic()


def gate_enter(label: str = "") -> int:
    i = next(_ids)
    with _lock:
        _inflight[i] = (time.monotonic(), label)
    return i


def gate_exit(i: int) -> None:
    with _lock:
        _inflight.pop(i, None)


def check(now: float | None = None) -> list:
    """Список сработавших признаков [(код, возраст_с, описание)]; пусто — снайпер жив."""
    now = time.monotonic() if now is None else now
    gate_s = float(getattr(config, "MORPHO_LIVENESS_GATE_STUCK_SEC", 60.0))
    wake_s = float(getattr(config, "MORPHO_LIVENESS_WAKE_SEC", 60.0))
    out = []
    with _lock:
        oldest = min(_inflight.values(), default=None)
        lw, lp, n_in = _last_wake, _last_pass, len(_inflight)
    if oldest is not None and now - oldest[0] >= gate_s:
        out.append(("gate_stuck", now - oldest[0], f"вход в гейт висит (в работе {n_in}, старейший {oldest[1]})"))
    if lw and lw > lp and now - lw >= wake_s:
        out.append(("wake_unserved", now - lw, "пробуждение Morpho без прохода отбора кандидатов"))
    return out


def watchdog() -> None:
    """Поток сторожа (main.start_workers)."""
    import os
    from core.kill_switch import KILL_EVENT
    period = max(1.0, float(getattr(config, "MORPHO_LIVENESS_PERIOD_SEC", 10.0)))
    grace = float(getattr(config, "MORPHO_LIVENESS_GRACE_SEC", 300.0))
    exit_s = max(0.0, float(getattr(config, "MORPHO_LIVENESS_EXIT_SEC", 180.0)))
    exit_codes = {"gate_stuck"} | ({"wake_unserved"} if getattr(config, "MORPHO_LIVENESS_EXIT_ON_WAKE", False) else set())

    def _tg(text: str) -> None:
        try:
            from tg import notifier as _tg_n
            _tg_n.send_direct(text)
        except Exception:
            pass

    alerted: dict = {}                       # код → True, пока признак держится
    while not KILL_EVENT.wait(period):
        if time.monotonic() - _t_start < grace:          # старт: книга собирается, снайпер ещё не в работе
            continue
        hits = check()
        codes = {h[0] for h in hits}
        for code in [c for c in alerted if c not in codes]:
            alerted.pop(code)
            print(f"[SNIPER_LIVENESS] 🟢 {code} снят", flush=True)
            _tg(f"🟢 <b>SNIPER LIVENESS</b> — <code>{code}</code> снят")
        for code, age, what in hits:
            if code not in alerted:
                alerted[code] = True
                print(f"[SNIPER_LIVENESS] 🔴 {code} {age:.0f} с — {what}", flush=True)
                _tg(f"🔴 <b>SNIPER LIVENESS</b> — {what}, {age:.0f} с; Morpho-снайпер не работает"
                    + (f"; рестарт после {exit_s:.0f} с" if exit_s and code in exit_codes else ""))
            if exit_s and code in exit_codes and age >= exit_s:
                print(f"[SNIPER_LIVENESS] {code} {age:.0f} с → выход процесса (systemd поднимет)", flush=True)
                _tg(f"🔴 <b>SNIPER LIVENESS</b> — {code} {age:.0f} с, процесс перезапускается")
                time.sleep(3.0)                              # TG-очередь успевает отправить
                os._exit(1)
