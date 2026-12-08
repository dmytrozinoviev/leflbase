"""BR6 (2026-10-05): план и calldata ДВИЖКА под v5 на призе cbZEC/USDC 28.09 19:36 — для приёмки eth_call.

Событие: раунд ZEC/USD 2487 передан в 51917435 (ts 1790624217) и — у этого DualAggregator cutoff ~0 —
применён уже в N* = 51917436 (ts 1790624219). Позиция 0xc8cad81e: HF 1.0004 → 0.9950; её взял
0x759915f8 на idx 1 блока N* (tx 0xa778c23e…, чаевые 214 gwei): repaid 39 508.978184 USDC,
seized 30.4111704 cbZEC.

Движок видит ровно то, что исполнит scripts/br6_zec_callsim.py (eth_call на архиве, blockOverrides N*;
форк Foundry не годится — cbZEC нативный токен Base, код 0xEF, revm его не исполняет):
  • позиция и рынок — в N*−1 = 51917435 (конец блока transmit'а);
  • oracle.price() рынка — в N* (то же, что даёт модель выстрела по времени ×r: реплей B4b, 0.000 bp);
  • состояние всех пулов v5_pools.V5_POOLS (+ строки cbZEC) — в N*−1.
Дальше — обычный путь гейта: MorphoAdapter.plan_liquidation → build_liquidation (флаг v5 on).

    PERIMETER_CBZEC=1 PYTHONPATH=. venv/bin/python scripts/br6_zec_fork_plan.py     # RPC_INFURA (архив)
    PYTHONPATH=. venv/bin/python scripts/br6_zec_callsim.py /tmp/br6_calldata.hex
"""
from __future__ import annotations

import os
import sys
import time

from dotenv import dotenv_values
from eth_abi import decode, encode
from web3 import Web3

import config

FORK_BLOCK, NSTAR = 51917435, 51917436
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
MARKET_ID = bytes.fromhex("e458a501c1103ca3b256f2bcb45d223263fb34b6349d82675494ce3a94ce1327")
BORROWER = "0xC8CaD81E488dA2eBd8D63B22852F2F02629c849b"
WINNER_TX = "0xa778c23ea8dd217aa95b833e2779c387ef0064e5db462f33f958f6d60fb7aed2"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
MP = {"loanToken": USDC,
      "collateralToken": "0xB2000000000000000000008501b13360000cb2EC",
      "oracle": "0xa3CB2d7204F47a468B82C6fAb1CA9675e9F7A272",
      "irm": "0x46415998764C29aB2a25CbeA6254146D50D22687",
      "lltv_wad": 625 * 10 ** 15}
OUT = os.environ.get("BR6_CALLDATA_OUT", "/tmp/br6_calldata.hex")
_TRANSFER = "0x" + Web3.keccak(text="Transfer(address,address,uint256)").hex().removeprefix("0x")


def _call(w3, to: str, sig: str, args_t=(), args=(), block=FORK_BLOCK) -> bytes:
    data = Web3.keccak(text=sig)[:4] + (encode(list(args_t), list(args)) if args_t else b"")
    return w3.eth.call({"to": Web3.to_checksum_address(to), "data": data}, block)


def winner_usdc(w3) -> tuple[int, int, str]:
    """USDC, которые победитель получил в tx сверх отданного (= его прибыль до газа), и газ tx."""
    rc = w3.eth.get_transaction_receipt(WINNER_TX)
    tx = w3.eth.get_transaction(WINNER_TX)
    me = {tx["from"].lower(), (tx["to"] or "").lower()}
    net = 0
    for lg in rc["logs"]:
        if lg["address"].lower() != USDC.lower() or lg["topics"][0].hex().removeprefix("0x") != _TRANSFER[2:]:
            continue
        src, dst = "0x" + lg["topics"][1].hex()[-40:], "0x" + lg["topics"][2].hex()[-40:]
        v = int(bytes(lg["data"]).hex(), 16)
        net += v if dst.lower() in me and src.lower() not in me else 0
        net -= v if src.lower() in me and dst.lower() not in me else 0
    return net, int(rc["gasUsed"]), tx["to"]


def main() -> None:
    if not config.PERIMETER_CBZEC:
        sys.exit("PERIMETER_CBZEC=1 нужен: без него cbZEC вне периметра и пулов v5")
    url = os.environ.get("FORK_URL") or dotenv_values(".env").get("RPC_INFURA", "")
    if not url:
        sys.exit("FORK_URL / RPC_INFURA not set")
    w3 = Web3(Web3.HTTPProvider(url.strip('"'), request_kwargs={"timeout": 60}))

    _ss, borrow_shares, collateral = decode(
        ["uint256", "uint128", "uint128"],
        _call(w3, MORPHO, "position(bytes32,address)", ("bytes32", "address"), (MARKET_ID, BORROWER)))
    m = decode(["uint128"] * 6, _call(w3, MORPHO, "market(bytes32)", ("bytes32",), (MARKET_ID,)))
    borrow_raw = borrow_shares * m[2] // m[3] if m[3] else 0
    oracle_price = decode(["uint256"], _call(w3, MP["oracle"], "price()", block=NSTAR))[0]

    from services import v5_pool_state as ps
    mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)
    res = mc.functions.aggregate3(ps._calls()).call(block_identifier=FORK_BLOCK)
    now = time.time()
    states = ps.parse_results(res, now)
    for pool, st in states.items():
        ps.set_state(pool, st)

    from cache.price_cache import update_price
    from cache.gas_cache import update_gas_price
    wu = states["0x3fe04a59ebd38cf06080a6f60a98d124eb59392a"]       # WETH/USDC SlipStream-3
    eth_usd = (wu["sqrtP"] / 2 ** 96) ** 2 * 10 ** 12
    update_price("WETH", eth_usd)
    update_price("cbZEC", oracle_price / 1e36 * 1e8 / 1e6)
    update_gas_price(0.01)

    config.MORPHO_V5_ENABLED = True
    config.MORPHO_V5_CONTRACT_ADDRESS = "0x000000000000000000000000000000000000dEaD"
    from core.adapters.morpho_adapter import MorphoAdapter
    ad = MorphoAdapter(contract_address="0x0000000000000000000000000000000000000001")
    record = {"market_params": dict(MP), "collateral_symbol": "cbZEC", "debt_symbol": "USDC",
              "loan_decimals": 6, "oracle_price": oracle_price,
              "collateral_raw": collateral, "borrow_raw": borrow_raw}
    t0 = time.perf_counter()
    plan = ad.plan_liquidation(record)
    t_plan = (time.perf_counter() - t0) * 1000
    est = ad.estimate_net_profit_usd(record, plan)
    cd = ad.build_liquidation(record, BORROWER, None, plan)

    zec_pools = {p["pool"].lower() for p in __import__("core.adapters.v5_pools", fromlist=["x"]).V5_POOLS_CBZEC}
    print(f"pools fresh: {len(states)}/{len(ps.V5_POOLS)} (cbZEC {len(zec_pools & set(states))}/3)  "
          f"ETH ${eth_usd:,.2f}  oracle(N*) {oracle_price}  plan {t_plan:.1f} ms")
    print(f"position: collateral {collateral / 1e8:,.8f} cbZEC, borrow ≈ {borrow_raw / 1e6:,.6f} USDC")
    print(f"plan: seized {plan['seized'] / 1e8:,.8f} cbZEC (${plan['seized_usd']:,.2f})"
          f"{' partial' if plan['depth_capped'] else ''}, repaid {plan['repaid'] / 1e6:,.6f} USDC, "
          f"out ≈ {plan['expected_out_raw'] / 1e6:,.2f} USDC, est net ${est:,.2f}, "
          f"gas {plan['gas_estimate']:,}")
    for leg in plan["legs"]:
        route = " > ".join(f"{h[2]}@{h[3]}({h[0][:10]})" for h in leg["hops"])
        print(f"  leg {leg['amount'] / 1e8:>12,.8f} cbZEC → {leg['out'] / 1e6:>12,.2f} USDC  {route}")
    net, gas, to = winner_usdc(w3)
    print(f"winner {to}: net USDC in tx {net / 1e6:,.2f} (до газа), gasUsed {gas:,}")
    with open(OUT, "w") as f:
        f.write("0x" + cd.hex())
    print(f"calldata {len(cd)} bytes → {OUT}")


if __name__ == "__main__":
    main()
