"""SS (ревью пролива 10.11): форк cbXRP 2459 (блок разлока 55672832, Atlas взял 1 из 30) — безубыточные одиночки за VTS2.
План одиночек — кодом движка (safe_build) по пулам ДО блока (как на проде: план при transmit). Затем tx блока
повторяются по порядку; в контрольных точках для каждой одиночки: (1) истинны ли условия секвенсера (чтение хранилища
с маской — так их проверяет секвенсер прямо перед tx), (2) что дала бы сама tx (реальный V7, полоса V6 — impersonate):
взяли/профит, пусто или откат. Цель: «условия истинны ⇒ tx в плюсе после газа».
usage (cwd liquidation_engine_base; прокси scripts/fork_2398/rr_proxy.py на 8599; anvil на 8547 у блока 55672831):
  PYTHONPATH=. venv/bin/python -u scripts/fork_2459/safe_fork.py"""
import copy
import json
import os
import time

for k, v in {"MORPHO_V5_TICK_MODEL": "on", "MORPHO_V5_MAX_POOL_MOVE": "0.08", "MORPHO_V5_TICK_WINDOW": "0.12",
             "MORPHO_V5_LEG_GAS_RACE": "on", "MORPHO_V6_CONTRACT_CAPPED": "1", "V6_GAS_LIMIT_SCALE": "0.8",
             "V6_SEIZED_CAP_FRAC": "0.5", "MORPHO_V5_POOLS_EXTRA_LIVE": "1", "V6_VT_SAFE_SINGLES": "1",
             "V6_VT_SAFE_MAX": os.environ.get("SAFE_MAX", "12")}.items():
    os.environ[k] = v

from web3 import Web3

import config
from cache import price_cache
from services import v5_pool_state as ps
from workers import v6_batch as v6

D = os.path.dirname(os.path.abspath(__file__))
D98 = os.path.join(os.path.dirname(D), "fork_2398")
FORK = "http://127.0.0.1:8547"
UP = "http://127.0.0.1:8599"
BLK = 55672832
MORPHO = Web3.to_checksum_address("0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb")
MID = "0xd4a903dc6d949519060c7707f9604fdc9772c046e05c2e3a8fce0bd7196e4109"
LANE = Web3.to_checksum_address("0x1cD78507094eD8F16221d82F3C039641f3BB9E9E")
V7 = Web3.to_checksum_address("0xB94a2a588F024eE28c4D49FA2aBc79f09C2b4E44")
T_STAR = 1794324971.0
ETH = 2017.0
CHECK = [int(x) for x in os.environ.get("CHECK", "6,12,23,37").split(",")]   # после tx с этим idx

w3 = Web3(Web3.HTTPProvider(FORK, request_kwargs={"timeout": 900}))
up = Web3(Web3.HTTPProvider(UP, request_kwargs={"timeout": 120}))
PN = Web3(Web3.HTTPProvider("https://base-rpc.publicnode.com", request_kwargs={"timeout": 60}))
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


# ── блок разлока: tx по порядку (raw), метка времени ──
blk = up.eth.get_block(BLK, full_transactions=True)
TS = blk["timestamp"]
txs = []
for t in blk["transactions"]:
    if t.get("type") in (126, "0x7e"):
        continue                                   # депозит L1 — не повторяется
    raw = None
    for _ in range(10):                            # метод есть не у всех узлов прокси — publicnode напрямую
        r = PN.provider.make_request("eth_getRawTransactionByBlockNumberAndIndex", [hex(BLK), hex(t["transactionIndex"])])
        raw = r.get("result")
        if raw:
            break
        time.sleep(1)
    txs.append((t["transactionIndex"], raw, t["from"], t.get("maxPriorityFeePerGas") or t.get("gasPrice")))
print(f"блок {BLK}: ts {TS}, tx к повтору {len(txs)} (idx {txs[0][0]}…{txs[-1][0]})")

# ── книга и пулы S0 (до блока) ──
bor = json.load(open(os.path.join(D, "borrowers_2459.json")))
p_old = w3.eth.contract(orc, abi=PAB).functions.price().call()
_tsa, _tss, tba, tbs, _lu, _fee = m.functions.market(MID).call()
cands = []
for b, prize, _idx, _frm in bor:
    b = Web3.to_checksum_address(b)
    _s, bsh, cr = m.functions.position(MID, b).call()
    rec = {"market_id": MID, "market_params": mp, "collateral_symbol": "cbXRP", "debt_symbol": "USDC", "loan_decimals": 6,
           "borrow_raw": bsh * tba // tbs if tbs else 0, "collateral_raw": cr, "borrow_shares": bsh, "oracle_price": p_old}
    cands.append((b, rec, None, None, float(prize)))
_ta = config.token_address
_pt = json.load(open(os.path.join(D98, "prod_tokens.json")))
config.token_address = lambda sym: _pt.get(sym) or _ta(sym)
ps.V5_POOLS[:] = json.load(open(os.path.join(D98, "pools_xrp.json")))
v6._POOL_META.clear()
ps._w3 = w3
_mc = w3.eth.contract(address=ps._MULTICALL3, abi=ps._AGG3_ABI)


def _agg(c):
    out = []
    for i in range(0, len(c), 60):
        out += _mc.functions.aggregate3(c[i:i + 60]).call({"gas": 30_000_000})
    return out


import pickle
CACHE = os.environ.get("S0_CACHE", "")
t0 = time.time()
if CACHE and os.path.exists(CACHE):
    state0, ticks0 = pickle.load(open(CACHE, "rb"))
else:
    state0 = ps.parse_results(_agg(ps._calls()), time.time())
    ticks0 = ps.read_ticks(_agg, {k: dict(v) for k, v in state0.items()}, time.time(), None)
    if CACHE:
        pickle.dump((state0, ticks0), open(CACHE, "wb"))
print(f"S0: пулов {len(state0)}, тиков {len(ticks0)} за {time.time() - t0:.0f} с; oracle {p_old}")
SNAP_START = rpc("evm_snapshot", [])


def fresh():
    ps._state.clear()
    ps._state.update(copy.deepcopy(state0))
    ps._ticks.clear()
    ps._ticks.update(copy.deepcopy(ticks0))
    now = time.time()
    for k in ps._state:
        ps._state[k]["ts"] = now
    for k in ps._ticks:
        if isinstance(ps._ticks[k], dict) and "ts" in ps._ticks[k]:
            ps._ticks[k]["ts"] = now


# цена раунда: transmit (idx до разлока) уже в блоке? — mult по оракулу после tx Atlas (idx 2)
snap0 = rpc("evm_snapshot", [])
for idx, raw, _f, _tip in txs:
    if idx > 2:
        break
    rpc("evm_setNextBlockTimestamp", [TS])
    w3.eth.wait_for_transaction_receipt(rpc("eth_sendRawTransaction", [raw]), timeout=900)
p_new = w3.eth.contract(orc, abi=PAB).functions.price().call()
rpc("evm_revert", [snap0])
mult = p_new / p_old
print(f"oracle до {p_old} → после разлока {p_new} (mult {mult:.6f})")

# ── план: VTS2 (как движок) и одиночки за ней ──
fresh()
base = int(up.eth.get_block(BLK)["baseFeePerGas"])
price_cache.get_price = lambda s: ETH if s in ("WETH", "ETH") else 1.0
v6._base_wei = lambda: base
deadline = int(T_STAR + 4)
st = {"asset": "cbXRP", "round": 2459, "cands": cands, "vt_build": ({"cbXRP"}, mult, deadline)}
same, tgt, prize_s = v6.vts2_pick(cands)
vp = v6._build_plans("cbXRP", 2459, v6.select(same, 0, len(same)), {"cbXRP"}, mult, deadline, cap_used={})
have = set(vp[0]["borrowers"]) if vp else {c[0] for c in same}
atlas_pred = v6.vts2_predicate(MID, tgt[0], int(tgt[1]["borrow_shares"]))
print(f"VTS2: цели {[b[:10] for b in have]}, условие на {tgt[0][:10]} (${tgt[4]:,.0f})")
fresh()
singles = v6.safe_build(st, have, atlas_pred)
print(f"одиночек построено {len(singles)}: " + ", ".join(
    f"{p['borrowers'][0][:10]} ${p['prize']:,.0f} tip {p['safe_tip_gwei']:.1f} f={p['safe_f']:.4f} "
    f"ноги {p['legs']} лимит {p['gas']:,} условий {len(p['extra_preds'])}" for p in singles))
print("  (f= — допуск сдвига цены пулов залога против нас)")


def pool_moves(p):
    """фактический сдвиг цены каждого пула условия против нас (доля) — для диагностики"""
    out = []
    for pr in p["extra_preds"][2:]:
        q = pr["params"]
        cur = int(rpc("eth_getStorageAt", [q["address"], q["slot"], "latest"]), 16) & int(q["mask"], 16)
        s0 = int(state0[q["address"].lower()]["sqrtP"])
        r = (cur / s0) ** 2
        mv = (1 - r) if q["op"] == ">=" else (1 - 1 / r)
        thr = int(q["value"], 16)
        lim = (1 - (thr / s0) ** 2) if q["op"] == ">=" else (1 - (s0 / thr) ** 2)
        out.append(f"{q['address'][:8]} {mv:+.3%}/≤{lim:.3%}")
    return " ".join(out)


def pred_ok(pr) -> bool:
    q = pr["params"]
    if pr["type"] != "storage":
        return True
    v = int(rpc("eth_getStorageAt", [q["address"], q["slot"], "latest"]), 16)
    if "mask" in q:
        v &= int(q["mask"], 16)
    x = int(q["value"], 16)
    return {">=": v >= x, "<=": v <= x, ">": v > x, "<": v < x, "=": v == x, "!=": v != x}[q["op"]]


T_LIQ = Web3.keccak(text=v6._T_LIQ)
T_SKIP = Web3.keccak(text=v6._T_SKIP)
rpc("anvil_impersonateAccount", [LANE])
rpc("anvil_setBalance", [LANE, hex(10 ** 18)])


def try_single(p):
    tip = int(float(p["safe_tip_gwei"]) * 1e9)
    data = v6.with_gas_floor(p, tip, base, ETH)
    s = rpc("evm_snapshot", [])
    try:
        rpc("evm_setNextBlockTimestamp", [TS])
        h = w3.eth.send_transaction({"from": LANE, "to": V7, "data": data, "gas": p["gas"],
                                     "maxPriorityFeePerGas": tip, "maxFeePerGas": tip + 4 * base})
        rc = w3.eth.wait_for_transaction_receipt(h, timeout=900)
    finally:
        rpc("evm_revert", [s])
    gas_usd = rc["gasUsed"] * (tip + base) / 1e18 * ETH
    prof, items, skip = 0.0, 0, None
    for lg in rc["logs"]:
        if lg["address"] != V7:
            continue
        d = bytes(lg["data"])
        w = [int.from_bytes(d[i:i + 32], "big") for i in range(0, len(d), 32)]
        if lg["topics"][0] == T_LIQ:
            items, prof = w[1], w[4] / 1e6
        elif lg["topics"][0] == T_SKIP:
            skip = w[0]
    out = "взяли" if items else ("ОТКАТ" if rc["status"] == 0 else f"пусто(skip {skip})")
    return out, prof, gas_usd, rc["gasUsed"]



if os.environ.get("REAL"):
    # реальное место: после всех tx блока со ставкой выше нашей, не раньше нашей VTS2 (idx 6, порядок nonce)
    tips = {idx: int(tip or 0) for idx, _r, _f, tip in txs}
    took = {Web3.to_checksum_address(b): (i, f) for b, _pz, i, f in bor}
    plan = []
    for p in singles:
        t = int(float(p["safe_tip_gwei"]) * 1e9)
        pos = max([6] + [i for i, tp in tips.items() if i > 2 and tp > t])
        plan.append((pos, p))
    print("места: " + ", ".join(f"{p['borrowers'][0][:10]} {float(p['safe_tip_gwei']):.1f}gw → после idx {pos} "
                                f"(цель взял idx {took[p['borrowers'][0]][0]} по {tips.get(took[p['borrowers'][0]][0], 0) / 1e9:.1f}gw)"
                                for pos, p in plan))
    res = []
    for idx, raw, frm, tip in txs:
        rpc("evm_setNextBlockTimestamp", [TS])
        h = rpc("eth_sendRawTransaction", [raw])
        w3.eth.wait_for_transaction_receipt(h, timeout=900)
        for pos, p in plan:
            if pos != idx:
                continue
            ok = all(pred_ok(pr) for pr in p["extra_preds"])
            bad = [i for i, pr in enumerate(p["extra_preds"]) if not pred_ok(pr)]
            if not ok:
                res.append((p, "не включена", 0.0, 0.0, bad))
                continue
            tip_w = int(float(p["safe_tip_gwei"]) * 1e9)
            rpc("evm_setNextBlockTimestamp", [TS])
            hh = w3.eth.send_transaction({"from": LANE, "to": V7, "data": v6.with_gas_floor(p, tip_w, base, ETH),
                                          "gas": p["gas"], "maxPriorityFeePerGas": tip_w,
                                          "maxFeePerGas": tip_w + 4 * base})
            rc = w3.eth.wait_for_transaction_receipt(hh, timeout=900)
            prof, items = 0.0, 0
            for lg in rc["logs"]:
                if lg["address"] == V7 and lg["topics"][0] == T_LIQ:
                    d = bytes(lg["data"])
                    items, prof = int.from_bytes(d[32:64], "big"), int.from_bytes(d[128:160], "big") / 1e6
            gas_usd = rc["gasUsed"] * (tip_w + base) / 1e18 * ETH
            res.append((p, "взяли" if items else ("ОТКАТ" if rc["status"] == 0 else "пусто"), prof, gas_usd, []))
    tot = 0.0
    for p, what, prof, gas_usd, bad in res:
        tot += prof - gas_usd
        print(f"   {p['borrowers'][0][:10]} ${p['prize']:>6,.0f} {float(p['safe_tip_gwei']):6.1f}gw: {what} {bad if bad else ''}"
              f" профит ${prof:,.2f} газ ${gas_usd:,.2f} нетто ${prof - gas_usd:,.2f}")
    print(f"ИТОГ REAL: нетто ${tot:,.2f}; минусов {sum(1 for r in res if r[2] - r[3] < 0)}")
    rpc("evm_revert", [SNAP_START])
    raise SystemExit(0)

rows = []
done = -1
for idx, raw, frm, tip in txs:
    rpc("evm_setNextBlockTimestamp", [TS])
    rc = w3.eth.wait_for_transaction_receipt(rpc("eth_sendRawTransaction", [raw]), timeout=900)
    done = idx
    if idx not in CHECK:
        continue
    print(f"\n== после idx {idx} (tx от {frm[:10]}, tip {int(tip) / 1e9:.1f} gwei, status {rc['status']})")
    for p in singles:
        verdict = all(pred_ok(pr) for pr in p["extra_preds"])
        which = [i for i, pr in enumerate(p["extra_preds"]) if not pred_ok(pr)]
        out, prof, gas_usd, gu = try_single(p)
        net = prof - gas_usd
        flag = ("✅" if (verdict and net > 0) or (not verdict and net <= 0)
                else ("⚠️ упустили бы" if not verdict else "❌ УСЛОВИЕ ИСТИННО, А МИНУС"))
        print(f"   [{pool_moves(p)}]")
        print(f"   {p['borrowers'][0][:10]} ${p['prize']:>6,.0f}: условия {'ИСТИННЫ' if verdict else f'ложны {which}'} | "
              f"tx: {out} профит ${prof:,.2f} газ ${gas_usd:,.2f} ({gu:,}) нетто ${net:,.2f}  {flag}")
        rows.append((idx, p["borrowers"][0], verdict, out, prof, gas_usd, net))
ok_bad = [r for r in rows if r[2] and r[6] <= 0]
miss = [r for r in rows if not r[2] and r[6] > 0]
print(f"\nИТОГ: проверок {len(rows)}; условие истинно и минус — {len(ok_bad)}; условие ложно, а был бы плюс — {len(miss)}; "
      f"истинно и плюс — {sum(1 for r in rows if r[2] and r[6] > 0)} (нетто ${sum(r[6] for r in rows if r[2]):,.2f})")
rpc("evm_revert", [SNAP_START])
