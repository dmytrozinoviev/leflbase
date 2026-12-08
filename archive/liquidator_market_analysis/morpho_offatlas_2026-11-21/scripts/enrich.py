"""ann.json -> enr.json: per non-Atlas tx — tip/limit/idx, funding (callback-swap / flash / inventory), net flows, offset to oracle update;
balances of every liquidator contract+EOA at window start/end."""
import json, sys, time, urllib.request, bisect
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
URLS = ("https://base-rpc.publicnode.com", "https://base.drpc.org", "https://mainnet.base.org", "https://base.gateway.tenderly.co")
_n = [0]
def rpc(m, p):
    for i in range(16):
        _n[0] += 1; u = URLS[_n[0] % len(URLS)]
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(), {"content-type": "application/json", "user-agent": "Mozilla/5.0"}), timeout=40).read())
            if r.get("result") is not None: return r["result"]
            if "error" in r and "revert" in json.dumps(r["error"]).lower(): return None
        except Exception: pass
        time.sleep(0.3 * (i + 1))
    raise RuntimeError(m)
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
TR = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
ANS = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
FLASH = {"0xc76f1b4fe4396ac07a9fa55a415d4ca430e72651d37d3401f3bed7cb13fc4f12": "Morpho", "0x0d7d75e01ab95780d3cd1c8ec0dd6c2ce19e3a20427eec8bf53283b6fb8e95f0": "Balancer",
         "0xbdbdb71d7860376ba52b25a5028beea23581364a40522f6bcfb86bb1f2dca633": "UniV3", "0xefefaba5e921573100900a3ad9cf29f222d995fb3b6045797eaea7521bd8d6f0": "Aave"}
SWAPS = {"0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67", "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",
         "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b", "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",
         "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83", "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140",
         "0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b"}
D = json.load(open(sys.argv[1])); R = D["rows"]; ETH = D["eth"]; META = D["meta"]
LO, HI = int(sys.argv[3]), int(sys.argv[4])
PXT = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": 1.0, "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": D["eur"],
       "0x4200000000000000000000000000000000000006": ETH}
# collateral unit price from oracle-based seized_usd
cpx = defaultdict(list)
for r in R:
    if r["seized_usd"] and r["seized"]: cpx[r["coll"]].append(r["seized_usd"] / (r["seized"] / 10 ** META[r["coll"]]["dec"]))
for c, v in cpx.items(): v.sort(); PXT.setdefault(c, v[len(v) // 2])
def usd(tok, raw):
    p = PXT.get(tok)
    return raw / 10 ** META.get(tok, {"dec": 18})["dec"] * p if p is not None and tok in META else (raw / 1e18 * ETH if tok == "eth" else None)
# ---- oracle feeds -> aggregators -> AnswerUpdated
oracles = sorted({r["oracle"] for r in R})
def feeds(o):
    out = []
    for sel in ("0xf50a4718", "0xdc53858c", "0x56095e11", "0xacfbd39e"):
        v = rpc("eth_call", [{"to": o, "data": sel}, "latest"])
        if v and len(v) > 2 and int(v, 16): out.append("0x" + v[-40:])
    aggs = []
    for f in out:
        a = rpc("eth_call", [{"to": f, "data": "0x245a7bfc"}, "latest"])
        aggs.append("0x" + a[-40:] if a and len(a) > 2 and int(a, 16) else f)
    return o, aggs
with ThreadPoolExecutor(10) as ex: OAG = dict(ex.map(feeds, oracles))
allaggs = sorted({a for v in OAG.values() for a in v})
print("oracles", len(OAG), "aggs", len(allaggs), flush=True, file=sys.stderr)
def gl(job):
    ag, rg = job
    for i in range(20):
        for u in ("https://base-rpc.publicnode.com", "https://base-rpc.publicnode.com", "https://mainnet.base.org"):
            try:
                r = json.loads(urllib.request.urlopen(urllib.request.Request(u, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [{"fromBlock": hex(rg[0]), "toBlock": hex(rg[1]), "address": ag, "topics": [ANS]}]}).encode(), {"content-type": "application/json", "user-agent": "Mozilla/5.0"}), timeout=40).read())
                if r.get("result") is not None: return r["result"]
            except Exception: pass
            time.sleep(0.5 + i)
    raise RuntimeError("getLogs " + str(job))
ranges = [(a, min(HI, a + 49999)) for a in range(LO - 3000, HI + 1, 50000)]
with ThreadPoolExecutor(4) as ex: AL = [l for part in ex.map(gl, [(ag, rg) for ag in allaggs for rg in ranges]) for l in part]
print("upd logs", len(AL), flush=True, file=sys.stderr)
UPD = defaultdict(list)
for l in AL: UPD[l["address"].lower()].append((int(l["blockNumber"], 16), int(l["transactionIndex"], 16)))
for v in UPD.values(): v.sort()
def last_upd(oracle, blk, idx):
    best = None
    for a in OAG.get(oracle, []):
        v = UPD.get(a, [])
        i = bisect.bisect_right(v, (blk, idx)) - 1
        if i >= 0 and (best is None or v[i] > best): best = v[i]
    return best
atlas_blk = defaultdict(list)
for r in R:
    if r["atlas"]: atlas_blk[r["coll"]].append(r["blk"])
for v in atlas_blk.values(): v.sort()
# ---- per tx
tx = {}
for r in R:
    if r["atlas"]: continue
    t = tx.setdefault(r["tx"], {"tx": r["tx"], "blk": r["blk"], "idx": r["idx"], "ts": r["ts"], "from": r["from"].lower(), "to": (r["to"] or "").lower(),
        "caller": r["caller"].lower(), "sel": r["sel"], "egp": r["egp"], "gas": r["gas"], "gas_usd": r["gas_usd"], "prem": 0.0, "repaid_usd": 0.0, "seized_usd": 0.0,
        "n": 0, "markets": set(), "borrowers": [], "colls": set(), "loans": set(), "seized_raw": defaultdict(int), "bad": 0, "oracle": r["oracle"]})
    t["prem"] += r["prem"] or 0; t["repaid_usd"] += r["repaid_usd"] or 0; t["seized_usd"] += r["seized_usd"] or 0; t["n"] += 1
    t["markets"].add(r["csym"] + "/" + r["lsym"]); t["colls"].add(r["coll"]); t["loans"].add(r["loan"]); t["bad"] += r["bad"]
    t["borrowers"].append({"b": r["borrower"], "mk": r["csym"] + "/" + r["lsym"], "prem": round(r["prem"] or 0, 2), "rep": round(r["repaid_usd"] or 0, 2)})
    t["seized_raw"][r["coll"]] += r["seized"]
def info(h):
    return h, rpc("eth_getTransactionByHash", [h]), rpc("eth_getTransactionReceipt", [h])
with ThreadPoolExecutor(12) as ex: res = list(ex.map(info, list(tx)))
for h, a, rc in res:
    t = tx[h]
    t["tip"] = int(a.get("maxPriorityFeePerGas", a["gasPrice"]), 16) / 1e9
    t["maxfee"] = int(a.get("maxFeePerGas", a["gasPrice"]), 16) / 1e9
    t["base"] = (t["egp"] / 1e9) - min(t["tip"], t["maxfee"])
    t["limit"] = int(a["gas"], 16); t["nonce"] = int(a["nonce"], 16); t["type"] = a.get("type")
    t["tip_usd"] = t["gas"] * min(t["tip"], t["maxfee"]) * 1e9 / 1e18 * ETH
    logs = rc["logs"]
    t["flash"] = sorted({FLASH[l["topics"][0]] for l in logs if l["topics"] and l["topics"][0] in FLASH})
    nsw = [i for i, l in enumerate(logs) if l["topics"] and l["topics"][0] in SWAPS]
    liqs = [i for i, l in enumerate(logs) if l["topics"] and l["topics"][0] == LIQ and l["address"].lower() == MORPHO]
    loanin = [i for i, l in enumerate(logs) if l["topics"] and l["topics"][0] == TR and len(l["topics"]) >= 3 and "0x" + l["topics"][2][-40:] == MORPHO and l["address"].lower() in t["loans"]]
    cb = pre = 0
    for li in liqs:
        nxt = next((j for j in loanin if j > li), None)
        if nxt is not None and any(li < s < nxt for s in nsw): cb += 1
        if any(s < li for s in nsw): pre += 1
    t["n_swaps"] = len(nsw); t["cb_swap"] = cb; t["pre_swap"] = pre
    net = defaultdict(lambda: defaultdict(int))
    for l in logs:
        if not l["topics"] or l["topics"][0] != TR or len(l["topics"]) < 3: continue
        tok = l["address"].lower(); f = "0x" + l["topics"][1][-40:]; to = "0x" + l["topics"][2][-40:]; v = int(l["data"], 16) if l["data"] != "0x" else 0
        net[f][tok] -= v; net[to][tok] += v
    own = {t["from"], t["to"], t["caller"]}
    prof = defaultdict(int); bene = set()
    for ad, d in net.items():
        if ad == MORPHO: continue
        vals = [v for v in d.values() if v != 0]
        mixed = any(v > 0 for v in vals) and any(v < 0 for v in vals)
        if ad in own or (vals and not mixed and all(v > 0 for v in vals) and ad != "0x0000000000000000000000000000000000000000"):
            for tok, v in d.items(): prof[tok] += v
            if ad not in own and any(v > 0 for v in vals): bene.add(ad)
    t["bene"] = sorted(bene)
    t["prof_tok"] = {k: v for k, v in prof.items() if v}
    val = 0.0; unk = False
    for tok, v in t["prof_tok"].items():
        u = usd(tok, v)
        if u is None: unk = True
        else: val += u
    t["net_tok_usd"] = val; t["net_unknown_tok"] = unk
    t["real"] = val - t["gas_usd"]
    held = sum(t["prof_tok"].get(c, 0) for c in t["colls"])
    seiz = sum(t["seized_raw"].values())
    t["held_frac"] = held / seiz if seiz and len(t["colls"]) == 1 else None
    if t["flash"]: fm = "флеш " + "+".join(t["flash"])
    elif cb: fm = "колбэк-своп"
    elif pre: fm = "своп до"
    elif nsw: fm = "своп после"
    else: fm = "без свопа"
    t["fund"] = fm
    hf = t["held_frac"] or 0
    t["inventory"] = (not nsw) or hf > 0.5
    lu = last_upd(t["oracle"], t["blk"], t["idx"])
    t["upd"] = lu; t["off_upd"] = (t["blk"] - lu[0]) if lu else None
    c = next(iter(t["colls"]))
    ab = atlas_blk.get(c, []); i = bisect.bisect_right(ab, t["blk"]) - 1
    t["off_atlas"] = t["blk"] - ab[i] if i >= 0 else None
    for k in ("markets", "colls", "loans"): t[k] = sorted(t[k])
    t["seized_raw"] = dict(t["seized_raw"])
print("tx done", flush=True, file=sys.stderr)
# ---- balances
TOK = {"USDC": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "WETH": "0x4200000000000000000000000000000000000006", "cbBTC": "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",
       "EURC": "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42", "cbETH": "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22", "cbXRP": "0xcb585250f852c6c6bf90434ab21a00f02833a4af",
       "cbZEC": "0xb2000000000000000000008501b13360000cb2ec", "yoUSD": "0x0000000f2eb9f69274678c76222b35eec7588a65", "wstETH": "0xc1cba3fcea344f92d9239c08c0568f6f2f0ee452"}
addrs = sorted({t["from"] for t in tx.values()} | {t["to"] for t in tx.values()} | {b for t in tx.values() for b in t["bene"]})
def bal(job):
    a, b = job
    out = {"ETH": int(rpc("eth_getBalance", [a, hex(b)]), 16) / 1e18}
    for s, adr in TOK.items():
        v = rpc("eth_call", [{"to": adr, "data": "0x70a08231" + a[2:].rjust(64, "0")}, hex(b)])
        out[s] = int(v, 16) / 10 ** META.get(adr, {"dec": 18})["dec"] if v and len(v) > 2 else 0
    return (a, b), out
jobs = [(a, LO) for a in addrs] + [(a, HI) for a in addrs]
with ThreadPoolExecutor(12) as ex: BB = dict(ex.map(bal, jobs))
code = {}
def getcode(a): return a, len(rpc("eth_getCode", [a, "latest"]) or "0x") > 2
with ThreadPoolExecutor(12) as ex: code = dict(ex.map(getcode, addrs))
def usdv(b):
    return sum((b[s] * (ETH if s == "ETH" else PXT.get(adr, 0))) for s, adr in [("ETH", None)] + list(TOK.items()))
BAL = {a: {"start": BB[(a, LO)], "end": BB[(a, HI)], "start_usd": usdv(BB[(a, LO)]), "end_usd": usdv(BB[(a, HI)]), "contract": code[a]} for a in addrs}
json.dump({"tx": list(tx.values()), "bal": BAL, "oag": OAG, "px": PXT, "eth": ETH, "lo": LO, "hi": HI}, open(sys.argv[2], "w"))
print("tx", len(tx), "addrs", len(addrs), "upd logs", len(AL), file=sys.stderr)
