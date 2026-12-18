"""Пауза и сторож.

Пауза (kill): файл data/STOP или /pause до момента. Пока на паузе — новых постановок и перекатов нет (стоящие tx
истекают сами за ≤ 15 с), наблюдение идёт. Стопы убытка — на событие, не на сутки (урок 8).

Сторож: цикл событий не отвечает дольше `stall_s` (зависшее ожидание, deadlock — урок 28; web3 на Ohio висел 4 суток)
→ `os._exit(3)` из отдельного потока, systemd перезапускает. Задержка цикла меряется постоянно (lag_ms).
G19: тот же поток, пока пульс цикла просрочен, снимает стек главного потока — событие `loop_lag` называет место
(`where`: до 3 разных строк кода le2 и библиотечный кадр под ними), а не только величину.
"""
from __future__ import annotations

import asyncio
import gc
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable


class Control:
    """Пауза — общая для процессов (16.12, разрезка 3а: команды TG принимает наблюдатель, tx ставит движок): файл
    data/STOP (бессрочно, руками) и data/PAUSE («до unix-времени<TAB>причина», пишет /pause). Файл перечитывается
    только при смене mtime."""

    def __init__(self, stop_file: Path):
        self.stop_file = stop_file
        self.pause_file = stop_file.with_name("PAUSE")
        self.pause_until = 0.0
        self.pause_why = ""
        self._mtime: tuple | None = None
        self.broken = False                             # data/PAUSE не читается

    def pause(self, minutes: float, why: str = "", extend_only: bool = False) -> bool:
        """Поставить паузу на `minutes`. extend_only (TG, ревью 18.12): стоящую более длинную паузу (M1 «до разбора»
        после второго отката, битый карантин) не укорачивать и не перезаписывать — False; снять её — только /resume."""
        until = time.time() + minutes * 60
        if extend_only and (self.stop_file.exists() or (self.paused() and (self.broken or self.pause_until >= until))):
            return False                                # битый PAUSE — бессрочно до /resume (ревью 18.12)
        self.pause_until = until
        self.pause_why = why or "ручная пауза"
        self.pause_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.pause_file.with_name("PAUSE.tmp")
        tmp.write_text(f"{self.pause_until}\t{self.pause_why}")
        if extend_only:                                 # между проверкой и записью другой процесс мог поставить
            self._mtime = None                          # паузу длиннее (движок: «до разбора») — перечитать
            self._read()
            if self.broken or self.pause_until >= until:
                tmp.unlink(missing_ok=True)
                return False
            self.pause_until, self.pause_why = until, why or "ручная пауза"
        os.replace(tmp, self.pause_file)
        return True

    def resume(self) -> None:
        self.pause_until, self.broken, self._mtime = 0.0, False, None
        self.pause_file.unlink(missing_ok=True)

    def _read(self) -> None:
        try:
            st = self.pause_file.stat()
        except OSError:
            self.pause_until, self._mtime, self.broken = 0.0, None, False
            return
        sig = (st.st_mtime_ns, st.st_ino, st.st_size)
        if sig != self._mtime:
            try:
                until, _, why = self.pause_file.read_text().partition("\t")
                self.pause_until, self.pause_why = float(until), why or "пауза"
                self._mtime, self.broken = sig, False
            except (OSError, ValueError):               # строже: пауза, пока файл не исправят или не снимут /resume
                self.pause_until, self.pause_why = time.time() + 3600, "файл data/PAUSE не читается"
                self._mtime, self.broken = None, True

    def paused(self) -> str:
        """Причина паузы или «»."""
        if self.stop_file.exists():
            return "файл data/STOP"
        self._read()
        if time.time() < self.pause_until:
            return self.pause_why
        return ""


SLOW_MS = 200.0           # цель задержки цикла (G19): замер выше — событие в журнал с моментом, а не только максимум за час
SLOW_EVERY_S = 5.0        # не чаще раза в 5 с (ревью 16.12: при затяжной перегрузке — тысячи строк в час)
SAMPLE_MS = 150.0         # пульс просрочен дольше — снять стек цикла (G19: где синхронная работа)
WHERE_MAX = 3             # разных мест за одну остановку (выборки сверх — в счётчик своего места)
GC_MS = 20.0              # сборка мусора дольше — в место остановки (17.12: остановки ≈240 мс раз в 5–8 мин в случайном
                          # месте стека с одной выборкой — похоже на полную сборку gen2 по книге 58k позиций, GIL занят)
_ROOT = str(Path(__file__).resolve().parents[1]) + os.sep
_SELF = str(Path(__file__).resolve())


def _ours(fn: str) -> bool:
    """Файл le2, а не библиотека из venv внутри le2 (`/opt/le2/.venv/…/site-packages`) и не сам сторож."""
    return fn.startswith(_ROOT) and "site-packages" not in fn and os.sep + ".venv" + os.sep not in fn and fn != _SELF


def _idle(frame) -> bool:
    """Главный поток ждёт в селекторе цикла — значит, цикл держит не он (GIL у другого потока)."""
    return frame is not None and frame.f_code.co_name == "select" and "selectors" in frame.f_code.co_filename


def _where(frame) -> tuple[str, str]:
    """(самый глубокий кадр le2 вне этого файла, библиотечный кадр под ним): («dex/pools.py:120 refresh», «json:…»)."""
    lib, f = "", frame
    while f is not None:
        fn = f.f_code.co_filename
        if _ours(fn):
            return f"{fn[len(_ROOT):]}:{f.f_lineno} {f.f_code.co_name}", lib
        if not lib:
            lib = f"{Path(fn).stem}:{f.f_code.co_name}"
        f = f.f_back
    return lib, ""


def _fmt(where: dict[str, list]) -> str:
    """{место: [выборок, библиотека]} → «chain/codec.py:28 encode ×7 < types:is_bytes | …», частые первыми."""
    return " | ".join(f"{w} ×{n}" + (f" < {lib}" if lib else "")
                      for w, (n, lib) in sorted(where.items(), key=lambda kv: -kv[1][0])) or "?"


class Watchdog:
    def __init__(self, stall_s: float, on_fire: Callable[[str], None] | None = None,
                 on_slow: Callable[[float, str], None] | None = None):
        self.stall_s = stall_s
        self.beat = time.monotonic()
        self.lag_ms_max = 0.0
        self.on_fire = on_fire or (lambda why: None)
        self.on_slow = on_slow or (lambda ms, where: None)
        self.slow_at = float("-inf")
        self.due = float("inf")                       # когда пульс должен проснуться (пишет цикл, читает поток)
        self.loop_tid: int | None = None
        self.where: dict[str, list] = {}              # {место: [выборок, библиотека]} с прошлого пульса (поток)
        self.gc_t0 = 0.0
        self.gc_ms: dict[int, float] = {}             # поколение → мс сборок дольше GC_MS с прошлого пульса
        gc.callbacks.append(self._gc)

    async def pulse(self, period: float = 0.5) -> None:
        """Задача в цикле событий: отметка жизни и замер задержки цикла."""
        self.loop_tid = threading.get_ident()
        while True:
            t0 = time.monotonic()
            self.where, self.gc_ms = {}, {}
            self.due = t0 + period
            await asyncio.sleep(period)
            self.due = float("inf")
            lag = (time.monotonic() - t0 - period) * 1000
            self.lag_ms_max = max(self.lag_ms_max, lag)
            self.beat = time.monotonic()
            if lag > SLOW_MS and self.beat - self.slow_at >= SLOW_EVERY_S:
                self.slow_at = self.beat
                gcs = " | ".join(f"gc gen{g} {ms:.0f} мс" for g, ms in sorted(self.gc_ms.items(), reverse=True))
                self.on_slow(lag, " | ".join(x for x in (gcs, _fmt(self.where)) if x and x != "?") or "?")

    def _gc(self, phase: str, info: dict) -> None:
        """gc.callbacks: длительность сборки по поколениям (идёт в том потоке, где сработала сборка)."""
        if phase == "start":
            self.gc_t0 = time.perf_counter()
        elif self.gc_t0:
            ms = (time.perf_counter() - self.gc_t0) * 1000
            self.gc_t0 = 0.0
            if ms >= GC_MS:
                g = int(info.get("generation", -1))
                self.gc_ms[g] = self.gc_ms.get(g, 0.0) + ms

    def sample(self) -> None:
        """Из потока: пульс просрочен > SAMPLE_MS — запомнить, где сейчас главный поток. Если он ждёт в селекторе,
        цикл держит GIL другого потока (`to_thread`, пулы библиотек) — тогда места прочих потоков с пометкой «поток»."""
        acc = self.where                              # тот же словарь, что у текущего пульса (пульс меняет ссылку)
        if self.loop_tid is None or (time.monotonic() - self.due) * 1000 < SAMPLE_MS:
            return
        frames = sys._current_frames()
        main = frames.get(self.loop_tid)
        if _idle(main):
            me = threading.get_ident()
            ws = [("поток " + w, lib) for t, f in frames.items() if t not in (self.loop_tid, me) and not _idle(f)
                  for w, lib in [_where(f)]]
        else:
            ws = [_where(main)] if main is not None else []
        for w, lib in ws:
            if w in acc:
                acc[w][0] += 1
            elif w and len(acc) < WHERE_MAX:
                acc[w] = [1, lib]

    def take_lag(self) -> float:
        v, self.lag_ms_max = self.lag_ms_max, 0.0
        self.lag_prev = round(v, 1)
        return self.lag_prev

    def peek_lag(self) -> float:
        """Максимум задержки цикла: текущий час или прошлый (бот, без сброса)."""
        return round(max(self.lag_ms_max, getattr(self, "lag_prev", 0.0)), 1)

    def start_thread(self) -> None:
        def guard() -> None:
            while True:
                time.sleep(0.05)
                try:
                    self.sample()
                except Exception:                     # noqa: BLE001 — диагностика не должна убить сторожа
                    pass
                idle = time.monotonic() - self.beat
                if idle > self.stall_s:
                    why = f"цикл событий молчит {idle:.0f} с"
                    try:
                        self.on_fire(why)
                    finally:
                        os._exit(3)
        threading.Thread(target=guard, daemon=True, name="watchdog").start()
