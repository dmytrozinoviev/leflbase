"""Замер порога включения validity-пула по факту исполнения (урок 7).

Удержание пула секвенсера менялось за сутки: 22.11 исполнялось 5–10% условных tx при «ok» на приёме; maxFee 0.75 → 0,
≥1.0 → 16/16; 02.12 решал tip, порог ≈1.6–1.8 gwei и плавает. «ok» на приёме ≠ исполнение, поэтому меряем посадкой.

Проба: перевод 0 ETH самому себе (21000 газа) с предикатом `block ≥ cur + lead` и обычной верхней границей —
tx становится допустимой в будущем блоке, как настоящая стоящая tx. Легла в окне → tip достаточен (следующая проба
×0.85, не ниже 0.1 gwei), не легла → мало (×1.3, не выше max_tip). Результат — `threshold_wei` для vt_lane/bid.
Стоимость посадки: 21000 × (base + tip) ≈ 21000 × 2 gwei = 0.000042 ETH ≈ $0.06; раз в час ≈ $1.5/сут.
Включает владелец ([probe] enabled), по умолчанию выкл.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable

from chain.base_time import BaseClock
from exec.validity import pred_block
from exec.vt_lane import Plan, VtLane

GWEI = 10**9
ROLE = "probe"


class VpoolProbe:
    def __init__(self, lane: VtLane, clock: BaseClock, *, tip_gwei: float, max_tip_gwei: float, lead_blocks: int,
                 interval_s: float, journal: Callable[..., dict]):
        self.lane, self.clock = lane, clock
        self.tip = int(tip_gwei * GWEI)
        self.max_tip = int(max_tip_gwei * GWEI)
        self.lead = lead_blocks
        self.interval_s = interval_s
        self.j = journal
        self.threshold_wei: int | None = None          # последний tip, при котором проба легла
        self.history: list[dict] = []                  # [{t, tip, landed, delay}]
        self._n = 0

    def _on_done(self, tip: int, valid_from: int) -> Callable[[str, dict], None]:
        def done(outcome: str, rec: dict) -> None:
            landed = outcome == "landed" and rec.get("status") == 1
            delay = rec.get("block", 0) - valid_from if landed else None
            self.history = (self.history + [{"t": time.time(), "tip": tip, "landed": landed, "delay": delay}])[-48:]
            if landed:
                self.threshold_wei = tip
                self.tip = max(int(tip * 0.85), GWEI // 10)
            else:
                self.tip = min(int(tip * 1.3), self.max_tip)
            self.j("vpool_probe", tip=tip, landed=landed, delay=delay, next_tip=self.tip)
        return done

    async def once(self) -> bool:
        ws = self.lane.fleet.by_role(ROLE)
        if not ws:
            self.j("vpool_probe_skip", why="нет кошелька роли probe")
            return False
        w = ws[0]
        self._n += 1
        valid_from = self.clock.block_at_ms(time.time() * 1000) + self.lead
        tip = self.tip
        plan = Plan(key=f"probe:{self._n}", role=ROLE, to=w.address, data=b"", gas_limit=21000, tip_wei=tip,
                    preds=lambda ub, v=valid_from: [pred_block(">=", v)], keep=lambda head: False,
                    meta={"probe": True, "valid_from": valid_from}, on_done=self._on_done(tip, valid_from),
                    tip_floor=False)
        return await self.lane.submit(plan) is not None

    async def run(self) -> None:
        while True:
            try:
                await self.once()
            except Exception as e:                     # noqa: BLE001
                self.j("vpool_probe_error", err=f"{type(e).__name__}: {e}"[:200])
            await asyncio.sleep(self.interval_s)
