"""
Sprint S3 (Phase C / C6) — Morpho calldata: encoder round-trip + build_liquidation sizing.

Deterministic, offline (no network / DB): the liquidateMorpho (OP=8) ABI encoder round-trips
and pins the MarketParams field order; MorphoAdapter.build_liquidation computes seized/flash
from a fetcher record, honours the §3.7 repaidAssets ≤ borrow guard, and skips exotic
collateral with no swap route (§3.5). Nothing writes / fires / hits RPC.

⚠️ REWRITTEN 2026-08-14 (fixplan B1). The sizing tests here used to recompute
`repaid = seized × price × lltv / 1e36` — the same wrong formula the builder had — so they
were green while every real fire would have reverted. The expected repaid is now derived
from an INDEPENDENT source: services.morpho_positions_fetcher._bonus_from_lltv, which
implements Morpho's LIF curve (and always did, correctly). A test that recomputes the code
under test is not a test.
"""

from __future__ import annotations

import time

import pytest
from eth_abi import decode
from web3 import Web3

import analysis.calldata_encoder as ce
import config
from core.adapters.morpho_adapter import MorphoAdapter
from services.morpho_positions_fetcher import _bonus_from_lltv

# ── Dummy token addresses (offline ABI round-trip only, chain-agnostic) ───────────
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
BORROWER = "0x1111111111111111111111111111111111111111"
CONTRACT = "0x605E42692Bf76DEDA59d02B3132cBef07dD6eb70"

LLTV_86 = 860000000000000000  # 0.86e18
# Morpho oracle scale: coll_value_raw = collateral_raw × price / 1e36 (loan raw units).
# WETH(1e18) → USDC(1e6) @ $3000 → price = 3000e6/1e18 × 1e36 = 3e27.
ORACLE_PRICE_3000 = 3 * 10 ** 27


def _adapter() -> MorphoAdapter:
    return MorphoAdapter(contract_address=CONTRACT)


def _weth_usdc_record(*, collateral_raw: int, borrow_raw: int, lltv_wad: int = LLTV_86) -> dict:
    return {
        "collateral_symbol": "WETH",
        "debt_symbol": "USDC",
        "collateral_decimals": 18,
        "loan_decimals": 6,
        "market_params": {
            "loanToken": USDC, "collateralToken": WETH,
            "oracle": ORACLE, "irm": IRM, "lltv_wad": lltv_wad,
        },
        "oracle_price": ORACLE_PRICE_3000,
        "collateral_raw": collateral_raw,
        "borrow_raw": borrow_raw,
        "collateral_usd": (collateral_raw / 1e18) * 3000.0,
    }


def _lif(lltv_wad: int) -> float:
    """Morpho liquidation incentive factor, from the INDEPENDENT fetcher-side implementation."""
    return 1.0 + _bonus_from_lltv(lltv_wad / 1e18)


def _decoded(rec: dict, *, fresh: dict | None = None) -> dict:
    """Venue-agnostic view of the built calldata. OP=8 (Uniswap) and OP=11 (Aerodrome)
    share their first five fields and both end with (minProfitWei, deadline), so the
    sizing assertions below read the same either way."""
    cd = _adapter().build_liquidation(rec, BORROWER, fresh)
    is_aero = cd[:4] == ce.LIQUIDATE_MORPHO_AERO_SELECTOR
    dec = decode(ce._MORPHO_AERO_TYPES if is_aero else ce._MORPHO_TYPES, cd[4:])
    return {"venue": "aerodrome" if is_aero else "uniswap", "market": dec[0],
            "borrower": dec[1], "seized": dec[2], "flash": dec[4],
            "min_profit": dec[-2], "deadline": dec[-1], "raw": dec}


def _expected_flash(repaid: int) -> int:
    return repaid * (10_000 + config.MORPHO_FLASH_BUFFER_BPS) // 10_000


# ── encoder ───────────────────────────────────────────────────────────────────────
def test_encoder_selector_matches_contract_signature():
    expected = Web3.keccak(
        text="liquidateMorpho((address,address,address,address,uint256),"
             "address,uint256,address,uint256,bytes,uint256,uint256)"
    )[:4]
    assert ce.LIQUIDATE_MORPHO_SELECTOR == expected


def test_encoder_roundtrip_and_marketparams_field_order():
    swap_path = bytes.fromhex("aabbccddee")
    cd = ce.encode_liquidate_morpho(
        loan_token=USDC, collateral_token=WETH, oracle=ORACLE, irm=IRM, lltv_wad=LLTV_86,
        borrower=BORROWER, seized_assets_wei=123, debt_asset=USDC, flash_amount_wei=456,
        swap_path=swap_path, min_profit_wei=7, deadline=99,
    )
    assert cd[:4] == ce.LIQUIDATE_MORPHO_SELECTOR
    dec = decode(ce._MORPHO_TYPES, cd[4:])
    mp = dec[0]
    # on-chain MarketParams order: (loanToken, collateralToken, oracle, irm, lltv)
    assert Web3.to_checksum_address(mp[0]) == Web3.to_checksum_address(USDC)
    assert Web3.to_checksum_address(mp[1]) == Web3.to_checksum_address(WETH)
    assert Web3.to_checksum_address(mp[2]) == Web3.to_checksum_address(ORACLE)
    assert Web3.to_checksum_address(mp[3]) == Web3.to_checksum_address(IRM)
    assert mp[4] == LLTV_86
    assert Web3.to_checksum_address(dec[1]) == Web3.to_checksum_address(BORROWER)
    assert dec[2] == 123
    assert Web3.to_checksum_address(dec[3]) == Web3.to_checksum_address(USDC)
    assert dec[4] == 456
    assert dec[5] == swap_path
    assert dec[6] == 7
    assert dec[7] == 99


# ── build_liquidation sizing (B1: repaid = seized_quoted / LIF, NOT × lltv) ─────────
@pytest.mark.parametrize("lltv", [0.625, 0.86, 0.915, 0.945, 0.98])
def test_repaid_matches_morpho_lif_and_flash_covers_it(lltv):
    """The B1 invariant on every lltv that exists on Base: what Morpho will pull
    (seized_quoted / LIF) must be what we size the flash for, and the flash must cover it.

    With borrow_raw = quoted the position is at HF = lltv < 1 and repaid < borrow, so the
    §3.7 clamp stays out of the way and this measures the formula alone."""
    lltv_wad = int(lltv * 1e18)
    quoted = 3000 * 10 ** 6                      # 1 WETH @ $3000, in USDC raw units
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=quoted, lltv_wad=lltv_wad)
    d = _decoded(rec)
    seized, flash = d["seized"], d["flash"]

    assert seized == 10 ** 18                    # full collateral (guard not triggered)
    expected_repaid = quoted / _lif(lltv_wad)
    plan = _adapter().plan_liquidation(rec)
    assert plan["repaid"] == pytest.approx(expected_repaid, rel=1e-9)
    assert flash >= plan["repaid"]               # ← the fire-or-revert invariant
    assert flash == _expected_flash(plan["repaid"])
    # The old `repaid = quoted × lltv` would have under-sized the flash on every one of these.
    assert plan["repaid"] > quoted * lltv


def test_build_liquidation_partial_heal_clamps_seized_to_borrow():
    # §3.7: borrow shrank to 2000e6 → seizing all would over-repay & revert.
    # The guard must clamp seized so recomputed repaid ≤ borrow_raw.
    borrow_raw = 2000 * 10 ** 6
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=borrow_raw)
    d = _decoded(rec)
    seized, flash = d["seized"], d["flash"]
    plan = _adapter().plan_liquidation(rec)
    assert 0 < seized < 10 ** 18                 # clamped below the full collateral
    assert plan["repaid"] <= borrow_raw          # never over-repay the debt
    assert plan["repaid"] == pytest.approx(seized * 3000e6 / 1e18 / _lif(LLTV_86), rel=1e-6)
    assert flash == _expected_flash(plan["repaid"])


def test_clamp_engages_just_below_hf_one():
    """B1's second failure layer: at HF≈1 the old code got repaid == borrow_raw exactly, so
    `repaid > borrow_raw` was False and the clamp never fired — while the REAL repaid was
    ~11% above the borrow → borrowShares underflow inside Morpho → revert. With the correct
    formula the clamp must engage here."""
    quoted = 3000 * 10 ** 6
    borrow_raw = int(quoted * 0.86 / 0.9999)     # HF = 0.9999, a hair under 1
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=borrow_raw)
    plan = _adapter().plan_liquidation(rec)
    assert plan["seized"] < 10 ** 18             # clamped
    assert plan["repaid"] <= borrow_raw
    assert plan["flash_amount"] >= plan["repaid"]


# ── B3а: pool-depth cap → partial liquidation instead of a slippage-eating whale ────
def test_seized_capped_by_route_liquidity():
    """A position far bigger than the route can absorb is cut to an executable slice of the
    CHOSEN route, not skipped and not fired whole.

    Readiness №7 (2026-08-14): the slice is now the PROFIT OPTIMUM (a fraction of
    dex_liquidity_model.optimal_trade_size_usd), with MORPHO_MAX_POOL_IMPACT_PCT left as the
    hard ceiling on model error — it used to be the ceiling that decided the size outright."""
    from analysis.dex_liquidity_model import optimal_trade_size_usd
    coll_raw = 1000 * 10 ** 18                   # 1000 WETH = $3M ≫ any Base pool's slice
    rec = _weth_usdc_record(collateral_raw=coll_raw, borrow_raw=3_000_000 * 10 ** 6)
    plan = _adapter().plan_liquidation(rec)
    ceiling_usd = config.MORPHO_MAX_POOL_IMPACT_PCT * plan["route_liquidity_usd"]
    optimum_usd = config.MORPHO_SIZE_OPTIMUM_FRACTION * optimal_trade_size_usd(
        plan["route_liquidity_usd"], plan["route"]["fee_rate"], plan["inv_lif_wad"] / 10 ** 18)
    assert plan["depth_capped"] is True
    assert plan["seized"] < coll_raw
    assert plan["seized_usd"] == pytest.approx(min(optimum_usd, ceiling_usd), rel=0.01)
    assert plan["seized_usd"] <= ceiling_usd * 1.01


def test_small_ticket_not_capped():
    # borrow = the full quoted value → repaid < borrow, so neither the depth cap nor §3.7 bites.
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=3000 * 10 ** 6)
    plan = _adapter().plan_liquidation(rec)
    assert plan["depth_capped"] is False
    assert plan["seized"] == 10 ** 18


# ── B2: calldata rebuilt on the confirm's fresh state ───────────────────────────────
def test_fresh_state_overrides_snapshot_sizing():
    """A price move between the scan snapshot and the on-chain confirm must land in the
    calldata: same collateral, higher oracle price → proportionally more repaid."""
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=4000 * 10 ** 6)
    base = _adapter().plan_liquidation(rec)
    fresh = {"oracle_price": ORACLE_PRICE_3000 * 11 // 10,   # +10%
             "collateral_raw": 10 ** 18, "borrow_raw": 4000 * 10 ** 6}
    moved = _adapter().plan_liquidation(rec, fresh)
    assert moved["repaid"] == pytest.approx(base["repaid"] * 1.1, rel=1e-6)
    assert _decoded(rec, fresh=fresh)["flash"] == moved["flash_amount"]


# ── B4: deadline must outlive the calldata reuse TTL ────────────────────────────────
def test_deadline_outlives_precalldata_ttl():
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=2600 * 10 ** 6)
    deadline = _decoded(rec)["deadline"]
    margin = deadline - time.time()
    assert margin > config.MORPHO_PRECALLDATA_MAX_AGE_SEC + 30, (
        "calldata may be reused for MORPHO_PRECALLDATA_MAX_AGE_SEC and still needs room for "
        "inclusion — a deadline equal to the TTL fires 'FLP: EXPIRED'")


def test_build_liquidation_exotic_collateral_raises():
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=2600 * 10 ** 6)
    rec["collateral_symbol"] = "PTsUSDe"         # no swap route → §3.5 skip
    import pytest
    with pytest.raises(ValueError, match="no swap route"):
        _adapter().build_liquidation(rec, BORROWER)


def test_build_liquidation_incomplete_market_params_raises():
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=2600 * 10 ** 6)
    rec["market_params"] = {"loanToken": USDC, "collateralToken": WETH,
                            "oracle": "", "irm": IRM, "lltv_wad": LLTV_86}
    import pytest
    with pytest.raises(ValueError, match="incomplete market_params"):
        _adapter().build_liquidation(rec, BORROWER)


def test_build_calldata_wraps_liqcalldata():
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=2600 * 10 ** 6)
    lc = _adapter().build_calldata(
        rec, BORROWER, WETH, USDC, 0, b"", 0, "WETH", None,
    )
    assert lc.contract_address == CONTRACT
    assert lc.calldata[:4] in (ce.LIQUIDATE_MORPHO_SELECTOR, ce.LIQUIDATE_MORPHO_AERO_SELECTOR)
    assert lc.atoken_calldata is None


# ── B3в: venue selection + Aerodrome calldata ───────────────────────────────────────
def test_venue_is_chosen_on_money_not_depth():
    """cbBTC→USDC has three routes: Uniswap direct ($8.37M @ 0.05%), Aerodrome direct
    ($8.97M @ 0.011%) and Aerodrome via the DEEPER cbBTC/WETH pool ($9.9M route @ 0.30%).
    Picking on depth alone takes the last one and pays 27× the fee — the planner must not."""
    cands = config.swap_route_candidates("cbBTC", "USDC")
    deepest = max(cands, key=lambda c: c["liquidity_usd"])
    assert deepest["out_symbol"] == "WETH" and deepest["needs_tail"], "fixture assumption"

    rec = {
        "collateral_symbol": "cbBTC", "debt_symbol": "USDC",
        "collateral_decimals": 8, "loan_decimals": 6,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,   # addrs unused for routing
                          "oracle": ORACLE, "irm": IRM, "lltv_wad": LLTV_86},
        # 1 cbBTC (1e8) quoted at $60k in USDC raw units → price = 60000e6/1e8 × 1e36
        "oracle_price": 60000 * 10 ** 6 * 10 ** 36 // 10 ** 8,
        "collateral_raw": 10 ** 8, "borrow_raw": 60000 * 10 ** 6,
        "collateral_usd": 60000.0,
    }
    plan = _adapter().plan_liquidation(rec)
    assert plan["venue"] == "aerodrome"
    assert plan["route"]["out_symbol"] == "USDC"      # the direct, cheap Aerodrome pool
    assert plan["route"]["needs_tail"] is False


def test_lbtc_is_liquidatable_only_through_aerodrome():
    """LBTC has NO Uniswap V3 liquidity on Base — before B3в has_swap_route rejected it on
    every tick. Its $3.39M LBTC/cbBTC Aerodrome pool is the whole route."""
    assert config.has_verified_swap_route("LBTC", "USDC") is False
    assert _adapter().has_swap_route("LBTC", "USDC") is True
    route = config.swap_route_candidates("LBTC", "USDC")
    assert [r["venue"] for r in route] == ["aerodrome"]
    assert route[0]["out_symbol"] == "cbBTC" and route[0]["needs_tail"] is True


def test_aerodrome_calldata_carries_tick_spacing_and_tail():
    rec = _weth_usdc_record(collateral_raw=10 ** 18, borrow_raw=3000 * 10 ** 6)
    cd = _adapter().build_liquidation(rec, BORROWER)
    assert cd[:4] == ce.LIQUIDATE_MORPHO_AERO_SELECTOR      # WETH→USDC: Aerodrome is deeper+cheaper
    dec = decode(ce._MORPHO_AERO_TYPES, cd[4:])
    aero_out, tick_spacing, tail = dec[5], dec[6], dec[7]
    assert Web3.to_checksum_address(aero_out) == Web3.to_checksum_address(config.USDC_ADDRESS)
    assert tick_spacing == config.AERODROME_LEGS[("WETH", "USDC")]["tick_spacing"]
    assert tail == b""                                     # leg already lands in the loan token


def test_uniswap_venue_still_selected_where_it_wins():
    """SOL/cbXRP have no usable Aerodrome pool — the Uniswap path must stay reachable."""
    assert [c["venue"] for c in config.swap_route_candidates("SOL", "USDC")] == ["uniswap"]
    assert [c["venue"] for c in config.swap_route_candidates("cbXRP", "USDC")] == ["uniswap"]


# ── encoder ↔ deployed ABI (the mismatch no unit test would otherwise catch) ────────
def _abi_signature(entry: dict) -> str:
    def _t(i):
        return "(" + ",".join(_t(c) for c in i["components"]) + ")" if i["type"] == "tuple" else i["type"]
    return f"{entry['name']}(" + ",".join(_t(i) for i in entry["inputs"]) + ")"


@pytest.mark.parametrize("fn,selector", [
    ("liquidateMorpho", "LIQUIDATE_MORPHO_SELECTOR"),
    ("liquidateMorphoAerodrome", "LIQUIDATE_MORPHO_AERO_SELECTOR"),
])
def test_encoder_selector_matches_compiled_contract_abi(fn, selector):
    """The Python encoders are hand-written type lists; the contract is the source of truth.
    A field-order slip between them is invisible to every other test here and shows up only
    as a revert on a live fire — so compare against the COMPILED artifact's ABI."""
    import json
    import pathlib
    artifact = (pathlib.Path(__file__).resolve().parents[1]
                / "contracts/artifacts/src/FlashLiquidatorProtocol.sol/FlashLiquidatorProtocol.json")
    if not artifact.exists():
        pytest.skip("contract artifact not compiled (npx hardhat compile)")
    abi = json.loads(artifact.read_text())["abi"]
    entry = next(e for e in abi if e.get("name") == fn and e["type"] == "function")
    assert getattr(ce, selector) == Web3.keccak(text=_abi_signature(entry))[:4]
