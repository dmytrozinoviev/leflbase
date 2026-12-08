"""Газ VTS2 раунда cbXRP 2398 на форке: calldata кодом движка (роутер по пулам форка), исполнение от полосы V6.
usage: (cwd liquidation_engine_base) venv/bin/python vts2_fork.py <label>"""
import json
import os
import sys
import time
for k, v in {"MORPHO_V5_TICK_MODEL": "on", "MORPHO_V5_MAX_POOL_MOVE": "0.08", "MORPHO_V5_TICK_WINDOW": "0.12", "MORPHO_V5_LEG_GAS_RACE": "on"}.items():
    os.environ[k] = v

from web3 import Web3

import config
from services import v5_pool_state as ps
from workers import v6_batch as v6

FORK = "http://127.0.0.1:8547"
ARCH = "https://base-mainnet.public.blastapi.io"
MORPHO = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
MID = "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109"
V6C = Web3.to_checksum_address("0x27c5fA3137E5225905E9Ab76EcAa912Afd2F0652")
LANE = Web3.to_checksum_address("0x1cD78507094eD8F16221d82F3C039641f3BB9E9E")
BORROWERS = ["0xc670dA40348E2d462e5Fa7a3eB8FD915f9f748a7", "0xFDbbdCfeA882DD406b660a7c54Bbf8C2d264a2Cb",
             "0x07A1a21c39133eB463D67B197376F8c49d61A404", "0x874A5C97ABcE28A3151a88B4eCFe11C2C0b28773",
             "0x51D2b4004151DA65c16E91cf1e44f4914580b4B9"]          # топ-5 раунда по призу = VTS2 (порядок плана)
if os.environ.get("FORK_BORROWERS"):                 # подмножество целей (проверка «пачка под глубину роутера»)
    BORROWERS = [b for b in BORROWERS if b[2:10].lower() in os.environ["FORK_BORROWERS"].lower().split(",")]
T_STAR = 1794222526.0
ETH = 2105.0
TIP = int(108.644e9)

w3 = Web3(Web3.HTTPProvider(FORK, request_kwargs={"timeout": 120}))
wa = Web3(Web3.HTTPProvider(ARCH, request_kwargs={"timeout": 60}))
MAB = [{"name": "idToMarketParams", "type": "function", "stateMutability": "view", "inputs": [{"type": "bytes32"}],
        "outputs": [{"type": "address"}] * 4 + [{"type": "uint256"}]},
       {"name": "market", "type": "function", "stateMutability": "view", "inputs": [{"type": "bytes32"}],
        "outputs": [{"type": "uint128"}] * 6},
       {"name": "position", "type": "function", "stateMutability": "view",
        "inputs": [{"type": "bytes32"}, {"type": "address"}],
        "outputs": [{"type": "uint256"}, {"type": "uint128"}, {"type": "uint128"}]}]
PAB = [{"name": "price", "type": "function", "stateMutability": "view", "inputs": [], "outputs": [{"type": "uint256"}]}]

m = w3.eth.contract(MORPHO, abi=MAB)
loan, coll, orc, irm, lltv = m.functions.idToMarketParams(MID).call()
_tsa, _tss, tba, tbs, _lu, _fee = m.functions.market(MID).call()
p_new = w3.eth.contract(orc, abi=PAB).functions.price().call()
p_old = wa.eth.contract(orc, abi=PAB).functions.price().call(block_identifier=55160611)
mult = p_new / p_old
mp = {"loanToken": loan, "collateralToken": coll, "oracle": orc, "irm": irm, "lltv_wad": lltv}
recs, alive = [], []
for b in [Web3.to_checksum_address(x.lower()) for x in BORROWERS]:
    _s, bsh, cr = m.functions.position(MID, b).call()
    braw = bsh * tba // tbs if tbs else 0
    rec = {"market_id": MID, "market_params": mp, "oracle_price": p_old, "collateral_symbol": "cbXRP",
           "debt_symbol": "USDC", "loan_decimals": 6, "borrow_raw": braw, "collateral_raw": cr, "borrow_shares": bsh}
    recs.append((b, rec))
    alive.append(f"{b[:10]} debt=${braw / 1e6:,.0f} coll={cr / 1e6:,.0f}")
print(f"[{sys.argv[1]}] oracle old={p_old} new={p_new} mult={mult:.6f}")
print("  позиции: " + "; ".join(alive))

_ta = config.token_address
_pt = json.load(open('scripts/fork_2398/prod_tokens.json'))
config.token_address = lambda sym: _pt.get(sym) or _ta(sym)  # как на проде
ps.V5_POOLS[:] = json.load(open('scripts/fork_2398/pools_xrp.json'))   # прод: 138 пулов
ps._w3 = w3                                  # пулы роутера — состояние форка
_mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)
def _agg(c):                                 # кусками: 138 пулов + тики одним вызовом не влезают в газ eth_call форка
    out = []
    for i in range(0, len(c), 60):
        out += _mc.functions.aggregate3(c[i:i + 60]).call({"gas": 30_000_000})
    return out
_fresh = ps.parse_results(_agg(ps._calls()), time.time())
ps._state.update(_fresh)
print(f"  пулов: {len(_fresh)}", end="")
if ps.tick_mode() == "on":
    _tk = ps.read_ticks(_agg, {k: dict(v) for k, v in ps._state.items()}, time.time(), None)
    ps._ticks.update(_tk)
    print(f", тиков: {len(_tk)} (tick_mode on)", end="")
print()
plans = v6._build_plans("cbXRP", 2398, {MID: recs}, {"cbXRP"}, mult, int(T_STAR + 4))
assert plans, "нет маршрута"
p = plans[0]
base = w3.eth.get_block("latest")["baseFeePerGas"]
data = v6.with_gas_floor(p, TIP, base, ETH)
print(f"  план: n={p['n']} legs={p['legs']} лимит={p['gas']:,} (масштаб {v6.gas_scale()}) gate={p['gate']} "
      f"minGross≈${p.get('gross_floor_usd')}")
w3.provider.make_request("anvil_impersonateAccount", [LANE])
w3.provider.make_request("anvil_setBalance", [LANE, hex(10**18)])
if config.MORPHO_V6_CONTRACT_CAPPED:            # CAP7: V7 на форке (владелец и оператор — полоса), approve USDC
    art = json.load(open("contracts/out_forge/MorphoBatchLiquidatorV7.sol/MorphoBatchLiquidatorV7.json"))
    init = art["bytecode"]["object"] + MORPHO[2:].lower().rjust(64, "0")
    r = w3.eth.wait_for_transaction_receipt(w3.eth.send_transaction({"from": LANE, "data": init, "gas": 6_000_000}))
    V6C = r["contractAddress"]
    w3.eth.wait_for_transaction_receipt(w3.eth.send_transaction(
        {"from": LANE, "to": V6C, "gas": 200_000,
         "data": Web3.keccak(text="approveMorpho(address,bool)")[:4] + bytes(12) + bytes.fromhex(loan[2:]) + (1).to_bytes(32, "big")}))
    print(f"  V7 на форке: {V6C}")
w3.provider.make_request("evm_setNextBlockTimestamp", [int(T_STAR) - 27])
try:
    est = w3.eth.estimate_gas({"from": LANE, "to": V6C, "data": data})
    print(f"  estimateGas={est:,} → {est / p['gas']:.2f} лимита")
except Exception as e:
    print(f"  estimateGas: {type(e).__name__}: {str(e)[:200]}")
w3.provider.make_request("evm_setNextBlockTimestamp", [int(T_STAR) - 27])
h = w3.eth.send_transaction({"from": LANE, "to": V6C, "data": data, "gas": p["gas"],
                             "maxPriorityFeePerGas": TIP, "maxFeePerGas": TIP + 4 * base})
rc = w3.eth.wait_for_transaction_receipt(h, timeout=300)
t_liq = Web3.keccak(text=v6._T_LIQ)
t_skip = Web3.keccak(text=v6._T_SKIP)
n_liq = sum(1 for lg in rc["logs"] if lg["address"] == MORPHO and lg["topics"][0].hex().removeprefix("0x").startswith("a4946ede"))
ev = []
for lg in rc["logs"]:
    if lg["address"] != V6C:
        continue
    d = bytes(lg["data"])
    if lg["topics"][0] == t_liq:
        w = [int.from_bytes(d[i:i + 32], "big") for i in range(0, len(d), 32)]
        ev.append(f"BatchLiquidated items={w[1]} repaid=${w[2] / 1e6:,.0f} gross=${w[3] / 1e6:,.0f} profit=${w[4] / 1e6:,.2f}")
    elif lg["topics"][0] == t_skip:
        ev.append(f"BatchSkipped reason={int.from_bytes(d[:32], 'big')}")
print(f"  ИСПОЛНЕНИЕ с лимитом {p['gas']:,}: status={rc['status']} gasUsed={rc['gasUsed']:,} "
      f"({rc['gasUsed'] / p['gas']:.2f} лимита) Liquidate={n_liq} {'; '.join(ev)}")
