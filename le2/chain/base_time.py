"""Время блока Base по номеру — без RPC, одна формула после Denim (перенос v1 services/base_time.py).

С 05.11.2026 18:00 UTC (Denim, первый блок 53556127) блок идёт каждые 200 мс: ts_ms(n) = якорь_ms + 200·(n − якорь_n);
`block.timestamp` — секунды (5 блоков на секунду), миллисекунды — RPC-поле `timestampMs` заголовка.
Режима «до Denim» здесь нет: le2 работает только по блокам после него (урок 24: время блока — только отсюда).

Якорь — из цепи: каждый заголовок с `timestampMs` сверяется с формулой (`observe`). Расхождение ≥ шага означает, что
сеть сменила ритм (новый хардфорк) или заголовок битый — это тревога, а не тихий пересчёт; меньший сдвиг (дробная
часть переходного шага) — уточнение якоря.

SVR cutoff сравнивается с `block.timestamp` (секунды): N* = первый блок с ts > ts(ev) + cutoff — это первый блок
следующей секунды после ts(ev) + cutoff (замер 50717969 → 50717975, v1 test_base_time_c4b).
"""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass
class Observation:
    n: int
    drift_ms: int          # timestampMs заголовка − формула до уточнения
    alarm: bool            # |drift| ≥ шага: ритм цепи не совпадает с формулой
    anchor: bool = False   # первая сверка после старта: только якорь (G13)


class BaseClock:
    def __init__(self, first_block: int, anchor_n: int, anchor_ms: int, step_ms: int = 200):
        if anchor_n < first_block:
            raise ValueError("якорь раньше первого блока Denim")
        self.first_block = first_block
        self.n0, self.ms0 = int(anchor_n), int(anchor_ms)
        self.step = int(step_ms)
        self.last: Observation | None = None
        self.alarms = 0
        self.anchored = False          # первая сверка после старта — только якорь: запасной из конфига устаревает

    # ── номер → время ──────────────────────────────────────────────────────────────────────────────
    def ts_ms(self, n: int) -> int:
        n = int(n)
        if n < self.first_block:
            raise ValueError(f"блок {n} раньше Denim ({self.first_block}) — le2 так не считает")
        return self.ms0 + self.step * (n - self.n0)

    def ts(self, n: int) -> int:
        """block.timestamp (секунды)."""
        return self.ts_ms(n) // 1000

    # ── время → номер ──────────────────────────────────────────────────────────────────────────────
    def first_block_at(self, ts_sec: float) -> int:
        """Первый блок с block.timestamp ≥ ts_sec: ⌊ms/1000⌋ ≥ x ⇔ ms ≥ ⌈x⌉·1000."""
        target = math.ceil(ts_sec) * 1000
        return max(self.first_block, self.n0 + math.ceil((target - self.ms0) / self.step))

    def block_at_ms(self, t_ms: float) -> int:
        """Последний блок с timestampMs ≤ t_ms (какой блок «сейчас» по часам)."""
        return max(self.first_block, self.n0 + math.floor((t_ms - self.ms0) / self.step))

    def apply_block(self, ev_block: int, cutoff_s: float) -> int:
        """N*: первый блок с ts > ts(ev_block) + cutoff (строгое `>`)."""
        return self.first_block_at(math.floor(self.ts(ev_block) + float(cutoff_s)) + 1)

    def blocks(self, seconds: float) -> int:
        """Длительность → число блоков (окна задаются в секундах, не в «блоках эпохи»; урок DN 04.11)."""
        return int(seconds * 1000 // self.step)

    # ── сверка с цепью ────────────────────────────────────────────────────────────────────────────
    def observe(self, n: int, ms: int) -> Observation:
        """Заголовок (номер, timestampMs) → сдвиг формулы; якорь переносится на этот заголовок."""
        n, ms = int(n), int(ms)
        drift = ms - self.ts_ms(n)
        # G13 (15.12): с Denim цепь накопила сдвиг ровно 1 с против якоря конфига — первая сверка его только снимает
        anchor = not self.anchored
        alarm = not anchor and abs(drift) >= self.step
        self.anchored = True
        if alarm:
            self.alarms += 1
        self.n0, self.ms0 = n, ms
        self.last = Observation(n, drift, alarm, anchor)
        return self.last
