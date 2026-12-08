"""CR + NR (30.10.2026): Moonwell в пролив 30.10 — пропуски не по скорости.

CR: 0x33a7ec10 (залог USDC + cbETH, долг EURC/LBTC/tBTC) ушёл под воду в 53267270 при кэше USDC = 0 (пара — пыль,
кулдаун); кэш $442 появился чужим Mint в 53267271, взяли в 53267272 ($26). 29.10 20:47 — то же, $67 в блоке Mint.
Появление кэша у рынка залога — повтор стоящих позиций в этом же тике, без STANDING_RETRY_SEC.
NR: no_route WELL→USDC и wrsETH→USDC ($30) — тонкие пулы WELL/WETH и wrsETH/WETH в таблице v5 при флаге.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

import config
from workers import moonwell_shot as shot
from workers import moonwell_worker as mw

B = "0x" + "33" * 20
OTHER = "0x" + "44" * 20
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Mk(SimpleNamespace):
    def accrued(self, _ts):
        return self


def _markets(cash_usd: float) -> dict:
    # USDC: 6 знаков, цена Comptroller 1e30 → usd(cash, price) = cash / 1e6
    return {"mu": _Mk(m="mu", symbol="USDC", cash=int(cash_usd * 10 ** 6), price=10 ** 30, cf=0)}


def _pl(est):
    return {"repay": 1, "redeem": 1, "legs": [], "out": 1.0, "gas": 1_500_000, "gas_usd": 0.01, "est_usd": est}


def _book():
    return SimpleNamespace(_lock=threading.Lock(), markets={}, liquidation_incentive=int(1.08 * 10 ** 18),
                           markets_block=53267271, liquidated={})


def _run(book, state, steps, *, flag=True, coll="mu"):
    """steps: [(now, cash_usd)] — проход реактива на каждом шаге; возвращает число выстрелов по шагам."""
    cand = {"borrower": B, "pair": {"coll_sym": "USDC", "loan_sym": "EURC", "gross_usd": 27.75}, "alts": [], "hf": 0.99}
    acc = SimpleNamespace(borrow={"me": 1}, m_balance={coll: 1})
    out = []
    with patch.object(config, "MOONWELL_REACTIVE", True), \
         patch.object(config, "MOONWELL_STANDING_RETRY_SEC", 30.0), \
         patch.object(config, "MOONWELL_STANDING_MIN_USD", 5.0), \
         patch.object(config, "MOONWELL_STANDING_ON_LIQ", True), \
         patch.object(config, "MOONWELL_PAIR_BY_PLAN", True), \
         patch.object(config, "MOONWELL_NO_CASH_USD", 1.0), \
         patch.object(config, "MOONWELL_CASH_REFILL", flag), \
         patch.object(config, "moonwell_mode", lambda: "shadow"), \
         patch("workers.moonwell_shot.shortfall_at", return_value=27 * 10 ** 18), \
         patch("workers.moonwell_worker._candidates", return_value=[cand]), \
         patch.object(shot, "plan", lambda *a, **k: _pl(27.0)), \
         patch("workers.moonwell_shot.submit") as submit:
        for now, cash in steps:
            n0 = submit.call_count
            with patch("workers.moonwell_worker._snapshot", return_value=({B: acc}, _markets(cash), 0, 0)):
                mw._reactive(book, state, ts=int(now), now=now)
            out.append(submit.call_count - n0)
    return out


def test_cash_refill_retries_standing_inside_window():
    """01:31: под водой при кэше 0 (SF стреляет пыль и ставит кулдаун) → кэш через 2 с → повтор сразу, один раз."""
    state = mw.WorkerState()
    assert _run(_book(), state, [(100.0, 0.0), (102.0, 0.0), (104.0, 442.0), (106.0, 442.0)]) == [1, 0, 1, 0]


def test_cash_refill_again_after_drying():
    """USDC мигает 0 ↔ кэш: каждое новое появление — новый повтор."""
    state = mw.WorkerState()
    assert _run(_book(), state, [(100.0, 0.0), (104.0, 442.0), (106.0, 0.0), (108.0, 21.8)]) == [1, 1, 0, 1]


def test_cash_refill_rollback_and_other_collateral():
    state = mw.WorkerState()
    assert _run(_book(), state, [(100.0, 0.0), (104.0, 442.0)], flag=False) == [1, 0]   # откат: ждём 30 с
    state2 = mw.WorkerState()                                                          # залог в другом рынке
    assert _run(_book(), state2, [(100.0, 0.0), (104.0, 442.0)], coll="mx") == [1, 0]


def test_cash_refill_first_pass_is_not_a_refill():
    """Рестарт: первый проход без прошлого состояния кэша — не «появление» (нет ложного залпа)."""
    state = mw.WorkerState()
    state.reactive_at[B] = 99.0                     # SF ещё в кулдауне
    assert _run(_book(), state, [(100.0, 442.0)]) == [0]


def _pools(env: dict) -> dict:
    code = ("import json; from core.adapters import v5_pools as v; import config as c;"
            "print(json.dumps({'thin': all(p in v.V5_POOLS for p in v.V5_POOLS_MOONWELL_THIN),"
            "'well': c.token_address('WELL'), 'wrs': c.token_address('wrsETH'),"
            "'syms': sorted({s for p in v.V5_POOLS for s in (p['t0'], p['t1'])})}))")
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": ROOT, **env}, timeout=120)
    import json
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_thin_pools_flag_and_token_addresses():
    on = _pools({"MOONWELL_V5_POOLS_THIN": "1"})
    assert on["thin"] and "WELL" in on["syms"] and "wrsETH" in on["syms"]
    assert on["well"].lower() == "0xa88594d404727625a9437c3f886c7643872296ae"     # v5_pool_state читает balanceOf
    assert on["wrs"]
    off = _pools({"MOONWELL_V5_POOLS_THIN": "0"})
    assert not off["thin"] and "WELL" not in off["syms"]
