"""PW (19.10): сторож продвижения — тревога в TG, когда путь движка перестал двигаться.

18.10 morpho_discovery стоял 05:54→20:30 (Tenderly -32602 без ротации), 15.10 Morpho-снайпер — 2.5 ч (deadlock
пула confirm): процесс жив, потоки живы, журнал молчит — «жив» ≠ «работает». Здесь отметка ставится только там,
где путь реально сдвинулся (курсор логов, успешный проход, кадр потока), и судится возраст последней отметки.

  discovery    — курсор morpho_discovery сдвинулся (новые заёмщики, эвикшен, missed_liquidations)
  oracle_logs  — getLogs AnswerUpdated прошёл (цены фидов)
  attack_sweep — проход morpho_attack_refresh прочитал позиции у порога
  flashblocks  — кадр потока флешблоков (разлоки, transmit, чужие ликвидации)
  moonwell     — курсор логов Moonwell сдвинулся

Обязательные пути тревожат и тогда, когда за PROGRESS_WATCH_GRACE_SEC после старта ни разу не отметились;
необязательные (flashblocks, moonwell — бывают выключены флагом) — только после первой отметки.
Снайпер Morpho сторожит services/sniper_liveness (LV), здесь его нет. mark() — запись в dict, без I/O.
"""

from __future__ import annotations

import time

import config

# имя → (порог по умолчанию, с; обязательный; что встало)
_CHECKS: dict[str, tuple[float, bool, str]] = {
    "discovery":    (600.0, True,  "discovery Morpho: курсор логов стоит — новые заёмщики и промахи не пишутся"),
    "oracle_logs":  (120.0, True,  "опрос оракулов (getLogs AnswerUpdated) не проходит — цены не обновляются"),
    "attack_sweep": (120.0, True,  "morpho_attack: проходы по позициям у порога не идут"),
    "flashblocks":  (60.0,  False, "поток флешблоков: нет кадров — разлоки и чужие ликвидации не видны"),
    "moonwell":     (600.0, False, "Moonwell: курсор логов стоит"),
}
_last: dict[str, float] = {}         # имя → monotonic последней отметки
_t_start = time.monotonic()


def mark(name: str) -> None:
    _last[name] = time.monotonic()


def _threshold(name: str) -> float:
    return float(getattr(config, f"PROGRESS_WATCH_{name.upper()}_SEC", _CHECKS[name][0]))


def stale(now: float | None = None) -> list:
    """[(имя, возраст_с, что встало)] — пути, стоящие дольше порога."""
    now = time.monotonic() if now is None else now
    grace = float(getattr(config, "PROGRESS_WATCH_GRACE_SEC", 300.0))
    out = []
    for name, (_thr, required, what) in _CHECKS.items():
        t = _last.get(name)
        if t is None:
            if not required or now - _t_start < grace:
                continue
            age = now - _t_start
        else:
            age = now - t
        if age >= _threshold(name):
            out.append((name, age, what))
    return out


def _fmt(age: float) -> str:
    return f"{age / 60:.0f} мин" if age >= 120 else f"{age:.0f} с"


def watchdog() -> None:
    """Поток сторожа (main.start_workers)."""
    from core.kill_switch import KILL_EVENT
    if not getattr(config, "PROGRESS_WATCH_ENABLED", True):
        print("[PROGRESS_WATCH] выключен (PROGRESS_WATCH_ENABLED=0)")
        return
    period = max(5.0, float(getattr(config, "PROGRESS_WATCH_PERIOD_SEC", 30.0)))
    repeat = float(getattr(config, "PROGRESS_WATCH_REPEAT_SEC", 1800.0))

    def _tg(text: str) -> None:
        try:
            from tg import notifier as _tg_n
            _tg_n.send_direct(text)
        except Exception:
            pass

    print(f"[PROGRESS_WATCH] started — пути {', '.join(_CHECKS)}; проверка раз в {period:.0f} с")
    alerted: dict[str, float] = {}           # имя → monotonic последней тревоги
    while not KILL_EVENT.wait(period):
        now = time.monotonic()
        hits = stale(now)
        names = {h[0] for h in hits}
        for name in [n for n in alerted if n not in names]:
            alerted.pop(name)
            print(f"[PROGRESS_WATCH] 🟢 {name} снова движется", flush=True)
            _tg(f"🟢 <b>le-base</b> — <code>{name}</code> снова движется")
        for name, age, what in hits:
            first = name not in alerted
            if first or now - alerted[name] >= repeat:
                alerted[name] = now
                print(f"[PROGRESS_WATCH] 🔴 {name} стоит {_fmt(age)} — {what}", flush=True)
                _tg(f"🔴 <b>le-base</b> — {what}; стоит {_fmt(age)}"
                    + ("" if first else " (всё ещё)"))
