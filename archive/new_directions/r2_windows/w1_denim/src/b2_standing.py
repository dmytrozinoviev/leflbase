#!/usr/bin/env python3
"""W1 B2 (20.11.2026) — own standing validity-tx backrun on one pool pair. Real money, small.

Pair: WETH/USDC pancake3 0.01% (A) ↔ uniswap3 0.01% (B). Contract B2Arb (b2/src/B2Arb.sol): flash swap on A toward
B's price, repay with B — no inventory; profit stays in the contract.

Four slots (one key each), each a standing conditional tx re-sent on expiry (window ≈ 12 s):
  Aup : sqrtA ≥ thr  AND sqrtB in [lo,hi]  → arb zf=True  (A expensive → sell WETH on A)
  Adn : sqrtA ≤ thr  AND sqrtB in [lo,hi]  → arb zf=False
  Bup : sqrtB ≥ thr  AND sqrtA in [lo,hi]  → arb zf=False (B expensive = A cheap)
  Bdn : sqrtB ≤ thr  AND sqrtA in [lo,hi]  → arb zf=True
thr is chosen so that the in-tick model profit at the guard's worst edge ≥ MIN_MULT × gas cost: a predicate that is
true implies a profitable arb (up to tick crossings), a predicate that never becomes true costs nothing.

Measured: triggers (predicate true after some swap log in a block, computed from Swap logs), our landings (idx vs
trigger, profit, gas), triggers taken by others (who swapped the pair right after), send errors (txpool full …).

usage:
  b2_standing.py deploy  <keys.json> <B2Arb.bin> [--go]
  b2_standing.py run     <keys.json> <out_dir> --contract 0x.. [--hours 36] [--tip-gwei 0.05] [--max-loss-usd 1.5]
  b2_standing.py refund  <keys.json> --contract 0x.. --to 0xOWNER [--go]
"""
import argparse
import json
import math
import os
import sys
import time

import requests
from eth_account import Account
from eth_utils import keccak, to_checksum_address

CHAIN = 8453
SEQ = "https://mainnet-sequencer.base.org"
READ = ["https://base.gateway.tenderly.co", "https://base-rpc.publicnode.com", "https://mainnet.base.org"]
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
A = "0x72ab388e2e2f6facef59e3c3fa2c4e29011c2d38"   # pancake3 WETH/USDC 0.01%
B = "0xb4cb800910b228ed3d0834cf79d697127bbb00e5"   # uniswap3 WETH/USDC 0.01%
FEE = {A: 100e-6, B: 100e-6}
T_SWAP_V3 = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex().removeprefix("0x")
T_SWAP_PCS = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex().removeprefix("0x")
MASK160 = (1 << 160) - 1
Q96 = 2 ** 96
GAS_LIMIT = 1_200_000
GAS_EST = 300_000          # arb gas for the cost model (fork: 0.3–1.3M on big moves, small arbs ≈ 0.3M)
LIFE_BLOCKS = 60           # 12 s < 15 s window
SEL_ARB = keccak(text="arb(address,address,address,address,bool,uint256,uint256,uint256)")[:4]
SEL_WD = keccak(text="withdraw(address,address)")[:4]
SEL_BAL = keccak(text="balanceOf(address)")[:4]

S = requests.Session()


def rpc(method, params, urls=None, timeout=8):
    last = None
    for u in urls or READ:
        try:
            r = S.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout).json()
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"[:200]
            continue
        if "error" in r:
            last = str(r["error"])[:300]
            continue
        return r["result"]
    raise RuntimeError(f"{method}: {last}")


def send_validity(raw, preds):
    try:
        r = S.post(SEQ, json={"jsonrpc": "2.0", "id": 1, "method": "base_sendRawTransactionValidity",
                              "params": [raw, {"validity": preds}]}, timeout=5).json()
    except Exception as e:  # noqa: BLE001
        return False, f"net {type(e).__name__}: {e}"[:200]
    if "error" in r:
        return False, str(r["error"])[:300]
    return True, r.get("result")


def send_plain(raw):
    return rpc("eth_sendRawTransaction", [raw], urls=[SEQ, "https://mainnet.base.org"])


def head():
    return int(rpc("eth_blockNumber", []), 16)


def base_fee():
    return int(rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)


def nonce(a, tag="latest"):
    return int(rpc("eth_getTransactionCount", [a, tag]), 16)


def balance(a):
    return int(rpc("eth_getBalance", [a, "latest"]), 16)


def erc20_bal(tok, who):
    return int(rpc("eth_call", [{"to": tok, "data": "0x" + (SEL_BAL + bytes(12) + bytes.fromhex(who[2:])).hex()}, "latest"]), 16)


def sqrt_of(pool, tag="latest"):
    return int(rpc("eth_getStorageAt", [pool, "0x0", tag]), 16) & MASK160


def liq(pool):
    return int(rpc("eth_call", [{"to": pool, "data": "0x1a686502"}, "latest"]), 16)


def enc_addr(a):
    return bytes(12) + bytes.fromhex(a[2:])


def enc_u(v):
    return int(v).to_bytes(32, "big")


def arb_data(zf, max_in, kppm):
    return SEL_ARB + enc_addr(A) + enc_addr(B) + enc_addr(WETH) + enc_addr(USDC) + enc_u(1 if zf else 0) + \
        enc_u(max_in) + enc_u(kppm) + enc_u(0)


def sign(acct, to, data, gas, tip, n, bf, value=0, mult=4):
    tx = {"chainId": CHAIN, "type": 2, "nonce": n, "to": to, "value": value, "data": data, "gas": gas,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": bf * mult + tip}
    if to is None:
        tx.pop("to")
    else:
        tx["to"] = to_checksum_address(to)
    s = acct.sign_transaction(tx)
    raw = getattr(s, "raw_transaction", None) or s.rawTransaction
    return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")


def wait_receipt(h, sec=40):
    t = time.time() + sec
    while time.time() < t:
        try:
            r = rpc("eth_getTransactionReceipt", [h])
            if r:
                return r
        except RuntimeError:
            pass
        time.sleep(0.5)
    return None


# ── in-tick arb model ────────────────────────────────────────────────────────────────────────────
def arb_profit_usd(s_hi, L_hi, f_hi, s_lo, L_lo, f_lo):
    """Sell token0 (WETH) into the expensive pool (sqrt s_hi), buy it back on the cheap one (s_lo).
    sqrt values are real (not Q96); token0 = wei, token1 = USDC units. Returns best profit in USD."""
    if s_hi <= s_lo:
        return 0.0

    def prof(x):
        in0 = L_hi * (1 / x - 1 / s_hi) / (1 - f_hi)
        t1 = L_hi * (s_hi - x)
        y = s_lo + t1 * (1 - f_lo) / L_lo
        out0 = L_lo * (1 / s_lo - 1 / y)
        return out0 - in0

    lo, hi = s_lo, s_hi
    for _ in range(80):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if prof(m1) < prof(m2):
            lo = m1
        else:
            hi = m2
    p0 = prof((lo + hi) / 2)
    usd_per_wei = (s_lo ** 2) / 1e6
    return max(0.0, p0 * usd_per_wei)


def find_threshold(s_other_edge, L_trig, f_trig, L_other, f_other, up, min_usd):
    """Smallest move of the trigger pool past the other's edge so the model profit ≥ min_usd."""
    lo, hi = 0.0, 0.02
    for _ in range(60):
        e = (lo + hi) / 2
        if up:
            p = arb_profit_usd(s_other_edge * (1 + e), L_trig, f_trig, s_other_edge, L_other, f_other)
        else:
            p = arb_profit_usd(s_other_edge, L_other, f_other, s_other_edge * (1 - e), L_trig, f_trig)
        if p >= min_usd:
            hi = e
        else:
            lo = e
    return hi


SLOTS = [  # name, trigger pool, up?, zf on A
    ("Aup", A, True, True),
    ("Adn", A, False, False),
    ("Bup", B, True, False),
    ("Bdn", B, False, True),
]


def pred_storage(pool, op, v):
    return {"type": "storage", "params": {"address": pool, "slot": "0x" + "00" * 32, "op": op, "value": hex(int(v)),
                                          "mask": hex(MASK160)}}


def build(slot, sA, sB, LA, LB, min_usd, guard_ppm):
    name, trig, up, zf = slot
    other = B if trig == A else A
    s_trig, s_oth = (sA, sB) if trig == A else (sB, sA)
    L_trig, L_oth = (LA, LB) if trig == A else (LB, LA)
    lo_o = int(s_oth * (1 - guard_ppm / 1e6))
    hi_o = int(s_oth * (1 + guard_ppm / 1e6))
    edge = hi_o if up else lo_o
    e = find_threshold(edge / Q96, L_trig, FEE[trig], L_oth, FEE[other], up, min_usd)
    thr = int(edge * (1 + e)) if up else int(edge * (1 - e))
    preds = [pred_storage(trig, ">=" if up else "<=", thr),
             pred_storage(other, ">=", lo_o), pred_storage(other, "<=", hi_o)]
    return {"thr": thr, "lo_o": lo_o, "hi_o": hi_o, "e_ppm": round(e * 1e6, 1), "dist_ppm":
            round(abs(thr - s_trig) / s_trig * 1e6, 1)}, preds


def is_true(slot, st, sA, sB):
    name, trig, up, zf = slot
    s_t, s_o = (sA, sB) if trig == A else (sB, sA)
    ok_t = s_t >= st["thr"] if up else s_t <= st["thr"]
    return ok_t and st["lo_o"] <= s_o <= st["hi_o"]


# ── modes ────────────────────────────────────────────────────────────────────────────────────────
def load_keys(p):
    k = json.load(open(p))
    return [Account.from_key(x) for x in k["keys"]]


def deploy(args):
    keys = load_keys(args.keys)
    dep = keys[0]
    code = bytes.fromhex(open(args.bin).read().strip().removeprefix("0x"))
    callers = [k.address for k in keys[1:]]
    ctor = enc_u(32) + enc_u(len(callers)) + b"".join(enc_addr(c.lower()) for c in callers)
    data = code + ctor
    bf = base_fee()
    est = int(rpc("eth_estimateGas", [{"from": dep.address, "data": "0x" + data.hex()}]), 16)
    gas = int(est * 1.2)
    tip = int(0.01e9)
    cost = gas * (bf + tip) / 1e18
    print(f"deploy B2Arb from {dep.address}: gas est {est}, limit {gas}, base {bf / 1e9:.4f} gwei, tip 0.01 gwei → ≤ {cost:.8f} ETH; "
          f"balance {balance(dep.address) / 1e18:.6f}; callers {callers}")
    if not args.go:
        return
    n = nonce(dep.address)
    raw, h = sign(dep, None, data, gas, tip, n, bf, mult=3)
    send_plain(raw)
    r = wait_receipt(h)
    print("receipt", r and r["status"], r and r.get("contractAddress"), h)


L1_FEE_MARGIN = 10 ** 11    # OP-stack txpool adds the L1 data fee to the balance check (21.11: short by 1.5e9 wei)


def refund(args):
    keys = load_keys(args.keys)
    to = args.to
    bf = base_fee()
    tip = int(0.005e9)
    plan = []
    if args.contract:
        for tok in (WETH, USDC):
            b = erc20_bal(tok, args.contract)
            plan.append(("withdraw", tok, b))
    for k in keys:
        plan.append(("eth", k.address, balance(k.address)))
    for p in plan:
        print("plan", p)
    if not args.go:
        return
    dep = keys[0]
    for kind, x, v in plan:
        if kind == "withdraw" and v > 0:
            n = nonce(dep.address)
            raw, h = sign(dep, args.contract, SEL_WD + enc_addr(x) + enc_addr(to.lower()), 80_000, tip, n, bf, mult=3)
            send_plain(raw)
            print("withdraw", x, v, h, (wait_receipt(h) or {}).get("status"))
    gas = 40_000            # owner is an EIP-7702 account: plain 21k transfer reverts
    for k in keys:
        b = balance(k.address)
        fee = gas * (bf * 3 + tip)
        if b <= fee * 2:
            print("skip dust", k.address, b)
            continue
        val = b - fee - L1_FEE_MARGIN   # unused maxFee + L1 margin stay as dust (base×3 headroom)
        raw, h = sign(k, to, b"", gas, tip, nonce(k.address), bf, value=val, mult=3)
        send_plain(raw)
        r = wait_receipt(h)
        print("eth back", k.address, val / 1e18, h, (r or {}).get("status"))


def run(args):
    keys = load_keys(args.keys)
    os.makedirs(args.out, exist_ok=True)
    ev = open(os.path.join(args.out, "events.jsonl"), "a")
    hb = open(os.path.join(args.out, "heartbeat.log"), "a")

    def emit(d):
        d["t"] = round(time.time(), 2)
        ev.write(json.dumps(d) + "\n")
        ev.flush()

    def log(s, out=True):
        line = time.strftime("%Y-%m-%d %H:%M:%S ", time.gmtime()) + s
        hb.write(line + "\n")
        hb.flush()
        if out:                       # stdout = report.txt → head goes to TG: start / END only
            print(line, flush=True)

    C = args.contract.lower()
    tip = int(args.tip_gwei * 1e9)
    t_end = time.time() + args.hours * 3600
    st = {s[0]: {"key": keys[i], "n": None, "h": None, "max_b": 0, "live": None, "sent": 0} for i, s in enumerate(SLOTS)}
    stats = {"sent": 0, "send_err": {}, "landed": 0, "landed_ok": 0, "reverted": 0, "triggers": 0,
             "trig_ours": 0, "trig_other": 0, "trig_none": 0, "gas_eth": 0.0, "profit_usd": 0.0}
    eth_usd = (sqrt_of(A) / Q96) ** 2 * 1e12
    bal0 = {t: erc20_bal(t, C) for t in (WETH, USDC)}
    last_b = head()
    sA, sB = sqrt_of(A), sqrt_of(B)
    LA, LB = liq(A), liq(B)
    t_hb = time.time()
    t_liq = time.time()
    ours = {}                     # tx hash → slot name
    log(f"B2 start: contract {C}, tip {args.tip_gwei} gwei, keys {[k.address for k in keys]}, eth ${eth_usd:.0f}")
    stop_file = os.path.join(args.out, "STOP")
    while time.time() < t_end and not os.path.exists(stop_file):
        try:
            hb_now = head()
        except RuntimeError:
            time.sleep(1)
            continue
        if hb_now > last_b:
            # ── logs of A,B for new blocks: triggers and landings ──
            try:
                logs = rpc("eth_getLogs", [{"fromBlock": hex(last_b + 1), "toBlock": hex(hb_now), "address": [A, B],
                                            "topics": [[T_SWAP_V3, T_SWAP_PCS]]}])
            except RuntimeError as e:
                log(f"getLogs err {e}")
                time.sleep(0.5)
                continue
            logs.sort(key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16)))
            fired = {}            # (block, slot) → first log index where predicate became true
            for lg in logs:
                b = int(lg["blockNumber"], 16)
                sp = int(lg["data"][2 + 64 * 2: 2 + 64 * 3], 16)
                if lg["address"].lower() == A:
                    sA = sp
                else:
                    sB = sp
                h = lg["transactionHash"].lower()
                if h in ours:
                    continue
                for s in SLOTS:
                    live = st[s[0]]["live"]
                    if live and live["b0"] <= b <= live["max_b"] and (b, s[0]) not in fired and is_true(s, live, sA, sB):
                        fired[(b, s[0])] = {"trig_tx": h, "trig_idx": int(lg["transactionIndex"], 16), "pool": lg["address"]}
            by_block = {}
            for lg in logs:
                by_block.setdefault(int(lg["blockNumber"], 16), []).append(lg)
            for (b, name), info in fired.items():
                stats["triggers"] += 1
                bl = by_block.get(b, [])
                after = [x for x in bl if int(x["transactionIndex"], 16) > info["trig_idx"]]
                mine = [x for x in after if x["transactionHash"].lower() in ours]
                other = [x for x in after if x["transactionHash"].lower() not in ours]
                who = None
                if mine:
                    stats["trig_ours"] += 1
                elif other:
                    stats["trig_other"] += 1
                    try:
                        tx = rpc("eth_getTransactionByHash", [other[0]["transactionHash"]])
                        base = int(rpc("eth_getBlockByNumber", [hex(b), False])["baseFeePerGas"], 16)
                        mp = tx.get("maxPriorityFeePerGas")
                        tp = min(int(mp, 16), int(tx["maxFeePerGas"], 16) - base) if mp else int(tx["gasPrice"], 16) - base
                        who = {"from": tx["from"], "to": tx["to"], "idx": int(tx["transactionIndex"], 16),
                               "tip_gwei": tp / 1e9, "h": tx["hash"]}
                    except RuntimeError:
                        who = {"h": other[0]["transactionHash"]}
                else:
                    stats["trig_none"] += 1
                emit({"ev": "trigger", "b": b, "slot": name, **info, "ours": bool(mine), "other": who,
                      "live": {k: st[name]["live"][k] for k in ("e_ppm", "dist_ppm", "tip")}})
            # our landings
            for lg in logs:
                h = lg["transactionHash"].lower()
                if h in ours and ours[h] is not None:
                    name = ours[h]
                    ours[h] = None
                    rc = wait_receipt(h, 10) or {}
                    gas_eth = int(rc.get("gasUsed", "0x0"), 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) / 1e18
                    stats["landed"] += 1
                    stats["gas_eth"] += gas_eth
                    nb = {t: erc20_bal(t, C) for t in (WETH, USDC)}
                    p_usd = (nb[WETH] - bal0[WETH]) / 1e18 * eth_usd + (nb[USDC] - bal0[USDC]) / 1e6
                    stats["profit_usd"] = p_usd
                    stats["landed_ok"] += rc.get("status") == "0x1"
                    emit({"ev": "landed", "slot": name, "h": h, "b": int(lg["blockNumber"], 16),
                          "idx": int(lg["transactionIndex"], 16), "status": rc.get("status"),
                          "gas": int(rc.get("gasUsed", "0x0"), 16), "gas_eth": gas_eth, "profit_total_usd": p_usd})
                    st[name]["max_b"] = 0          # force resend with next nonce
                    st[name]["n"] = None
            # reverted landings produce no Swap logs → caught by nonce check on expiry below
            last_b = hb_now
        net = stats["profit_usd"] - stats["gas_eth"] * eth_usd
        if net < -args.max_loss_usd:
            log(f"STOP: net {net:.3f} < -{args.max_loss_usd}")
            break
        # ── (re)send expired slots ──
        if time.time() - t_liq > 30:
            try:
                LA, LB = liq(A), liq(B)
                eth_usd = (sA / Q96) ** 2 * 1e12
            except RuntimeError:
                pass
            t_liq = time.time()
        bf = None
        for s in SLOTS:
            x = st[s[0]]
            if hb_now <= x["max_b"]:
                continue
            k = x["key"]
            try:
                n_chain = nonce(k.address)
                if x["n"] is not None and n_chain > x["n"]:
                    # landed without our noticing via logs (e.g. revert)
                    rc = wait_receipt(x["h"], 5) if x["h"] else None
                    if rc and rc.get("status") != "0x1":
                        stats["reverted"] += 1
                        g = int(rc["gasUsed"], 16) * int(rc["effectiveGasPrice"], 16) / 1e18
                        stats["gas_eth"] += g
                        emit({"ev": "reverted", "slot": s[0], "h": x["h"], "gas_eth": g})
                        ours.pop(x["h"], None)
                x["n"] = n_chain
                if bf is None:
                    bf = base_fee()
                    sA_now, sB_now = sqrt_of(A), sqrt_of(B)
                gas_usd = GAS_EST * (bf + tip) / 1e18 * eth_usd
                min_usd = max(args.min_usd, gas_usd * args.min_mult)
                live, preds = build(s, sA_now, sB_now, LA, LB, min_usd, args.guard_ppm)
                max_b = hb_now + LIFE_BLOCKS
                preds.append({"type": "block_number", "params": {"op": "<=", "value": hex(max_b)}})
                zf = s[3]
                data = arb_data(zf, int(20e18) if zf else int(30_000e6), 1_000_100 if zf else 999_900)
                raw, h = sign(k, C, data, GAS_LIMIT, tip, n_chain, bf)
                ok, res = send_validity(raw, preds)
            except RuntimeError as e:
                log(f"slot {s[0]} err {e}")
                continue
            if ok:
                stats["sent"] += 1
                x.update(h=h.lower(), max_b=max_b, live={**live, "b0": hb_now, "max_b": max_b, "tip": args.tip_gwei,
                                                          "min_usd": round(min_usd, 4)})
                ours[h.lower()] = s[0]
            else:
                key = res[:60]
                stats["send_err"][key] = stats["send_err"].get(key, 0) + 1
                emit({"ev": "send_err", "slot": s[0], "err": res})
                x["max_b"] = hb_now + 5   # back off 1 s
        if time.time() - t_hb > 600:
            t_hb = time.time()
            lv = {k: (v["live"] or {}).get("dist_ppm") for k, v in st.items()}
            log(f"block {hb_now} stats {stats} net ${net:.3f} dist_ppm {lv} min_usd "
                f"{(st['Aup']['live'] or {}).get('min_usd')}", out=False)
        time.sleep(0.25)
    log(f"END block {last_b} stats {stats}")
    # wait for live standing txs to expire before anyone reuses the nonces (refund)
    while head() <= max((v["max_b"] for v in st.values()), default=0):
        time.sleep(1)
    log("all standing txs expired")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode")
    ap.add_argument("keys")
    ap.add_argument("path", nargs="?")
    ap.add_argument("--contract")
    ap.add_argument("--to")
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--hours", type=float, default=36)
    ap.add_argument("--tip-gwei", type=float, default=0.05)
    ap.add_argument("--max-loss-usd", type=float, default=1.5)
    ap.add_argument("--min-usd", type=float, default=0.02)
    ap.add_argument("--min-mult", type=float, default=1.5)
    ap.add_argument("--guard-ppm", type=float, default=50)
    a = ap.parse_args()
    if a.mode == "deploy":
        a.bin = a.path
        deploy(a)
    elif a.mode == "refund":
        refund(a)
    elif a.mode == "run":
        a.out = a.path
        run(a)
    else:
        sys.exit("mode?")


if __name__ == "__main__":
    main()
