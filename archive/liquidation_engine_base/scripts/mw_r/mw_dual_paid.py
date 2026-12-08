#!/usr/bin/env python3
"""MW-PAID-D (19.10): платные разлоки на Dual-обёртках после перехода на Dual (блок 50 530 334) —
в каком блоке относительно transmit T и разлока Atlas R платили, тем же ли tx, что метакол, кто."""
import bisect
import gzip
import json

from collections import Counter

from mw_common import CALL_NODES, LOG_NODES, EV, _post_json, anchors_path, get_logs, iter_logs, load_meta, ts_of
meta = load_meta()
M = {m['m']: m for m in meta['markets']}
anchors = {int(k): v for k, v in json.load(gzip.open(anchors_path(), 'rt')).items()}
ab = sorted(anchors)


def px(m, b):
    p = anchors[ab[max(0, bisect.bisect_right(ab, b) - 1)]][m][3]
    return p / 10 ** (36 - M[m]['dec']) if p else 0.0


DUAL_FROM = 50_530_334
W2A = {  # обёртка → Dual-агрегатор
    "0x57da741ad933869cc9ebfb9668288053a0738f3c": ("WETH", "0x05c84a58fe042275b37db038baacd15f410c7bb0"),
    "0xfea70a74d94a6b6f9764db9c4867bbe4678a5da6": ("cbBTC", "0xe5ec87a39445b8d5b751b116802a53c5ae7e9df1"),
    "0xe5c91119dff7e04cd6834a9c9d0a66380edb4af5": ("cbXRP", "0xfa9ebd1fc381c5babb495bb53664ae9b6665e4e4"),
}
AGGS = {a for _, a in W2A.values()}
ANS = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
META = "0x4317ca01"

r5 = {}
try:
    for e in json.load(gzip.open("mw_r5_paid.json.gz", "rt")):
        r5[e.get("x")] = e
except Exception:                                   # noqa: BLE001
    pass

paid = [l for l in iter_logs(names={"PriceUpdatedEarlyAndLiquidated"})
        if l["a"] in W2A and l["b"] >= DUAL_FROM]
tx_ = {}
for line in gzip.open("mw_logs_aggs.jsonl.gz", "rt"):
    l = json.loads(line)
    if l["a"] in AGGS and l["t"][0] == ANS:
        tx_.setdefault(l["a"], []).append(l["b"])
for a in tx_:
    tx_[a].sort()

_bc = {}


def block(b):
    if b not in _bc:
        for n in CALL_NODES * 3:
            try:
                d = _post_json(n, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                                              "params": [hex(b), True]}).encode(), 30)
                if d.get("result"):
                    _bc[b] = d["result"]
                    break
            except Exception:                       # noqa: BLE001
                continue
    return _bc.get(b)


print(f"Dual paid events since {DUAL_FROM}: {len(paid)}")
rows = []
for l in paid:
    sym, agg = W2A[l["a"]]
    P = l["b"]
    lg = get_logs({"fromBlock": hex(P - 60), "toBlock": hex(P), "address": agg, "topics": [ANS]}, LOG_NODES[0])
    T = max((int(x["blockNumber"], 16) for x in lg), default=None)
    d = l["d"][2:]
    w = [d[k:k + 64] for k in range(0, len(d), 64)]
    try:
        bor, rep, mcol, mloan = "0x" + w[0][24:], int(w[1], 16), "0x" + w[2][24:], "0x" + w[3][24:]
        usd = rep * px(mloan, P) if mloan in M else -1
        pair = f"{M.get(mcol, {}).get('sym', mcol[:8])}/{M.get(mloan, {}).get('sym', mloan[:8])}"
    except Exception:                               # noqa: BLE001
        usd, pair, bor = -1, "?", "?"
    print(f"   repay ${usd:,.0f} {pair} borrower={bor[:10]}")
    R = R_idx = None
    same = False
    if T is not None and P - T <= 40:
        for b in range(T, P + 1):
            blk = block(b)
            if not blk:
                continue
            for t in blk["transactions"]:
                inp = (t.get("input") or "").lower()
                if inp.startswith(META) and agg[2:] in inp:
                    R, R_idx = b, int(t["transactionIndex"], 16)
                    same = same or t["hash"].lower() == l["x"].lower()
                    break
            if R is not None:
                break
    pb = block(P)
    ptx = next((t for t in pb["transactions"] if t["hash"].lower() == l["x"].lower()), None) if pb else None
    to = (ptx or {}).get("to", "?")
    prio = int((ptx or {}).get("maxPriorityFeePerGas", "0x0"), 16) / 1e9 if ptx else -1
    rows.append((sym, P, T, R, R_idx, l["ti"], same, to, prio, l["x"]))
    dT = P - T if T is not None else None
    dR = P - R if R is not None else None
    print(f"{sym:5} P={P} P-T={dT} R={'-' if R is None else R - T} P-R={dR} metaIdx={R_idx} paidIdx={l['ti']} "
          f"sameTx={same} to={to[:10]} prio={prio:.4f}gwei ts={ts_of(P)} tx={l['x'][:12]}")

print()
print("by sym:", Counter(r[0] for r in rows))
print("P-T:", Counter((r[1] - r[2]) if r[2] else None for r in rows))
print("R-T:", Counter((r[3] - r[2]) if r[3] else None for r in rows))
print("P-R:", Counter((r[1] - r[3]) if r[3] else None for r in rows))
print("paid in same tx as metacall:", sum(r[6] for r in rows))
print("paid after metacall in R:", sum(1 for r in rows if r[3] == r[1] and not r[6] and r[5] > (r[4] or 0)))
print("payers:", Counter(r[7][:10] for r in rows).most_common(8))
