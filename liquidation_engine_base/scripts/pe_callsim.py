"""PERIMETER_EXTRA (22.10.2026): приёмка новых залогов — план и calldata ДВИЖКА на реальных чужих ликвидациях.

Для каждого блока B из аргументов: все Liquidate Morpho в B с залогом из PERIMETER_EXTRA_TOKENS → позиция, рынок,
oracle.price() и состояние пулов v5 — в B−1 (конец предыдущего блока) → MorphoAdapter.plan_liquidation →
build_liquidation (v5) → eth_call на архиве в B−1 с blockOverrides {number: B}: «наша tx первой в B». Исполняет
БОЕВОЙ v5 0xABCDC1df… через зонд scripts/br6/BR6Probe (оператор — state override, как br6_zec_callsim.py; форк
Foundry не годится — cbHYPE нативный токен Base). Печатает: ok, прибыль в USDC у owner, остаток залога, газ.

Чужие ликвидации этих залогов — бэкран раунда фида: цена меняется внутри B, в B−1 позиция ещё здорова. Поэтому
oracle.price() рынка берётся в B (после раунда), а в eth_call код оракула подменяется константой этой цены
(state override) — это ровно «наша tx в B сразу за раундом». Остальное состояние — конец B−1.

Узел — FORK_URL или Tenderly (бесплатный; Infura из .env — ключ прода, его не трогаем: 22.10 отвечал 429).

    PERIMETER_EXTRA=1 PROFIT_GATE_EXCL_GAS=1 MORPHO_MIN_PROFIT_USD=0.001 \\
        PYTHONPATH=. venv/bin/python -u scripts/pe_callsim.py 52342205 52341833 52302757 52635279 52781772
"""
from __future__ import annotations

import os
import sys
import time

import requests
from eth_abi import decode, encode
from web3 import Web3

import config

V5 = "0xABCDC1df8263e0F446a6132d03C3eA67445fEe81"
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
PROBE = "0x00000000000000000000000000000000B6B6B6B6"
LIQ_TOPIC = "0x" + Web3.keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
WETH_USDC_SS3 = "0x3fe04a59ebd38cf06080a6f60a98d124eb59392a"
_HERE = os.path.dirname(os.path.abspath(__file__))
# MP4 (27.10): `--any` — не только залоги PERIMETER_EXTRA (реплей крупных cbETH/USDC пролива 24.10).
ANY_COLL = "--any" in sys.argv
MIN_DEBT = float(sys.argv[sys.argv.index("--min-debt") + 1]) if "--min-debt" in sys.argv else 0.0


def _url() -> str:
    return os.environ.get("FORK_URL", "https://base.gateway.tenderly.co").strip('"')


def _call(w3, to: str, sig: str, types=(), args=(), block=None) -> bytes:
    data = Web3.keccak(text=sig)[:4] + (encode(list(types), list(args)) if types else b"")
    return w3.eth.call({"to": Web3.to_checksum_address(to), "data": data}, block)


def _load_pools(w3, block: int) -> int:
    from services import v5_pool_state as ps
    mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)
    states = ps.parse_results(mc.functions.aggregate3(ps._calls()).call(block_identifier=block), time.time())
    for pool, st in states.items():
        ps.set_state(pool, st)
    if ps.tick_mode() == "on":            # MP4: прод 27.10 — MORPHO_V5_TICK_MODEL=on; без тиков пути «не свежие»
        ticks = ps.read_ticks(lambda c: mc.functions.aggregate3(c).call(block_identifier=block), states, time.time())
        for pool, tk in ticks.items():
            ps.set_ticks(pool, tk)
    from cache.price_cache import update_price
    wu = states[WETH_USDC_SS3]
    update_price("WETH", (wu["sqrtP"] / 2 ** 96) ** 2 * 10 ** 12)
    return len(states)


def _const_code(v: int) -> str:
    """Рантайм-код «вернуть 32-байтную константу» на любой вызов: PUSH32 v PUSH1 0 MSTORE PUSH1 32 PUSH1 0 RETURN."""
    return "0x7f" + format(v, "064x") + "60005260206000f3"


def _sim(url: str, cd: bytes, loan: str, coll: str, own: str, block: int, oracle: str, price: int) -> tuple:
    code = open(os.path.join(_HERE, "br6", "BR6Probe.runtime.hex")).read().strip()
    slot = Web3.keccak(encode(["address", "uint256"], [PROBE, 0])).hex().removeprefix("0x")
    data = Web3.keccak(text="run(address,bytes,address,address,address)")[:4] + encode(
        ["address", "bytes", "address", "address", "address"], [V5, cd, loan, coll, own])
    ts = int(requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                                      "params": [hex(block), False]}, timeout=30).json()["result"]["timestamp"], 16)
    params = [{"from": "0x000000000000000000000000000000000000dEaD", "to": PROBE, "data": "0x" + data.hex(),
               "gas": hex(30_000_000)}, hex(block - 1),
              {PROBE: {"code": code}, V5: {"stateDiff": {"0x" + slot: "0x" + "0" * 63 + "1"}},
               oracle: {"code": _const_code(price)}},
              {"number": hex(block), "time": hex(ts)}]
    r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": params},
                      timeout=60).json()
    if "error" in r:
        raise RuntimeError(str(r["error"])[:200])
    ok, d_loan, d_coll, gas, ret = decode(["bool", "uint256", "uint256", "uint256", "bytes"],
                                          bytes.fromhex(r["result"][2:]))
    return ok, d_loan, d_coll, gas, ret


def case(w3, url: str, own: str, lg: dict) -> None:
    from cache.gas_cache import update_gas_price
    from core.adapters.morpho_adapter import MorphoAdapter
    block = lg["blockNumber"]
    mid = bytes(lg["topics"][1])
    borrower = Web3.to_checksum_address("0x" + bytes(lg["topics"][3]).hex()[-40:])
    loan, coll, oracle, irm, lltv = decode(["address", "address", "address", "address", "uint256"],
                                           _call(w3, MORPHO, "idToMarketParams(bytes32)", ("bytes32",), (mid,)))
    by_addr = {a.lower(): s for s, (a, _d) in config.PERIMETER_EXTRA_TOKENS.items()}
    sym = by_addr.get(coll.lower())
    if not sym and ANY_COLL:                               # MP4: любой залог периметра (cbETH, WETH, cbBTC…)
        sym = config._symbol_for_address(coll)
    if not sym:
        return
    loan_sym = config._symbol_for_address(loan) or "?"
    loan_dec = decode(["uint8"], _call(w3, loan, "decimals()"))[0]
    coll_dec = decode(["uint8"], _call(w3, coll, "decimals()"))[0]
    _ss, shares, collateral = decode(["uint256", "uint128", "uint128"], _call(
        w3, MORPHO, "position(bytes32,address)", ("bytes32", "address"), (mid, borrower), block - 1))
    m = decode(["uint128"] * 6, _call(w3, MORPHO, "market(bytes32)", ("bytes32",), (mid,), block - 1))
    borrow_raw = shares * m[2] // m[3] if m[3] else 0
    price = decode(["uint256"], _call(w3, oracle, "price()", block=block))[0]       # после раунда в B
    hf = (collateral * price // 10 ** 36) * lltv / 1e18 / borrow_raw if borrow_raw else 0.0
    _load_pools(w3, block - 1)
    update_gas_price(0.01)
    ad = MorphoAdapter(contract_address="0x0000000000000000000000000000000000000001")
    record = {"market_params": {"loanToken": loan, "collateralToken": coll, "oracle": oracle, "irm": irm,
                                "lltv_wad": lltv},
              "collateral_symbol": sym, "debt_symbol": loan_sym, "loan_decimals": loan_dec,
              "oracle_price": price, "collateral_raw": collateral, "borrow_raw": borrow_raw}
    if borrow_raw / 10 ** loan_dec < MIN_DEBT:
        return
    head = (f"{sym}/{loan_sym} B={block} borrower {borrower[:10]} debt {borrow_raw / 10 ** loan_dec:,.4f} "
            f"HF (позиция B−1, цена B) {hf:.4f}")
    if hf >= 1.0:
        print(f"{head}  → здорова и по цене B — не ликвидируема (частичная/иная причина), пропуск")
        return
    try:
        plan = ad.plan_liquidation(record)
        est = ad.estimate_net_profit_usd(record, plan)
        cd = ad.build_liquidation(record, borrower, None, plan)
    except Exception as e:                                  # noqa: BLE001 — печатаем причину отказа плана
        print(f"{head}  → PLAN FAIL {type(e).__name__}: {str(e)[:140]}")
        return
    ok, d_loan, d_coll, gas, ret = _sim(url, cd, loan, coll, own, block, oracle, price)
    route = " | ".join(" > ".join(f"{h[2]}@{h[3]}" for h in leg["hops"]) for leg in plan["legs"])
    print(f"{head}\n    plan: seized {plan['seized'] / 10 ** coll_dec:,.6f} {sym}, repaid "
          f"{plan['repaid'] / 10 ** loan_dec:,.4f} {loan_sym}, est ${est:,.4f}, gas≈{plan['gas_estimate']:,} ticks={plan.get('ticks_crossed', 0)}  {route}"
          f"\n    sim : ok={ok} profit {d_loan / 10 ** loan_dec:,.4f} {loan_sym}, leftover {d_coll / 10 ** coll_dec:.8f} "
          f"{sym}, gas {gas:,}{'' if ok else '  revert 0x' + bytes(ret)[:68].hex()}")


def main() -> None:
    if not config.PERIMETER_EXTRA:
        sys.exit("PERIMETER_EXTRA=1 нужен")
    config.MORPHO_V5_ENABLED = True
    config.MORPHO_V5_CONTRACT_ADDRESS = "0x000000000000000000000000000000000000dEaD"
    url = _url()
    w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 60}))
    own = Web3.to_checksum_address("0x" + _call(w3, V5, "owner()")[-20:].hex())
    print(f"node {url.split('/')[2]}, v5 {V5}, owner {own}, PROFIT_GATE_EXCL_GAS={config.PROFIT_GATE_EXCL_GAS}")
    args = [a for i, a in enumerate(sys.argv[1:], 1)
            if a not in ("--any", "--min-debt") and sys.argv[i - 1] != "--min-debt"]
    for b in map(int, args):
        for lg in w3.eth.get_logs({"address": MORPHO, "topics": [LIQ_TOPIC], "fromBlock": b, "toBlock": b}):
            try:
                case(w3, url, own, lg)
            except Exception as e:                          # noqa: BLE001 — один случай не валит остальные
                print(f"B={b}: ERROR {type(e).__name__}: {str(e)[:160]}")


if __name__ == "__main__":
    main()
