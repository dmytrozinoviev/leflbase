"""B5 (2026-09-28): calldata for MorphoLiquidatorV5.liquidate().

The contract itself is proven on a fork (contracts/foundry/MorphoLiquidatorV5.fork.t.sol,
contracts/scripts/v5/receipt_gas_replay.sh). Here: the Python encoder produces byte-for-byte
what foundry's `cast calldata` produces for the same arguments, and its selector is the one in
the compiled ABI — so a calldata built by the engine is exactly what the fork test fired.
"""
import json
import os

import pytest
from eth_abi import decode
from web3 import Web3

from analysis.calldata_encoder import (
    LIQUIDATE_MORPHO_V5_SELECTOR,
    V5_HOP_AGGREGATOR,
    V5_HOP_V3_POOL,
    _MORPHO_V5_TYPES,
    encode_liquidate_morpho_v5,
)

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBXRP = "0xcb585250f852C6c6bf90434AB21A00f02833a4af"
WETH = "0x4200000000000000000000000000000000000006"
ORACLE = "0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE"
IRM = "0x46415998764C29aB2a25CbeA6254146D50D22687"
BORROWER = "0x549f831126e518fBda101db5f76BC22edf204463"
SS3_XRP_WETH = "0xB90fe999Be6869AF0aFC557DCCfBE169EA3403D6"
SS3_WETH_USDC = "0x3FE04A59Ebd38cF06080a6F60a98D124eb59392A"
AGG = "0x00000000000000000000000000000000000a9960"

# keccak of `cast calldata "liquidate(...)" <same args as _golden()>` (forge 1.5.1, 2026-09-28)
_CAST_GOLDEN_KECCAK = "0xf07a42911d7d119551d5c0b8713921c77b0194556c36e181626e14e559a568f3"


def _golden(**over):
    kw = dict(
        loan_token=USDC, collateral_token=CBXRP, oracle=ORACLE, irm=IRM,
        lltv_wad=625_000_000_000_000_000, borrower=BORROWER,
        seized_assets_wei=67_763_967_640, min_profit_wei=1_000_000_000, deadline=1789497800,
        legs=[
            (40_658_380_584, [(V5_HOP_V3_POOL, SS3_XRP_WETH, WETH, b""),
                              (V5_HOP_V3_POOL, SS3_WETH_USDC, USDC, b"")]),
            (0, [(V5_HOP_AGGREGATOR, AGG, USDC, bytes.fromhex("deadbeef"))]),
        ],
    )
    kw.update(over)
    return encode_liquidate_morpho_v5(**kw)


def test_matches_cast_calldata_byte_for_byte():
    assert Web3.keccak(_golden()).hex().removeprefix("0x") == _CAST_GOLDEN_KECCAK.removeprefix("0x")


def test_selector_is_the_compiled_abi_one():
    abi_path = os.path.join(os.path.dirname(__file__), "..", "contracts", "abi", "MorphoLiquidatorV5.json")
    abi = json.load(open(abi_path))
    fn = next(f for f in abi if f.get("type") == "function" and f["name"] == "liquidate")
    def _t(p):   # canonical ABI type, tuples expanded
        if p["type"].startswith("tuple"):
            return "(" + ",".join(_t(c) for c in p["components"]) + ")" + p["type"][len("tuple"):]
        return p["type"]
    sig = "liquidate(" + ",".join(_t(p) for p in fn["inputs"]) + ")"
    assert Web3.keccak(text=sig)[:4] == LIQUIDATE_MORPHO_V5_SELECTOR
    assert len(fn["inputs"]) == len(_MORPHO_V5_TYPES)


def test_round_trip():
    mp, borrower, seized, shares, min_profit, deadline, legs = decode(_MORPHO_V5_TYPES, _golden()[4:])
    assert mp[4] == 625_000_000_000_000_000
    assert Web3.to_checksum_address(borrower) == BORROWER
    assert (seized, shares, min_profit, deadline) == (67_763_967_640, 0, 1_000_000_000, 1789497800)
    assert legs[0][0] == 40_658_380_584 and len(legs[0][1]) == 2
    assert legs[1][0] == 0 and legs[1][1][0][0] == V5_HOP_AGGREGATOR
    assert legs[1][1][0][3] == bytes.fromhex("deadbeef")


def test_repaid_shares_mode():
    data = _golden(seized_assets_wei=0, repaid_shares=12345)
    _, _, seized, shares, *_ = decode(_MORPHO_V5_TYPES, data[4:])
    assert (seized, shares) == (0, 12345)


@pytest.mark.parametrize("seized,shares", [(0, 0), (1, 1)])
def test_exactly_one_of_seized_or_shares(seized, shares):
    with pytest.raises(ValueError, match="exactly one"):
        _golden(seized_assets_wei=seized, repaid_shares=shares)


def test_leg_must_end_in_loan_token():
    with pytest.raises(ValueError, match="loan token"):
        _golden(legs=[(0, [(V5_HOP_V3_POOL, SS3_XRP_WETH, WETH, b"")])])


def test_no_legs_or_empty_leg():
    with pytest.raises(ValueError, match="no legs"):
        _golden(legs=[])
    with pytest.raises(ValueError, match="empty leg"):
        _golden(legs=[(0, [])])
