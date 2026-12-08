"""Пролив 24.10 14:12–15:21 UTC: все Morpho Liquidate на Base — премия, Atlas или нет, ставка и газ победителя.
Премия = repaid × (LIF − 1), LIF = min(1.15, 1/(0.3·LLTV + 0.7)). Пишет proliv2410.json рядом."""
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

URLS = ("https://base-rpc.publicnode.com", "https://mainnet.base.org")
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
ATLAS = "0x583dcfef"
GENESIS = 1686789347
ETH = 2330.0
STABLE = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": ("USDC", 6, 1.0),
          "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": ("EURC", 6, 1.16),
          "0x4200000000000000000000000000000000000006": ("WETH", 18, ETH)}


def rpc(method, params):
    for i in range(10):
        url = URLS[i % 2]
        try:
            req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                          "params": params}).encode(),
                                         {"content-type": "application/json", "user-agent": "Mozilla/5.0"})
            r = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "result" in r:
                return r["result"]
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            pass
        time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"rpc {method} failed")


def blk_at(s):
    ts = int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
    return (ts - GENESIS) // 2


_mk = {}


def market(mid):
    if mid not in _mk:
        out = rpc("eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"])[2:]
        w = [out[i:i + 64] for i in range(0, len(out), 64)]
        _mk[mid] = {"loan": "0x" + w[0][-40:], "coll": "0x" + w[1][-40:], "lltv": int(w[4], 16) / 1e18}
    return _mk[mid]


lo, hi = blk_at(sys.argv[1]), blk_at(sys.argv[2])
logs = []
for a in range(lo, hi + 1, 1000):
    logs += rpc("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(min(hi, a + 999)), "address": MORPHO,
                                 "topics": [T_LIQ]}])
rows, txc, bfc = [], {}, {}
for lg in logs:
    h = lg["transactionHash"]
    if h not in txc:
        tx = rpc("eth_getTransactionByHash", [h])
        rc = rpc("eth_getTransactionReceipt", [h])
        txc[h] = (tx, rc)
    tx, rc = txc[h]
    b = int(lg["blockNumber"], 16)
    if b not in bfc:
        bfc[b] = int(rpc("eth_getBlockByNumber", [hex(b), False])["baseFeePerGas"], 16)
    base = bfc[b]
    mf = int(tx.get("maxFeePerGas") or tx["gasPrice"], 16)
    mp = int(tx.get("maxPriorityFeePerGas") or tx["gasPrice"], 16)
    tip = min(mp, mf - base)
    m = market(lg["topics"][1])
    sym, dec, px = STABLE.get(m["loan"].lower(), (m["loan"][:10], 18, None))
    repaid = int(lg["data"][2:66], 16) / 10 ** dec
    lif = min(1.15, 1 / (0.3 * m["lltv"] + 0.7))
    rows.append({"blk": b, "idx": int(lg["transactionIndex"], 16), "tx": h, "market": lg["topics"][1],
                 "coll": m["coll"], "loan": sym, "borrower": "0x" + lg["topics"][3][-40:],
                 "atlas": (tx.get("to") or "").lower().startswith(ATLAS),
                 "prize": repaid * px * (lif - 1) if px else None,
                 "tip_gwei": tip / 1e9, "base_gwei": base / 1e9,
                 "gas_used_tx": int(rc["gasUsed"], 16), "n_liq_in_tx": None})
per_tx = {}
for r in rows:
    per_tx[r["tx"]] = per_tx.get(r["tx"], 0) + 1
for r in rows:
    r["n_liq_in_tx"] = per_tx[r["tx"]]
json.dump(rows, open(sys.argv[3], "w"))
na = [r for r in rows if not r["atlas"]]
print(f"блоки {lo}–{hi}: ликвидаций {len(rows)}; Atlas {len(rows) - len(na)} ≈${sum(r['prize'] or 0 for r in rows if r['atlas']):,.0f}; "
      f"не-Atlas {len(na)} ≈${sum(r['prize'] or 0 for r in na):,.0f}; без цены долга {sum(1 for r in rows if r['prize'] is None)}")
