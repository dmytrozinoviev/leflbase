"""
Unit tests for the shared Safety Gate Floor (core.gates) — protocol-agnostic safety layer
for NON-Aave adapters. Covers the cold-start false-fire class (incident 2026-06-17) and the
circuit breaker. Pure in-memory, no engine/RPC deps.
"""

import time

import pytest

from core.gates import circuit_breaker as cb
from core.gates import price_sanity as sanity
from core.gates.safety_floor import SafetyGateFloor, SafetyGateProvider


# ── price_sanity ────────────────────────────────────────────────────────────────
def test_price_sanity_weth():
    assert sanity.is_sane("WETH", 1752.0)
    assert not sanity.is_sane("WETH", 1.0)        # the cold-start garbage value
    assert not sanity.is_sane("WETH", 0.0)
    assert not sanity.is_sane("WETH", None)
    assert not sanity.is_sane("WETH", 500_000.0)  # absurdly high


def test_price_sanity_stable():
    assert sanity.is_sane("USDC", 1.0)
    assert sanity.is_sane("USDC", 0.99)
    assert not sanity.is_sane("USDC", 1752.0)     # stable can't be $1752
    assert not sanity.is_sane("USDC", 0.0)


def test_price_sanity_unknown_symbol():
    assert sanity.is_sane("FOO", 5.0)             # unknown → only require > 0
    assert not sanity.is_sane("FOO", 0.0)


# ── circuit_breaker ─────────────────────────────────────────────────────────────
def setup_function(_):
    cb.reset()


def test_cb_not_liquidatable_trips_block():
    now = 1000.0
    for i in range(3):
        cb.record_revert("compound", "0xabc", "not_liquidatable", now=now + i)
        assert cb.is_blocked("compound", "0xabc", now=now + i)[0] is False
    cb.record_revert("compound", "0xabc", "not_liquidatable", now=now + 3)  # 4th in 60s
    blocked, why = cb.is_blocked("compound", "0xabc", now=now + 3)
    assert blocked and "not_liquidatable" in why


def test_cb_block_expires():
    now = 1000.0
    for i in range(4):
        cb.record_revert("compound", "0xabc", "not_liquidatable", now=now + i)
    assert cb.is_blocked("compound", "0xabc", now=now + 3)[0]
    # 5min (300s) block from the 4th event at now+3
    assert not cb.is_blocked("compound", "0xabc", now=now + 3 + 301)[0]


def test_cb_generic_revert_burst():
    now = 2000.0
    for i in range(6):
        cb.record_revert("compound", "0xZZ", "revert", now=now + i)
    assert cb.is_blocked("compound", "0xZZ", now=now + 5)[0]


def test_cb_ignores_aave():
    for i in range(10):
        cb.record_revert("aave", "0xaave", "not_liquidatable", now=1000.0 + i)
    assert cb.is_blocked("aave", "0xaave", now=1009.0)[0] is False


def test_cb_per_borrower_isolation():
    now = 1000.0
    for i in range(4):
        cb.record_revert("compound", "0xA", "not_liquidatable", now=now + i)
    assert cb.is_blocked("compound", "0xA", now=now + 3)[0]
    assert not cb.is_blocked("compound", "0xB", now=now + 3)[0]


def test_cb_global_cross_borrower_burst():
    """The cold-start incident shape: many DISTINCT borrowers reverting → protocol pause."""
    now = 5000.0
    for i in range(10):                       # 10 distinct borrowers, 1 revert each / 60s
        cb.record_revert("compound", f"0x{i:040x}", "revert", now=now + i * 0.1)
    # an 11th, previously-clean borrower is now blocked by the protocol-global brake
    blocked, why = cb.is_blocked("compound", "0xFRESH", now=now + 1.0)
    assert blocked and why == "protocol_burst"
    # CBN (30.10): not_liquidatable — свой порог; 25 разных заёмщиков (размер инцидента) ещё тормозят
    cb.reset()
    for i in range(25):
        cb.record_revert("compound", f"0x{i:040x}", "not_liquidatable", now=now + i * 0.1)
    blocked, why = cb.is_blocked("compound", "0xFRESH", now=now + 3.0)
    assert blocked and why == "protocol_burst_not_liq"


# ── SafetyGateFloor ─────────────────────────────────────────────────────────────
class _Pos:
    collateral_symbol = "WETH"
    debt_symbol = "USDC"


class _FakeAdapter(SafetyGateProvider):
    name = "compound"

    def __init__(self):
        self.warm = True
        self.prices = {"WETH": 1752.0, "USDC": 1.0}
        self.fresh = {"WETH", "USDC"}
        self.pos_fresh = True

    def confirmed_price(self, sym):
        return self.prices.get(sym)

    def price_is_fresh(self, sym, now):
        return sym in self.fresh           # sanity checked separately by the floor

    def position_fresh(self, pos, now):
        return self.pos_fresh

    def engine_warm(self):
        return self.warm


def _check(a, **kw):
    return SafetyGateFloor.check(a, "0xabc", _Pos(), price_symbols=["WETH", "USDC"], **kw)


def test_floor_pass():
    assert _check(_FakeAdapter()).ok


def test_floor_warmup_blocks():
    a = _FakeAdapter(); a.warm = False
    r = _check(a)
    assert not r.ok and r.reason == "warmup"


def test_floor_unseeded_price_blocks():
    a = _FakeAdapter(); a.fresh = {"USDC"}       # WETH not fresh → cold-start case
    r = _check(a)
    assert not r.ok and r.reason == "price_unseeded:WETH"


def test_floor_insane_price_blocks():
    a = _FakeAdapter(); a.prices["WETH"] = 1.0   # fresh but garbage value (the incident)
    r = _check(a)
    assert not r.ok and r.reason == "price_insane:WETH"


def test_floor_stale_blocks_non_sweeper():
    a = _FakeAdapter(); a.pos_fresh = False
    assert not _check(a, is_sweeper=False).ok
    assert _check(a, is_sweeper=True).ok          # sweeper bypasses stale (fresh onchain_hf)


def test_floor_circuit_breaker_blocks():
    cb.reset()
    a = _FakeAdapter()
    for i in range(4):
        cb.record_revert("compound", "0xabc", "not_liquidatable", now=time.time())
    r = _check(a)
    assert not r.ok and r.reason.startswith("circuit_breaker")
    cb.reset()


def test_floor_low_profit_blocks():
    a = _FakeAdapter()
    assert not _check(a, profit_usd=1.0, min_profit_usd=3.0).ok
    assert _check(a, profit_usd=5.0, min_profit_usd=3.0).ok
