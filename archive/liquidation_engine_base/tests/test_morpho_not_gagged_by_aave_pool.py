"""D4 (fixplan 2026-08-14) — состояние резерва Aave не должно глушить Morpho.

`pool_exhausted_reactive` ставится по Panic(0x11) из Aave IRS: «резерв Aave по этому
коллатералю пуст, ликвидировать нечем» — блок на 6h, asset-level. Проверка стояла в
начале тела цикла по активам и делала `continue`, то есть выбрасывала АКТИВ ЦЕЛИКОМ,
включая Morpho-блок в конце. У Morpho своя ликвидность в своём рынке: к резервам Aave
она отношения не имеет, а файры глохли на всё время блока.

Фикс — Morpho-блок стоит ВЫШЕ проверки. Тест гоняет реальный `_scan_loop` один тик с
включённым pool_exhausted и требует, чтобы Morpho-адаптер всё равно позвали, а Aave-часть
тика — нет.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import workers.sniper_loop as sl

ASSET = "WETH"
MORPHO_BORROWER = "0x" + "77" * 20


class _FakeAdapter:
    name = "morpho"
    pool_operators: list = []
    primary_account = None

    def __init__(self):
        self.calls: list = []

    async def try_execute(self, borrower, pos, coll, debt, price, hf, *a, **kw):
        self.calls.append(borrower)
        return False        # не считаем файр — тик должен дойти до pool_exhausted-ветки


def _run_one_tick(monkeypatch, *, pool_exhausted: bool):
    adapter = _FakeAdapter()
    skips: list = []
    ticks = {"n": 0}

    async def _fake_wait(_timeout):
        ticks["n"] += 1
        if ticks["n"] > 1:
            sl.KILL_EVENT.set()
            return []
        return [ASSET]

    pos = SimpleNamespace(liq_price=1800.0, debt_symbol="USDC", protocol="morpho")

    monkeypatch.setattr(sl, "wait_for_update_aio", _fake_wait)
    monkeypatch.setattr(sl, "get_price", lambda a: 1700.0)
    monkeypatch.setattr(sl, "_MORPHO_ACTIVE", True)
    monkeypatch.setattr(sl._morpho_wl, "get_positions",
                        lambda a: {MORPHO_BORROWER: pos} if a == ASSET else {})
    monkeypatch.setattr(sl._adapters, "get_adapter_for", lambda p: adapter)
    monkeypatch.setattr(sl, "_pick_protocol_lane", lambda p, i: None)
    monkeypatch.setattr(sl, "_skip", lambda reason, *a, **kw: skips.append(reason))
    monkeypatch.setattr(sl, "_get_aggr_profile", lambda: SimpleNamespace(
        min_profit=5.0, drift_max=0.01, max_tx_per_tick=3, max_candidates_per_tick=10,
        trigger_buffer_mul=1.0))
    _until = time.time() + 3600 if pool_exhausted else 0
    monkeypatch.setattr(sl, "_get_asset_pool_exhausted", lambda: {ASSET: _until})
    # Если Morpho-блок вдруг окажется НИЖЕ проверки, тик пойдёт в Aave-часть —
    # пустой watchlist делает её безобидной, а адаптер останется без вызова.
    monkeypatch.setattr(sl, "get_nearest", lambda *a, **kw: [])
    monkeypatch.setattr(sl, "get_positions", lambda a: {})
    monkeypatch.setattr(sl, "_get_sniper_targets", lambda: [])

    sl.KILL_EVENT.clear()
    try:
        asyncio.run(sl._scan_loop(None, "0x" + "11" * 20))
    finally:
        sl.KILL_EVENT.clear()
    return adapter, skips


def test_morpho_fires_while_the_aave_reserve_is_blocked(monkeypatch):
    adapter, skips = _run_one_tick(monkeypatch, pool_exhausted=True)
    assert adapter.calls == [MORPHO_BORROWER], \
        "Morpho-путь не должен зависеть от пустого резерва Aave"
    assert "pool_exhausted_reactive" in skips, "Aave-часть тика при этом обязана пропуститься"


def test_morpho_still_fires_when_nothing_is_blocked(monkeypatch):
    adapter, skips = _run_one_tick(monkeypatch, pool_exhausted=False)
    assert adapter.calls == [MORPHO_BORROWER]
    assert "pool_exhausted_reactive" not in skips
