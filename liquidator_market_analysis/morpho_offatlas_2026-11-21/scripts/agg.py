import json, sys, statistics as st
from collections import defaultdict
E = json.load(open("enr.json")); TX = E["tx"]; BAL = E["bal"]; ETH = E["eth"]
OURS_EOA = ("0x1c137093", "0x3f41272b", "0xedbd00e5", "0x1cd78507", "0x16a8bf8c", "0xa328cc63", "0x149bd31f")
OURS_C = ("0xb94a2a58", "0x855dbd30")
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
def ent(t): return t["to"] if t["to"] != MORPHO else t["from"]
def bucket(o):
    if o is None: return "нет апдейта"
    return "+0" if o == 0 else ("+1..5" if o <= 5 else ("+6..50" if o <= 50 else ">50"))
L = defaultdict(list)
for t in TX: L[ent(t)].append(t)
out = []
for c, T in L.items():
    eoas = sorted({t["from"] for t in T}); bene = sorted({b for t in T for b in t["bene"]})
    addrs = sorted(set(eoas) | {c} | set(bene))
    prem = sum(t["prem"] for t in T); real = sum(t["real"] for t in T); gas = sum(t["gas_usd"] for t in T)
    big = [t for t in T if t["prem"] >= 100] or T
    fund = defaultdict(float)
    for t in T: fund[t["fund"]] += t["prem"]
    offs = defaultdict(float)
    for t in T: offs[bucket(t["off_upd"])] += t["prem"]
    inv = sum(t["prem"] for t in T if t["inventory"])
    s_usd = sum(BAL[a]["start_usd"] for a in addrs); e_usd = sum(BAL[a]["end_usd"] for a in addrs)
    s_eth = sum(BAL[a]["start"]["ETH"] for a in eoas)
    tok_s = defaultdict(float); tok_e = defaultdict(float)
    for a in addrs:
        for k, v in BAL[a]["start"].items(): tok_s[k] += v
        for k, v in BAL[a]["end"].items(): tok_e[k] += v
    ours = c.startswith(OURS_C) or any(e.startswith(OURS_EOA) for e in eoas)
    out.append({"c": c, "ours": ours, "eoas": eoas, "bene": bene, "tx": len(T), "liq": sum(t["n"] for t in T), "prem": prem, "real": real, "gas": gas,
                "tip_usd": sum(t["tip_usd"] for t in T),
                "tip_med": st.median([t["tip"] for t in big]), "tip_max": max(t["tip"] for t in T), "tip_min": min(t["tip"] for t in T),
                "lim_med": st.median([t["limit"] for t in T]), "gas_med": st.median([t["gas"] for t in T]),
                "per_tx": sum(t["n"] for t in T) / len(T), "idx_med": st.median([t["idx"] for t in big]),
                "fund": max(fund, key=fund.get), "funds": dict(fund), "inv_share": inv / prem if prem else 0,
                "offs": dict(offs), "off_med": st.median([t["off_upd"] for t in big if t["off_upd"] is not None] or [-1]),
                "start_usd": s_usd, "end_usd": e_usd, "eth_eoa_start": s_eth, "tok_s": dict(tok_s), "tok_e": dict(tok_e),
                "markets": sorted({m for t in T for m in t["markets"]}), "bad": sum(t["bad"] for t in T),
                "first": min(t["ts"] for t in T), "last": max(t["ts"] for t in T), "nonce_max": max(t["nonce"] for t in T)})
out.sort(key=lambda x: -x["prem"])
json.dump(out, open("libs.json", "w"))
tot = sum(x["prem"] for x in out); totr = sum(x["real"] for x in out)
print("liquidators", len(out), "prem", round(tot), "real", round(totr))
for x in out[:45]:
    print(f"{x['c'][:10]} {'МЫ' if x['ours'] else '  '} prem {x['prem']:8.0f} real {x['real']:8.0f} gas {x['gas']:6.0f} tx {x['tx']:3d} liq {x['liq']:3d} tip {x['tip_med']:7.1f}/{x['tip_max']:7.1f} lim {x['lim_med']/1e3:5.0f}k gas {x['gas_med']/1e3:5.0f}k idx {x['idx_med']:3.0f} off {x['off_med']} "
          f"{x['fund'][:14]:14} inv {x['inv_share']:.0%} eoa {len(x['eoas'])} ethEOA {x['eth_eoa_start']:.3f} cap$ {x['start_usd']:10.0f}->{x['end_usd']:10.0f} {','.join(m.split('/')[0] for m in x['markets'])[:40]}")
