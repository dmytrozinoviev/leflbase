"""B5b (2026-09-28): план и calldata ДВИЖКА под v5 на состоянии каскада 15.09 — для форк-теста.

Движок видит ровно то, что форк-тест contracts/foundry/MorphoLiquidatorV5.fork.t.sol:
  • позиция 0x549f8311 и рынок cbXRP/USDC — в блоке N*−1 = 51354207;
  • oracle.price() рынка — в N* = 51354208 (цена раунда 684, применённая по cutoff);
  • состояние всех пулов core/adapters/v5_pools.V5_POOLS — в 51354207 (форк свопает по нему).
Дальше — обычный путь гейта: MorphoAdapter.plan_liquidation → build_liquidation (флаг v5 on).

    PYTHONPATH=. venv/bin/python scripts/b5b_fork_plan.py          # RPC_INFURA из .env (архив)
    cd contracts && V5_ENGINE_CALLDATA=$(cat /tmp/b5b_calldata.hex) FORK_URL=<Infura> \\
        forge test --isolate --mt test_engineCalldata -vv
"""
from __future__ import annotations

import os
import sys
import time

from dotenv import dotenv_values
from eth_abi import decode, encode
from web3 import Web3

import config

FORK_BLOCK, NSTAR = 51354207, 51354208
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
MARKET_ID = bytes.fromhex("d4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109")
BORROWER = "0x549f831126e518fBda101db5f76BC22edf204463"
MP = {"loanToken": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
      "collateralToken": "0xcb585250f852C6c6bf90434AB21A00f02833a4af",
      "oracle": "0x031b2EFC8d70042Ac8d9f5c793c4149eC4b60fdE",
      "irm": "0x46415998764C29aB2a25CbeA6254146D50D22687",
      "lltv_wad": 625 * 10 ** 15}
OUT = os.environ.get("B5B_CALLDATA_OUT", "/tmp/b5b_calldata.hex")


def _call(w3, to: str, sig: str, args_t=(), args=(), block=FORK_BLOCK) -> bytes:
    data = Web3.keccak(text=sig)[:4] + (encode(list(args_t), list(args)) if args_t else b"")
    return w3.eth.call({"to": Web3.to_checksum_address(to), "data": data}, block)


def main() -> None:
    url = os.environ.get("FORK_URL") or dotenv_values(".env").get("RPC_INFURA", "")
    if not url:
        sys.exit("FORK_URL / RPC_INFURA not set")
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60}))

    _ss, borrow_shares, collateral = decode(
        ["uint256", "uint128", "uint128"],
        _call(w3, MORPHO, "position(bytes32,address)", ("bytes32", "address"), (MARKET_ID, BORROWER)))
    m = decode(["uint128"] * 6, _call(w3, MORPHO, "market(bytes32)", ("bytes32",), (MARKET_ID,)))
    borrow_raw = borrow_shares * m[2] // m[3] if m[3] else 0
    oracle_price = decode(["uint256"], _call(w3, MP["oracle"], "price()", block=NSTAR))[0]

    # Состояние пулов в N*−1 → v5_pool_state (ts = сейчас: для движка оно «свежее»).
    from services import v5_pool_state as ps
    mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)
    res = mc.functions.aggregate3(ps._calls()).call(block_identifier=FORK_BLOCK)
    now = time.time()
    states = ps.parse_results(res, now)
    for pool, st in states.items():
        ps.set_state(pool, st)

    # WETH/USD из пула WETH/USDC SlipStream-3 того же блока (газ в плане пересчитывается в USDC).
    from cache.price_cache import update_price
    from cache.gas_cache import update_gas_price
    wu = states["0x3fe04a59ebd38cf06080a6f60a98d124eb59392a"]
    eth_usd = (wu["sqrtP"] / 2 ** 96) ** 2 * 10 ** 12
    update_price("WETH", eth_usd)
    update_gas_price(0.01)

    config.MORPHO_V5_ENABLED = True
    config.MORPHO_V5_CONTRACT_ADDRESS = "0x000000000000000000000000000000000000dEaD"
    from core.adapters.morpho_adapter import MorphoAdapter
    ad = MorphoAdapter(contract_address="0x0000000000000000000000000000000000000001")
    record = {"market_params": dict(MP), "collateral_symbol": "cbXRP", "debt_symbol": "USDC",
              "loan_decimals": 6, "oracle_price": oracle_price,
              "collateral_raw": collateral, "borrow_raw": borrow_raw}
    t0 = time.perf_counter()
    plan = ad.plan_liquidation(record)
    t_plan = (time.perf_counter() - t0) * 1000
    est = ad.estimate_net_profit_usd(record, plan)
    cd = ad.build_liquidation(record, BORROWER, None, plan)

    print(f"pools fresh: {len(states)}/{len(ps.V5_POOLS)}  ETH ${eth_usd:,.2f}  "
          f"oracle(N*) {oracle_price}  plan {t_plan:.1f} ms")
    print(f"position: collateral {collateral / 1e6:,.6f} cbXRP, borrow ≈ {borrow_raw / 1e6:,.6f} USDC")
    print(f"plan: seized {plan['seized'] / 1e6:,.6f} cbXRP (${plan['seized_usd']:,.2f})"
          f"{' partial' if plan['depth_capped'] else ''}, repaid {plan['repaid'] / 1e6:,.6f} USDC, "
          f"out ≈ {plan['expected_out_raw'] / 1e6:,.2f} USDC, est net ${est:,.2f}, "
          f"gas {plan['gas_estimate']:,}")
    for leg in plan["legs"]:
        route = " > ".join(f"{h[2]}@{h[3]}({h[0][:10]})" for h in leg["hops"])
        print(f"  leg {leg['amount'] / 1e6:>12,.6f} cbXRP → {leg['out'] / 1e6:>12,.2f} USDC  {route}")
    with open(OUT, "w") as f:
        f.write("0x" + cd.hex())
    print(f"calldata {len(cd)} bytes → {OUT}")


if __name__ == "__main__":
    main()
