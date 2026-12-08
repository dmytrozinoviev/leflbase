"""
Sprint S5 (Phase C / C10) — Morpho hardening: the safety-critical seams that the earlier
sprints wired but never exercised in isolation.

Four groups, all deterministic / offline (no network / DB / broadcast):
  A. SafetyGateProvider seam cold-start→warmup lifecycle — confirmed_price / price_is_fresh /
     engine_warm / position_fresh transition exactly cold→warm (the 2026-06-17 false-fire class).
  B. Safety-floor PARITY — the REAL SafetyGateFloor.check() run against a REAL MorphoAdapter
     reproduces every block/pass verdict the shared floor test asserts for its _FakeAdapter, i.e.
     MorphoAdapter satisfies the SafetyGateProvider contract identically to Compound (Invariant #7).
  C. Adapter HF math — compute_hf = price/liq_price and liq_trigger_price (protocol-agnostic seam).
  D. Sizing guards — a property sweep over realistic underwater tickets proving the two
     revert-or-fire invariants (repaidAssets ≤ borrow_raw and flash ≥ repaidAssets) hold for
     every HF, plus the B3а pool-depth cap and the net-of-costs profit estimate.
"""

from __future__ import annotations

import time

import pytest
from eth_abi import decode

import config
import analysis.calldata_encoder as ce
from core.adapters.morpho_adapter import MorphoAdapter
from core.gates import circuit_breaker as cb
from core.gates.safety_floor import SafetyGateFloor
from cache.price_cache import update_price
from services.morpho_positions_fetcher import ORACLE_PRICE_SCALE, _bonus_from_lltv

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
BORROWER = "0x1111111111111111111111111111111111111111"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"
LLTV_86 = 860000000000000000        # 0.86e18


def _adapter() -> MorphoAdapter:
    return MorphoAdapter(contract_address=CONTRACT)


# ══════════════════════════════════════════════════════════════════════════════════
# A. SafetyGateProvider seam — cold-start → warmup lifecycle
# ══════════════════════════════════════════════════════════════════════════════════
def test_confirmed_price_stable_is_one():
    a = _adapter()
    assert a.confirmed_price("USDC") == 1.0
    assert a.confirmed_price("USDT") == 1.0


def test_confirmed_price_volatile_from_engine_feed():
    update_price("WETH", 3210.0)
    assert _adapter().confirmed_price("WETH") == pytest.approx(3210.0)


def test_price_is_fresh_stable_always_seeded():
    # Stables have no streamed Chainlink feed but are always seeded at $1.
    a = _adapter()
    assert a.price_is_fresh("USDC", time.time()) is True


def test_engine_warm_cold_start_then_warmup():
    now = time.time()
    a = _adapter()
    # Cold start: the WETH feed reads the garbage ~$1 value → insane → NOT warm (block class).
    update_price("WETH", 1.0)
    assert a.price_is_fresh("WETH", now) is False
    assert a.engine_warm() is False
    # Warmup: a sane WETH sample lands → the USD price pipeline is warm.
    update_price("WETH", 3000.0)
    assert a.price_is_fresh("WETH", now) is True
    assert a.engine_warm() is True


def test_engine_warm_blocks_on_absurd_high_price():
    update_price("WETH", 500_000.0)   # absurdly high → insane band → not warm
    assert _adapter().engine_warm() is False


def test_position_fresh_by_age():
    now = time.time()
    a = _adapter()
    fresh = type("P", (), {"liq_price_updated_at": now})()
    stale = type("P", (), {"liq_price_updated_at": now - (a._POSITION_MAX_AGE_SEC + 60)})()
    assert a.position_fresh(fresh, now) is True
    assert a.position_fresh(stale, now) is False


# ══════════════════════════════════════════════════════════════════════════════════
# B. Safety-floor PARITY — real SafetyGateFloor.check() over a real MorphoAdapter
#    Mirrors tests/test_safety_floor.py (which uses a _FakeAdapter) to prove parity.
# ══════════════════════════════════════════════════════════════════════════════════
class _Pos:
    collateral_symbol = "WETH"
    debt_symbol = "USDC"

    def __init__(self, updated_at: float):
        self.liq_price_updated_at = updated_at


def _check(adapter, pos, **kw):
    return SafetyGateFloor.check(adapter, "0xabc", pos,
                                 price_symbols=["WETH", "USDC"], **kw)


@pytest.fixture(autouse=True)
def _cb_reset():
    cb.reset()
    yield
    cb.reset()


def test_floor_pass_when_warm_and_sane():
    update_price("WETH", 3000.0)
    r = _check(_adapter(), _Pos(time.time()))
    assert r.ok and r.reason == ""


def test_floor_warmup_blocks_on_cold_weth():
    update_price("WETH", 1.0)        # cold-start garbage → engine_warm False
    r = _check(_adapter(), _Pos(time.time()))
    assert not r.ok and r.reason == "warmup"


def test_floor_stale_blocks_non_sweeper_but_sweeper_bypasses():
    update_price("WETH", 3000.0)
    a = _adapter()
    stale = _Pos(time.time() - (a._POSITION_MAX_AGE_SEC + 120))
    assert not _check(a, stale, is_sweeper=False).ok         # Gate 9 stale
    assert _check(a, stale, is_sweeper=True).ok              # sweeper has fresh onchain_hf


def test_floor_low_profit_blocks():
    update_price("WETH", 3000.0)
    a = _adapter()
    pos = _Pos(time.time())
    assert not _check(a, pos, profit_usd=1.0, min_profit_usd=3.0).ok
    assert _check(a, pos, profit_usd=9.0, min_profit_usd=3.0).ok


def test_floor_circuit_breaker_blocks_on_morpho_reverts():
    update_price("WETH", 3000.0)
    now = time.time()
    for _ in range(4):                                        # 4 not_liquidatable in 60s
        cb.record_revert("morpho", "0xabc", "not_liquidatable", now=now)
    r = _check(_adapter(), _Pos(now))
    assert not r.ok and r.reason.startswith("circuit_breaker")


def test_floor_ignores_aave_reverts_for_morpho():
    """The circuit breaker is keyed by (protocol, borrower): Aave reverts never brake Morpho."""
    update_price("WETH", 3000.0)
    now = time.time()
    for _ in range(10):
        cb.record_revert("aave", "0xabc", "not_liquidatable", now=now)
    assert _check(_adapter(), _Pos(now)).ok


# ══════════════════════════════════════════════════════════════════════════════════
# C. Adapter HF math (protocol-agnostic seam)
# ══════════════════════════════════════════════════════════════════════════════════
def test_compute_hf_and_liq_trigger_price():
    a = _adapter()
    pos = type("P", (), {"liq_price": 2500.0})()
    assert a.liq_trigger_price(pos) == 2500.0
    # HF = price / liq_price → below liq_price ⇒ HF < 1 (liquidatable).
    assert a.compute_hf(pos, 3000.0) == pytest.approx(3000.0 / 2500.0)
    assert a.compute_hf(pos, 2000.0) == pytest.approx(2000.0 / 2500.0)
    assert a.compute_hf(pos, 2000.0) < 1.0


def test_compute_hf_no_liq_price_is_inf():
    pos = type("P", (), {"liq_price": 0.0})()
    assert _adapter().compute_hf(pos, 3000.0) == float("inf")


# ══════════════════════════════════════════════════════════════════════════════════
# D. Sizing guards — §3.7 over-repay clamp + B1 repaid formula + B3а depth cap
# ══════════════════════════════════════════════════════════════════════════════════
# REWRITTEN 2026-08-14 (fixplan B1): the old sweep recomputed `repaid = seized × price × lltv`
# — the builder's own (wrong) formula — so it certified a sizing that reverts on chain. The
# expectation now comes from Morpho's LIF curve via the independent fetcher-side
# _bonus_from_lltv, and the invariant is stated the way the chain states it:
# whatever Morpho pulls must be ≤ the outstanding borrow AND ≤ the flash we take.
# WETH(1e18) collateral @ $3000 in USDC(1e6): oracle price = 3000e6/1e18 × 1e36 = 3e27.
ORACLE_PRICE_3000 = 3 * 10 ** 27
_COLL_RAW = 10 ** 18                                    # 1 WETH
_QUOTED_FULL = 3000 * 10 ** 6                           # seized × price / 1e36, loan raw units
_LIF_86 = 1.0 + _bonus_from_lltv(LLTV_86 / 1e18)        # ≈1.0438
_REPAID_FULL = int(_QUOTED_FULL / _LIF_86)              # what Morpho pulls on a full seize


def _record(borrow_raw: int, collateral_raw: int = _COLL_RAW) -> dict:
    return {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        "oracle_price": ORACLE_PRICE_3000, "collateral_raw": collateral_raw,
        "borrow_raw": borrow_raw, "collateral_usd": (collateral_raw / 1e18) * 3000.0,
    }


def _plan(borrow_raw: int, collateral_raw: int = _COLL_RAW) -> dict:
    return _adapter().plan_liquidation(_record(borrow_raw, collateral_raw))


def _fired(borrow_raw: int) -> tuple[int, int]:
    """seizedAssets / flashAmount as they land in the actual calldata, whichever venue
    plan_liquidation picked (OP=8 and OP=11 share those two fields)."""
    cd = _adapter().build_liquidation(_record(borrow_raw), BORROWER)
    types = (ce._MORPHO_AERO_TYPES if cd[:4] == ce.LIQUIDATE_MORPHO_AERO_SELECTOR
             else ce._MORPHO_TYPES)
    dec = decode(types, cd[4:])
    return dec[2], dec[4]


@pytest.mark.parametrize("borrow_raw", [
    5000 * 10 ** 6,   # HF≈0.52 — deeply underwater, borrow ≫ repaid_full → FULL seize
    3000 * 10 ** 6,   # HF=0.86  — borrow = quoted, still above repaid_full → FULL seize
    2900 * 10 ** 6,   # borrow just above repaid_full (2874e6) → still full seize
    2860 * 10 ** 6,   # borrow just BELOW repaid_full → §3.7 clamp engages
    2580 * 10 ** 6,   # HF≈1.0 exactly — the case the old clamp missed entirely
    2000 * 10 ** 6,   # partially healed → clamp
    1000 * 10 ** 6,   # heavily healed → hard clamp
])
def test_seized_flash_guard_invariant(borrow_raw):
    """Whatever the borrow, the repaidAssets Morpho will pull must never exceed borrow_raw
    (else liquidate() underflows borrowShares and REVERTS) and never exceed the flash we
    borrow to pay it (else the approve is short and it REVERTS)."""
    seized, flash = _fired(borrow_raw)
    plan = _plan(borrow_raw)
    assert 0 < seized <= _COLL_RAW
    assert seized == plan["seized"]
    # repaid stated independently: quoted value of the seize, divided by Morpho's LIF
    repaid = (seized * ORACLE_PRICE_3000 / ORACLE_PRICE_SCALE) / _LIF_86
    assert plan["repaid"] == pytest.approx(repaid, rel=1e-6)
    assert plan["repaid"] <= borrow_raw                # ← never over-repay
    assert flash >= plan["repaid"]                     # ← flash always covers the pull
    assert flash == plan["repaid"] * (10_000 + config.MORPHO_FLASH_BUFFER_BPS) // 10_000

    if borrow_raw >= _REPAID_FULL:
        assert seized == _COLL_RAW                     # underwater enough → seize everything
    else:
        assert seized < _COLL_RAW                      # healed → clamped below full collateral


def test_seized_flash_deep_underwater_seizes_full_collateral():
    seized, flash = _fired(5000 * 10 ** 6)
    assert seized == _COLL_RAW
    assert flash == pytest.approx(_REPAID_FULL * 1.003, rel=1e-3)


def test_flash_buffer_leaves_the_incentive_intact():
    """B2: the contract ties amountOutMinimum to the FLASH amount, so the buffer is spent out
    of the bonus. It must stay far below the thinnest incentive on Base (lltv=0.945 → 1.68%)."""
    assert config.MORPHO_FLASH_BUFFER_BPS <= 50
    thinnest_bonus = _bonus_from_lltv(0.945)
    assert config.MORPHO_FLASH_BUFFER_BPS / 10_000 < thinnest_bonus / 3


def test_depth_cap_turns_a_whale_into_a_partial_liquidation():
    """B3а: Morpho allows partial liquidation — a position larger than the swap route can
    absorb is cut down, not fired whole into 6% price impact.

    Readiness №7: размер режется до ОПТИМУМА ПРИБЫЛИ, а MORPHO_MAX_POOL_IMPACT_PCT остался
    жёстким потолком сверху (защита от ошибки модели impact'а, а не регулятор размера)."""
    from analysis.dex_liquidity_model import optimal_trade_size_usd
    whale = _plan(3_000_000 * 10 ** 6, collateral_raw=1000 * 10 ** 18)
    assert whale["depth_capped"] is True
    assert whale["seized"] < 1000 * 10 ** 18
    ceiling_usd = config.MORPHO_MAX_POOL_IMPACT_PCT * whale["route_liquidity_usd"]
    optimum_usd = config.MORPHO_SIZE_OPTIMUM_FRACTION * optimal_trade_size_usd(
        whale["route_liquidity_usd"], whale["route"]["fee_rate"],
        whale["inv_lif_wad"] / 10 ** 18)
    assert whale["seized_usd"] == pytest.approx(min(optimum_usd, ceiling_usd), rel=0.01)
    assert whale["seized_usd"] <= ceiling_usd * 1.01


def test_estimate_net_profit_is_net_of_costs():
    """B3б/D3: the soft gate must price swap fee + slippage + flash premium + gas, not a gross
    bonus. Net must land below the gross incentive and stay positive on a healthy ticket."""
    rec = _record(2900 * 10 ** 6)
    plan = _adapter().plan_liquidation(rec)
    net = _adapter().estimate_net_profit_usd(rec, plan)
    gross = plan["repaid_usd"] * (plan["lif"] - 1.0)
    assert 0.0 < net < gross
