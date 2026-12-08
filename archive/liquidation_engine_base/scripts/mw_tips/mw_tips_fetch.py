"""Moonwell Base: все LiquidateBorrow за DAYS суток — чаевые победителя, позиция, проигравшие реверты в блоке, премия.
python3 -I mw_tips_fetch.py DAYS OUT.json"""
import json, sys, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
LOGS = "https://base-rpc.publicnode.com"
RPCS = ["https://base-rpc.publicnode.com", "https://base.gateway.tenderly.co", "https://base.drpc.org"]
COMP = "0xfBb21d0380beE3312B33c4353c8936a0F13EF26C"
T_LIQ = "0x298637f684da70674f26509b10f07ec2fbc77a335ab1e7d6215a4b2484d8bb52"
_i = [0]
def rpc(m, p, url=None, tries=12):
    for k in range(tries):
        u = url or RPCS[(_i[0] + k) % len(RPCS)]
        _i[0] += 1
        try:
            r = urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                       {"Content-Type": "application/json", "User-Agent": "curl/8.5.0"})
            j = json.load(urllib.request.urlopen(r, timeout=40))
            if "result" in j and j["result"] is not None:
                return j["result"]
        except Exception:
            pass
        time.sleep(0.4 * (k + 1))
    raise RuntimeError(f"{m} {str(p)[:80]}")
def call(to, data, tag="latest"):
    return rpc("eth_call", [{"to": to, "data": data}, tag])
def words(h):
    h = h[2:]; return [int(h[i:i+64], 16) for i in range(0, len(h), 64)]
days = float(sys.argv[1]); out = sys.argv[2]
r = call(COMP, "0xb0772d0b")[2:]
n = int(r[64:128], 16); MK = ["0x" + r[128+64*i+24:128+64*i+64] for i in range(n)]
oracle = "0x" + call(COMP, "0x7dc0d1d0")[-40:]
mk = {}
for m in MK:
    try:
        und = "0x" + call(m, "0x6f307dc3")[-40:]
    except Exception:
        und = None
    dec = int(call(und, "0x313ce567"), 16) if und else 18
    sym = bytes.fromhex(call(und, "0x95d89b41")[2:][128:]).rstrip(b"\0").decode(errors="ignore") if und else "?"
    price = int(call(oracle, "0xfc57d4df" + m[2:].rjust(64, "0")), 16)       # getUnderlyingPrice: 1e36/10^dec
    er = int(call(m, "0x182df0f5"), 16)                                      # exchangeRateStored
    mk[m.lower()] = {"und": und, "dec": dec, "sym": sym, "price": price, "er": er}
eth_usd = next(v["price"] / 1e18 for v in mk.values() if v["und"] and v["und"].lower() == "0x4200000000000000000000000000000000000006")
print("markets", n, "ETH", round(eth_usd, 1), file=sys.stderr)
head = int(rpc("eth_blockNumber", []), 16)
start = head - int(days * 86400 / 0.2)
def get_logs(a, z):
    """publicnode: ≤10 адресов в фильтре (21 → 403) — группами по 7."""
    return [l for i in range(0, len(MK), 7) for l in _get_logs(a, z, MK[i:i + 7])]


def _get_logs(a, z, addrs):
    """publicnode — до 50k блоков; отказ → делим пополам; ≤10k — ещё drpc; ≤1000 — Tenderly."""
    flt = {"fromBlock": hex(a), "toBlock": hex(z), "address": addrs, "topics": [T_LIQ]}
    urls = [LOGS] + (["https://base.drpc.org"] if z - a < 10000 else []) + \
           (["https://base.gateway.tenderly.co"] if z - a < 1000 else [])
    for u in urls:
        try:
            return rpc("eth_getLogs", [flt], url=u, tries=3)
        except RuntimeError:
            continue
    if z - a < 500:
        raise RuntimeError(f"getLogs {a}-{z}")
    mid = (a + z) // 2
    return _get_logs(a, mid, addrs) + _get_logs(mid + 1, z, addrs)
logs, b, step = [], start, 20000
while b <= head:
    e = min(head, b + step - 1)
    logs += get_logs(b, e)
    b = e + 1; time.sleep(0.3)
    if (b - start) // step % 20 == 0:
        print("logs progress", b - start, "/", head - start, len(logs), file=sys.stderr, flush=True)
print("liquidations", len(logs), "blocks", start, head, file=sys.stderr)
bots = set()
txs = {}
def tx_info(h):
    t = rpc("eth_getTransactionByHash", [h]); rc = rpc("eth_getTransactionReceipt", [h])
    return h, t, rc
with ThreadPoolExecutor(4) as ex:
    for h, t, rc in ex.map(tx_info, sorted({l["transactionHash"] for l in logs})):
        txs[h] = (t, rc)
        if t.get("to"): bots.add(t["to"].lower())
blocks = sorted({int(l["blockNumber"], 16) for l in logs})
binfo = {}
def blk(bn):
    hd = rpc("eth_getBlockByNumber", [hex(bn), True])
    rcs = rpc("eth_getBlockReceipts", [hex(bn)])
    st = {x["transactionHash"]: x for x in rcs}
    base = int(hd["baseFeePerGas"], 16)
    lost = []
    for t in hd["transactions"]:
        to = (t.get("to") or "").lower()
        x = st.get(t["hash"])
        if to in bots and x and x["status"] == "0x0":
            egp = int(x["effectiveGasPrice"], 16)
            lost.append({"idx": int(t["transactionIndex"], 16), "from": t["from"], "to": to,
                         "prio_gwei": (egp - base) / 1e9, "gas": int(x["gasUsed"], 16), "sel": t["input"][:10]})
    return bn, {"ts": int(hd["timestamp"], 16), "base": base, "ntx": len(hd["transactions"]), "lost": lost}
with ThreadPoolExecutor(4) as ex:
    for bn, inf in ex.map(blk, blocks):
        binfo[bn] = inf
rows = []
for l in logs:
    w = words(l["data"]); liquidator = "0x" + hex(w[0])[2:].rjust(40, "0"); borrower = "0x" + hex(w[1])[2:].rjust(40, "0")
    repay, mcoll, seize = w[2], "0x" + hex(w[3])[2:].rjust(40, "0"), w[4]
    ml, mc = mk[l["address"].lower()], mk[mcoll.lower()]
    repay_usd = repay * ml["price"] / 1e36
    seize_usd = seize * 0.97 * mc["er"] / 1e18 * mc["price"] / 1e36
    t, rc = txs[l["transactionHash"]]; bn = int(l["blockNumber"], 16); bi = binfo[bn]
    egp = int(rc["effectiveGasPrice"], 16); gu = int(rc["gasUsed"], 16)
    prio = egp - bi["base"]
    rows.append({"blk": bn, "ts": bi["ts"], "idx": int(t["transactionIndex"], 16), "ntx": bi["ntx"], "tx": l["transactionHash"],
                 "from": t["from"], "to": (t.get("to") or "").lower(), "sel": t["input"][:10], "liquidator": liquidator,
                 "borrower": borrower, "loan": ml["sym"], "coll": mc["sym"], "repay_usd": repay_usd,
                 "prem_usd": seize_usd - repay_usd, "prio_gwei": prio / 1e9, "gas": gu,
                 "prio_usd": prio * gu / 1e18 * eth_usd, "l1_usd": int(rc.get("l1Fee", "0x0"), 16) / 1e18 * eth_usd,
                 "base_gwei": bi["base"] / 1e9, "lost": bi["lost"], "n_in_tx": 0})
from collections import Counter
cnt = Counter(r["tx"] for r in rows)
for r in rows: r["n_in_tx"] = cnt[r["tx"]]
json.dump({"eth_usd": eth_usd, "start": start, "head": head, "rows": rows}, open(out, "w"))
print("rows", len(rows), file=sys.stderr)
