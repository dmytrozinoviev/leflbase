"""Пауза и сторож.

Пауза (kill): файл data/STOP или /pause до момента. Пока на паузе — новых постановок и перекатов нет (стоящие tx
истекают сами за ≤ 15 с), наблюдение идёт. Стопы убытка — на событие, не на сутки (урок 8).

Сторож: цикл событий не отвечает дольше `stall_s` (зависшее ожидание, deadlock — урок 28; web3 на Ohio висел 4 суток)
→ `os._exit(3)` из отдельного потока, systemd перезапускает. Задержка цикла меряется постоянно (lag_ms).
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Callable


class Control:
    def __init__(self, stop_file: Path):
        self.stop_file = stop_file
        self.pause_until = 0.0
        self.pause_why = ""

    def pause(self, minutes: float, why: str = "") -> None:
        self.pause_until = time.time() + minutes * 60
        self.pause_why = why or "ручная пауза"

    def resume(self) -> None:
        self.pause_until = 0.0

    def paused(self) -> str:
        """Причина паузы или «»."""
        if self.stop_file.exists():
            return "файл data/STOP"
        if time.time() < self.pause_until:
            return self.pause_why
        return ""


class Watchdog:
    def __init__(self, stall_s: float, on_fire: Callable[[str], None] | None = None):
        self.stall_s = stall_s
        self.beat = time.monotonic()
        self.lag_ms_max = 0.0
        self.on_fire = on_fire or (lambda why: None)

    async def pulse(self, period: float = 0.5) -> None:
        """Задача в цикле событий: отметка жизни и замер задержки цикла."""
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(period)
            lag = (time.monotonic() - t0 - period) * 1000
            self.lag_ms_max = max(self.lag_ms_max, lag)
            self.beat = time.monotonic()

    def take_lag(self) -> float:
        v, self.lag_ms_max = self.lag_ms_max, 0.0
        return round(v, 1)

    def start_thread(self) -> None:
        def guard() -> None:
            while True:
                time.sleep(1.0)
                idle = time.monotonic() - self.beat
                if idle > self.stall_s:
                    why = f"цикл событий молчит {idle:.0f} с"
                    try:
                        self.on_fire(why)
                    finally:
                        os._exit(3)
        threading.Thread(target=guard, daemon=True, name="watchdog").start()
