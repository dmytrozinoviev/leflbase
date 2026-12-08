import json, sys, urllib.request
from collections import defaultdict
from datetime import datetime, timezone

rows = json.load(open(sys.argv[1]))
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
OURS = {"0x1cd78507094ed8f16221d82f3c039641f3bb9e9e": "V6", "0xedbd00e52545161e682f92bf1d0c81355f533c19": "LEFT",
        "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b": "MVT", "0x1c1370931b3e893e13e03f3a50907db7c5024a64": "KEY_1"}


def call(to, data):
    for u in ("https://mainnet.base.org", "https://base.drpc.org"):
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}).encode(), {"content-type": "application/json", "user-agent": "Mozilla/5.0"}), timeout=20).read())
            if r.get("result"):
                return r["result"]
        except Exception:
            pass


sym, dec = {}, {}
for t in {r["loan"] for r in rows} | {r["coll"] for r in rows}:
    s = call(t, "0x95d89b41"); d = call(t, "0x313ce567")
    try:
        b = bytes.fromhex(s[2:]); n = int.from_bytes(b[32:64], "big"); sym[t] = b[64:64 + n].decode()
    except Exception:
        sym[t] = t[:8]
    dec[t] = int(d, 16) if d else 18
eth = int(call("0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70", "0x50d25bcd"), 16) / 1e8
PX = {"USDC": 1.0, "EURC": 1.16, "WETH": eth, "USDS": 1.0, "GHO": 1.0, "USDT": 1.0, "USDbC": 1.0, "DAI": 1.0}
unk = set()
for r in rows:
    s = sym[r["loan"]]
    p = PX.get(s)
    if p is None:
        unk.add(s); p = 0.0
    rep = r["repaid"] / 10 ** dec[r["loan"]] * p
    r["repaid_usd"] = rep
    r["prem"] = rep * (r["lif"] - 1)
    r["atlas"] = r["to"].lower() == ATLAS
    r["gas_usd"] = (r["egp"] * r["gas"] + r["l1fee"]) / 1e18 * eth
    r["csym"] = sym[r["coll"]]; r["lsym"] = s
print("ETH", eth, "unknown loan syms", unk, file=sys.stderr)
json.dump(rows, open(sys.argv[1].replace(".json", "_a.json"), "w"))

T = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%m-%d %H:%M")
tot = sum(r["prem"] for r in rows); at = sum(r["prem"] for r in rows if r["atlas"])
print(f"ВСЕГО {len(rows)} ликв., премия ${tot:,.0f}; Atlas ${at:,.0f} ({at / tot:.1%}); вне ${tot - at:,.0f}")
ours = [r for r in rows if r["from"].lower() in OURS or r["caller"].lower() in OURS]
print("НАШИ:", len(ours), [(T(r["ts"]), OURS.get(r["from"].lower()), r["tx"]) for r in ours])
# по часам
h = defaultdict(lambda: [0, 0.0, 0.0])
for r in rows:
    k = T(r["ts"])[:8]; h[k][0] += 1; h[k][1] += r["prem"]; h[k][2] += 0 if r["atlas"] else r["prem"]
for k in sorted(h):
    print(f"  {k}:00  n={h[k][0]:4d}  премия ${h[k][1]:>10,.0f}  вне Atlas ${h[k][2]:>8,.0f}")
# вне Atlas по tx
tx = defaultdict(lambda: {"prem": 0.0, "n": 0})
for r in rows:
    if r["atlas"]:
        continue
    t = tx[r["tx"]]; t["prem"] += r["prem"]; t["n"] += 1
    t.update({k: r[k] for k in ("ts", "blk", "idx", "from", "to", "egp", "gas_usd", "csym", "lsym")})
print("\nВНЕ ATLAS по tx (≥$100):")
for h_, t in sorted(tx.items(), key=lambda x: -x[1]["prem"]):
    if t["prem"] < 100:
        continue
    print(f"  {T(t['ts'])} blk {t['blk']} #{t['idx']:<3} {t['csym']}/{t['lsym']:<5} n={t['n']:<3} приз ${t['prem']:>8,.0f} "
          f"газ ${t['gas_usd']:>7,.0f} ({t['egp'] / 1e9:7.1f} gwei) from {t['from'][:10]} to {t['to'][:10]}")
small = sum(t["prem"] for t in tx.values() if t["prem"] < 100)
print(f"  мелкие (<$100/tx): {sum(1 for t in tx.values() if t['prem'] < 100)} tx, ${small:,.0f}")
# по коллатералу вне Atlas
c = defaultdict(float)
for r in rows:
    if not r["atlas"]:
        c[r["csym"] + "/" + r["lsym"]] += r["prem"]
print("\nВНЕ ATLAS по рынку:", {k: round(v) for k, v in sorted(c.items(), key=lambda x: -x[1])[:12]})
