"""
test_gs_ctx_and_atlas.py — два фикса от 2026-07-26 (разбор ARB/LINK 0x027DD3b7).

FIX-GS-CTX-LEAK
  `_GS_CTX` ставился в `_try_execute_aio` и не снимался. Вызов — `await` из корутины
  `sniper_loop._scan_loop`, поэтому ContextVar оставался в контексте вызывающего и
  ЛЮБОЙ последующий `_skip()` уровня цикла писал в `liq_gate_skips` данные
  ПРЕДЫДУЩЕГО заёмщика (11.8k строк `GATE5_profit low_profit` с profit до $24k при
  пороге $0–0.5). Гарантии теперь: ctx не переживает вызов, а loop-скипы имеют свой.

FIX-ATLAS-MISS
  Захват через Chainlink SVR (Atlas) — не промах: solver разлочивает раунд и
  ликвидирует в одной tx, окна для нас нет. Детект по адресу ликвидатора ИЛИ по
  инфра-подписи транзакции (EntryPoint / селектор metacall).
"""

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import config
import workers.sniper_gates as sg
import analysis.liquidation_call_monitor as lcm
from analysis.liquidation_call_monitor import is_atlas_capture


# ── FIX-GS-CTX-LEAK ──────────────────────────────────────────────────────────

def test_ctx_does_not_survive_try_execute():
    """После await _try_execute_aio ctx вызывающего должен быть прежним (None)."""
    async def _inner(*_a, **_kw):
        sg._GS_CTX.set(("0xVICTIM", "ARB", "LINK", 0.99, 0.0, object()))
        return False

    orig = sg._try_execute_aio_inner
    sg._try_execute_aio_inner = _inner
    try:
        assert sg._GS_CTX.get() is None
        asyncio.run(sg._try_execute_aio("0xB", None, "ARB", "LINK"))
        assert sg._GS_CTX.get() is None, "ctx протёк в контекст вызывающего"
    finally:
        sg._try_execute_aio_inner = orig


def test_loop_skip_without_ctx_logs_nothing(monkeypatch):
    """_skip() вне gate chain и вне gate_skip_ctx: счётчик — да, строка в DB — нет."""
    rows = []
    monkeypatch.setattr(sg, "_log_gs", lambda *a, **kw: rows.append(a))
    sg._skip_counts.clear()

    sg._skip("low_profit")

    assert sg._skip_counts.get("low_profit") == 1
    assert rows == [], "скип без ctx не должен приписываться чужому заёмщику"


def test_gate_skip_ctx_attributes_to_own_borrower(monkeypatch):
    """gate_skip_ctx: строка пишется на своего заёмщика и ctx восстанавливается."""
    rows = []
    monkeypatch.setattr(sg, "_log_gs", lambda *a, **kw: rows.append((a, kw)))
    monkeypatch.setattr(sg, "get_oracle_price", lambda _s: 1.0)

    class _Pos:
        liq_price = 2.0
        pre_profit = 4.55

    prev = ("0xPREV", "WETH", "USDC", 1.0, 0.0, _Pos())
    token = sg._GS_CTX.set(prev)
    try:
        with sg.gate_skip_ctx("0xMINE", "ARB", "LINK", 0.998, 123.0, _Pos()):
            sg._skip("low_profit")
        assert sg._GS_CTX.get() == prev, "ctx не восстановлен после выхода"
    finally:
        sg._GS_CTX.reset(token)

    assert len(rows) == 1
    args = rows[0][0]
    assert args[0] == "GATE5_profit"
    assert args[2] == "0xMINE" and args[3] == "ARB" and args[4] == "LINK"


# ── FIX-ATLAS-MISS ───────────────────────────────────────────────────────────

ATLAS_SOLVER = "0xd12810b19b596347a3afac206d3ca65d08594b3f"


def test_atlas_detected_by_liquidator_address():
    assert is_atlas_capture(ATLAS_SOLVER.upper()) is True


def test_atlas_detected_by_entrypoint_and_selector():
    # Неизвестный солвер, но инфра-подпись Atlas — эталон: tx 0x0d659591…
    assert is_atlas_capture("0xdeadbeef", config.ATLAS_ENTRYPOINT.upper(), "0x1234") is True
    assert is_atlas_capture("0xdeadbeef", "0xsomewhere",
                            config.ATLAS_METACALL_SELECTOR + "abcd") is True
    assert is_atlas_capture("0xdeadbeef", "0xsomewhere",
                            bytes.fromhex("4317ca01dead")) is True


def test_plain_competitor_is_not_atlas():
    assert is_atlas_capture("0x763fc7439fd0c7fa1dba5805a545209d0d53a9bf",
                            "0x794a61358d6845594f94dc1db02a252b5b4814ad",
                            "0x00a718a9") is False
    assert is_atlas_capture(None) is False


# ── FIX-SENTINEL-PROFIT ──────────────────────────────────────────────────────

def _sim(monkeypatch, payload):
    import analysis.profit_simulator as ps
    monkeypatch.setattr(ps, "simulate_profit", lambda _p: payload)


def test_oog_sentinel_not_written_as_money(monkeypatch):
    """-999_999 — флаг «исполнить нельзя», в estimated_profit_usd должен идти NULL."""
    _sim(monkeypatch, {"expected_profit_usd": -999_999.0, "pgr": 0.0,
                       "pool_too_shallow": True, "swap_venue": "oog_skip"})
    profit, filtered, reason = lcm._compute_profit_estimate(1751.0, 0.05, "wstETH", "LUSD")
    assert profit is None, "сентинел не должен попадать в денежную колонку"
    assert filtered is True
    assert reason == "swap_oog_skip"


def test_shallow_pool_reason_is_not_profit_too_low(monkeypatch):
    _sim(monkeypatch, {"expected_profit_usd": -999_999.0, "pgr": 0.0,
                       "pool_too_shallow": True, "swap_venue": "uniswap"})
    profit, filtered, reason = lcm._compute_profit_estimate(900.0, 0.05, "ARB", "USDC")
    assert (profit, filtered, reason) == (None, True, "pool_too_shallow")


def test_real_low_profit_still_reported(monkeypatch):
    """Настоящая мелочь остаётся числом с прежним ярлыком."""
    _sim(monkeypatch, {"expected_profit_usd": -0.42, "pgr": 0.0,
                       "pool_too_shallow": False, "swap_venue": "uniswap"})
    profit, filtered, reason = lcm._compute_profit_estimate(50.0, 0.05, "ARB", "USDC")
    assert (round(profit, 2), filtered, reason) == (-0.42, True, "profit_too_low")
