"""P2 (ревью 10.11, Н2): цепочка пачек одного рынка на форке cbXRP 2398 — общая ли у них ёмкость роутера.
План — по состоянию ДО блока разлока (как на проде: план при transmit), исполнение — на нашем месте блока 55160612
(после idx 2, metacall idx 3 и конкурентов idx 4–5). tx1 = цели №1–3 (VTS2), tx2 = №4–5 (средние) от одной полосы подряд.
Режимы: old — каждая пачка от нетронутых пулов (до P2); new — общий бюджет cap_used. FRAC — V6_SEIZED_CAP_FRAC.
usage (cwd liquidation_engine_base, anvil на 8547 у блока 55160611, прокси rr_proxy.py):
  PYTHONPATH=. venv/bin/python -u scripts/fork_2398/chain_fork.py"""
import copy
import json
import os
import time

for k, v in {"MORPHO_V5_TICK_MODEL": "on", "MORPHO_V5_MAX_POOL_MOVE": "0.08", "MORPHO_V5_TICK_WINDOW": "0.12",
             "MORPHO_V5_LEG_GAS_RACE": "on", "MORPHO_V6_CONTRACT_CAPPED": "1", "V6_GAS_LIMIT_SCALE": "0.8"}.items():
    os.environ[k] = v

from web3 import Web3

import config
from services import v5_pool_state as ps
from workers import v6_batch as v6

D = os.path.dirname(os.path.abspath(__file__))
FORK = "http://127.0.0.1:8547"
MORPHO = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
MID = "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109"
LANE = Web3.to_checksum_address("0x1cD78507094eD8F16221d82F3C039641f3BB9E9E")
TX1 = ["0xc670dA40348E2d462e5Fa7a3eB8FD915f9f748a7", "0xFDbbdCfeA882DD406b660a7c54Bbf8C2d264a2Cb",
       "0x07A1a21c39133eB463D67B197376F8c49d61A404"]
TX2 = ["0x874A5C97ABcE28A3151a88B4eCFe11C2C0b28773", "0x51D2b4004151DA65c16E91cf1e44f4914580b4B9"]
TS = 1794222498
T_STAR = 1794222526.0
ETH = 2105.0
TIP = int(108.644e9)

w3 = Web3(Web3.HTTPProvider(FORK, request_kwargs={"timeout": 600}))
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
mp = {"loanToken": loan, "collateralToken": coll, "oracle": orc, "irm": irm, "lltv_wad": lltv}


def rpc(method, params):
    r = w3.provider.make_request(method, params)
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error']}")
    return r.get("result")


def book():
    _tsa, _tss, tba, tbs, _lu, _fee = m.functions.market(MID).call()
    out = {}
    for b in TX1 + TX2:
        b = Web3.to_checksum_address(b.lower())
        _s, bsh, cr = m.functions.position(MID, b).call()
        out[b] = {"market_id": MID, "market_params": mp, "collateral_symbol": "cbXRP", "debt_symbol": "USDC",
                  "loan_decimals": 6, "borrow_raw": bsh * tba // tbs if tbs else 0, "collateral_raw": cr,
                  "borrow_shares": bsh}
    return out


# ── S0: книга и пулы на момент плана (до блока разлока) ──
p_old = w3.eth.contract(orc, abi=PAB).functions.price().call()
book0 = book()
_ta = config.token_address
_pt = json.load(open(os.path.join(D, "prod_tokens.json")))
config.token_address = lambda sym: _pt.get(sym) or _ta(sym)
ps.V5_POOLS[:] = json.load(open(os.path.join(D, "pools_xrp.json")))
ps._w3 = w3
_mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)


def _agg(c):
    out = []
    for i in range(0, len(c), 60):
        out += _mc.functions.aggregate3(c[i:i + 60]).call({"gas": 30_000_000})
    return out


t0 = time.time()
state0 = ps.parse_results(_agg(ps._calls()), time.time())
ticks0 = ps.read_ticks(_agg, {k: dict(v) for k, v in state0.items()}, time.time(), None)
print(f"S0: пулов {len(state0)}, тиков {len(ticks0)} за {time.time() - t0:.0f} с; oracle {p_old}")
print("  книга S0: " + "; ".join(f"{b[:10]} ${r['borrow_raw'] / 1e6:,.0f}" for b, r in book0.items()))

# ── блок 55160612 до нашего места: idx 2, metacall idx 3, конкуренты idx 4–5 ──
for f in ("raw_2.txt", "raw_3.txt", "raw_4.txt", "raw_5.txt"):
    rpc("evm_setNextBlockTimestamp", [TS])
    h = rpc("eth_sendRawTransaction", [open(os.path.join(D, f)).read().strip()])
    rc = w3.eth.wait_for_transaction_receipt(h, timeout=600)
    print(f"  {f}: status={rc['status']} gasUsed={rc['gasUsed']:,}")
p_new = w3.eth.contract(orc, abi=PAB).functions.price().call()
mult = p_new / p_old
book1 = book()
print(f"S1 (наше место): oracle {p_new} mult {mult:.6f}; книга: "
      + "; ".join(f"{b[:10]} ${r['borrow_raw'] / 1e6:,.0f}" for b, r in book1.items()))

rpc("anvil_impersonateAccount", [LANE])
rpc("anvil_setBalance", [LANE, hex(10**18)])
art = json.load(open("contracts/out_forge/MorphoBatchLiquidatorV7.sol/MorphoBatchLiquidatorV7.json"))
init = art["bytecode"]["object"] + MORPHO[2:].lower().rjust(64, "0")
V7 = w3.eth.wait_for_transaction_receipt(w3.eth.send_transaction({"from": LANE, "data": init, "gas": 6_000_000}))[
    "contractAddress"]
w3.eth.wait_for_transaction_receipt(w3.eth.send_transaction(
    {"from": LANE, "to": V7, "gas": 200_000,
     "data": Web3.keccak(text="approveMorpho(address,bool)")[:4] + bytes(12) + bytes.fromhex(loan[2:])
     + (1).to_bytes(32, "big")}))
snap = rpc("evm_snapshot", [])
t_liq = Web3.keccak(text=v6._T_LIQ)
t_skip = Web3.keccak(text=v6._T_SKIP)
base = w3.eth.get_block("latest")["baseFeePerGas"]


def run(mode, frac):
    global snap
    rpc("evm_revert", [snap])
    snap = rpc("evm_snapshot", [])
    config.V6_SEIZED_CAP_FRAC = frac
    config.V6_VT_CHAIN_ROUTE_CAP = mode == "new"
    ps._state.clear()
    ps._state.update(copy.deepcopy(state0))      # план — по пулам S0 (до разлока)
    ps._ticks.clear()
    ps._ticks.update(copy.deepcopy(ticks0))
    now = time.time()
    for k in ps._state:                           # свежесть для роутера — «сейчас»
        ps._state[k]["ts"] = now
    for k in ps._ticks:
        if isinstance(ps._ticks[k], dict) and "ts" in ps._ticks[k]:
            ps._ticks[k]["ts"] = now
    used = {} if mode == "new" else None
    rows = []
    for name, bs in (("tx1 VTS2", TX1), ("tx2 сред", TX2)):
        recs = [(Web3.to_checksum_address(b.lower()), dict(book0[Web3.to_checksum_address(b.lower())],
                                                           oracle_price=p_old)) for b in bs]
        kw = {"cap_used": used} if used is not None else {}
        plans = v6._build_plans("cbXRP", 2398, {MID: recs}, {"cbXRP"}, mult, int(T_STAR + 4), **kw)
        if not plans:
            rows.append(f"{name}: не строится (ёмкость исчерпана / нет маршрута)")
            continue
        p = plans[0]
        data = v6.with_gas_floor(p, TIP, base, ETH)
        ts_next = w3.eth.get_block("latest")["timestamp"] + 1
        why = ""
        try:
            w3.eth.call({"from": LANE, "to": V7, "data": data, "gas": p["gas"]}, "latest",
                        {} if not os.environ.get("CALL_TS") else None)
        except Exception as e:
            why = f" [eth_call: {str(e)[:160]}]"
        rpc("evm_setNextBlockTimestamp", [ts_next])   # дедлайн пачки T*+4
        h = w3.eth.send_transaction({"from": LANE, "to": V7, "data": data, "gas": p["gas"],
                                     "maxPriorityFeePerGas": TIP, "maxFeePerGas": TIP + 4 * base})
        rc = w3.eth.wait_for_transaction_receipt(h, timeout=600)
        ev = []
        for lg in rc["logs"]:
            if lg["address"] != V7:
                continue
            d = bytes(lg["data"])
            w = [int.from_bytes(d[i:i + 32], "big") for i in range(0, len(d), 32)]
            if lg["topics"][0] == t_liq:
                ev.append(f"BatchLiquidated items={w[1]} gross=${w[3] / 1e6:,.0f} profit=${w[4] / 1e6:,.2f}")
            elif lg["topics"][0] == t_skip:
                ev.append(f"BatchSkipped reason={w[0]}")
        gas_usd = rc["gasUsed"] * (TIP + base) / 1e18 * ETH
        rows.append(f"{name}: legs={p['legs']} maxSeized={p['max_seized']:,} cap_frac={p['cap_frac']:.2f} "
                    f"лимит={p['gas']:,} → status={rc['status']} gasUsed={rc['gasUsed']:,} (${gas_usd:,.0f}) "
                    + ("; ".join(ev) if ev else ("REVERT" if rc["status"] == 0 else "")) + f" ts=+{ts_next - TS}" + why)
    print(f"== {mode} FRAC={frac}")
    for r in rows:
        print("   " + r)


for mode in os.environ.get("MODES", "old,new").split(","):
    for frac in [float(x) for x in os.environ.get("FRACS", "1.0,0.8,0.6").split(",")]:
        try:
            run(mode, frac)
        except Exception as e:
            print(f"== {mode} FRAC={frac}: {type(e).__name__}: {str(e)[:300]}")
