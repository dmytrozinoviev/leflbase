"""LY (пролив 29.10): окно кандидатов Morpho уступает loop после каждого кандидата.

Пролив 20:39–20:49: loop стоял до 9.4 с — гейт кандидата без реального await не отпускал loop, и
отправка (SEQ_DIRECT) ждала весь перебор. Покрытие: при LOOP_YIELD чужая задача loop выполняется
между кандидатами; без флага — только после всего окна (поведение, которое чиним).
"""
import asyncio
from unittest.mock import patch

from workers import sniper_loop as sl


def _order(flag: bool) -> list:
    seen: list = []

    async def run_one(i):          # гейт без реального await — как кандидат с HF≥1
        seen.append(f"c{i}")
        if i == 1:                 # посреди окна готова отправка (разлок пришёл)
            asyncio.get_running_loop().call_soon(seen.append, "send")
        return False

    async def main():
        await sl._morpho_dispatch(6, run_one, max_fire=10, parallel=1)
        await asyncio.sleep(0)

    with patch.object(sl, "_LOOP_YIELD", flag):
        asyncio.run(main())
    return seen


def test_yield_lets_send_run_between_candidates():
    seen = _order(True)
    assert seen.index("send") == seen.index("c1") + 1          # сразу за кандидатом, а не после окна


def test_without_yield_send_waits_whole_window():
    seen = _order(False)
    assert seen.index("send") > seen.index("c5")


# ── LY2 (30.10): тот же отбор на preconf-пути (sniper_oracle) — 00:23:30 loop стоял 1.78 с ─────

def _preconf_select_thread(flag: bool) -> bool:
    import threading
    from types import SimpleNamespace
    from workers import sniper_oracle as so
    where: list = []

    def fake_cands(asset, price):
        where.append(threading.current_thread() is threading.main_thread())
        return []

    async def main():
        await so._morpho_preconf_fire(["cbBTC"], 0.0, None, "0x0",
                                      SimpleNamespace(max_tx_per_tick=1, min_profit=0, drift_max=0))

    with patch.object(sl, "_LOOP_YIELD", flag), \
            patch.object(sl, "_morpho_candidates_for_asset", fake_cands), \
            patch("cache.price_cache.get_oracle_pending_price", lambda a: 1.0):
        asyncio.run(main())
    return where[0]


def test_preconf_selection_runs_off_loop():
    assert _preconf_select_thread(True) is False


def test_preconf_selection_on_loop_without_flag():
    assert _preconf_select_thread(False) is True
