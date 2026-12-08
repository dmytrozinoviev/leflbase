#!/usr/bin/env python3
"""Base Moonwell (12.10): проверка реплея R1 — OEV-обёртки цены и позиции, висящие ликвидируемыми.

Moonwell оборачивает фиды Chainlink в ChainlinkOEVWrapper: новый раунд отдаётся только через maxRoundDelay (10 с) после
его updatedAt, раньше — только через updatePriceEarlyAndLiquidate (протоколу 60% прибыли). По каждому событию реплея:
  A. фиды залога и долга (oracle.getFeed(symbol)) → обёртка ли (priceFeed()), сменился ли раунд обёртки между N−1 и N,
     была ли в блоке N новая tx-запись фида (transmit) или раунд «отпустило» время (ts(N) ≥ updatedAt + delay);
     шла ли tx победителя через обёртку (лог обёртки в квитанции победителя) — платный OEV-путь;
  B. долго висящие (Δ ≥ 300 блоков): кэш рынка залога против изымаемого, размер долга, пыль.

    python ms_mw_check.py <run_dir> [url,url]
"""
import gzip
import json
import sys
from collections import Counter, defaultdict

sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain, S  # noqa: E402

RUN = sys.argv[1]
cfg = json.load(open("/home/ubuntu/research/ms/chains.json"))["8453"]
c = Chain(8453, cfg, lambda m: None)
c.call_nodes = (sys.argv[2] if len(sys.argv) > 2 else
                "https://mainnet.base.org,https://base.drpc.org,https://base-mainnet.public.blastapi.io").split(",")
c.gap = 0.15
ORA = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"


def call(to, data, b):
    try:
        return c.rpc("eth_call", [{"to": to, "data": data}, hex(b) if isinstance(b, int) else b], tries=4)
    except Exception:                                   # noqa: BLE001
        return None


def word(r, i):
    return int(r[2 + 64 * i: 66 + 64 * i], 16) if r and len(r) >= 66 + 64 * i else None


def addr(r):
    return "0x" + r[-40:] if r and len(r) >= 66 and int(r, 16) else None


def sym_of(token):
    r = call(token, S("symbol()"), "latest")
    if not r:
        return None
    try:
        n = word(r, 1)
        return bytes.fromhex(r[130:130 + 2 * n]).decode()
    except Exception:                                   # noqa: BLE001
        return bytes.fromhex(r[2:66]).rstrip(b"\0").decode(errors="ignore")


feed_cache = {}


def feed_of(mtoken):
    """mToken → (фид, обёртка?, сырой фид, задержка)."""
    if mtoken in feed_cache:
        return feed_cache[mtoken]
    und = addr(call(mtoken, S("underlying()"), "latest")) or "0x4200000000000000000000000000000000000006"
    s = sym_of(und) or ""
    if s == "WETH":
        s = "ETH"
    enc = S("getFeed(string)") + "0" * 62 + "20" + hex(len(s))[2:].rjust(64, "0") + s.encode().hex().ljust(64, "0")
    f = addr(call(ORA, enc, "latest"))
    raw = addr(call(f, S("priceFeed()"), "latest")) if f else None
    delay = word(call(f, S("maxRoundDelay()"), "latest"), 0) if raw else None
    feed_cache[mtoken] = (f, raw is not None, raw, delay, s)
    return feed_cache[mtoken]


def rd(feed, b):
    r = call(feed, S("latestRoundData()"), b)
    return (word(r, 0), word(r, 3)) if r else (None, None)      # roundId, updatedAt


ev = {e["tx"]: e for e in json.load(gzip.open("/home/ubuntu/research/ms/out/8453.json.gz"))["events"]
      if e["protocol"] == "compound_v2"}
rows = [o for o in json.load(gzip.open(RUN + "/replay.json.gz"))["rows"] if "error" not in o]
out = []
cls = defaultdict(lambda: [0, 0.0])
for o in sorted(rows, key=lambda o: -o["pp"]):
    e = ev[o["tx"]]
    N = o["block"]
    rec = {"tx": o["tx"], "pp": o["pp"], "dblk": o["dblk"], "beyond": o.get("beyond"), "coll": o["coll_sym"],
           "debt": o["debt_sym"], "debt_usd": o["debt_usd"], "block": N}
    tsN, tsP = c.ts(N), c.ts(N - 1)
    wr_logs = set()
    rc = c.rpc("eth_getTransactionReceipt", [o["tx"]], nonnull=True)
    for l in rc["logs"]:
        wr_logs.add(l["address"].lower())
    unlock, early, wrapped = [], False, False
    for side, mt in (("coll", e["market2"]), ("debt", e["emitter"])):
        f, isw, raw, delay, s = feed_of(mt)
        rec[side + "_feed"] = f
        if not isw:
            continue
        wrapped = True
        r0, _ = rd(f, N - 1)
        r1, u1 = rd(f, N)
        if f.lower() in wr_logs:
            early = True
        if r0 is not None and r1 is not None and r1 != r0:
            rr1, ru1 = rd(raw, N)
            rr0, _ = rd(raw, N - 1)
            by_time = rr1 == rr0 and ru1 is not None and tsP < ru1 + (delay or 10) <= tsN
            unlock.append({"side": side, "sym": s, "by_time": by_time, "raw_new_in_N": rr1 != rr0,
                           "lead_s": (tsN - ru1) if ru1 else None})
    rec.update(wrapped=wrapped, early_oev=early, unlock=unlock)
    if o["dblk"] == 0:
        if early:
            k = "Δ0: победитель через обёртку (платный OEV)"
        elif any(u["by_time"] for u in unlock):
            k = "Δ0: цену отпустило время (updatedAt + 10 с)"
        elif unlock:
            k = "Δ0: новый раунд обёртки иначе"
        else:
            k = "Δ0: раунд обёртки не менялся (проценты / прочее)"
    elif o["dblk"] == 1:
        k = "Δ1" + (" (после разлока по времени)" if any(u["by_time"] for u in unlock) else "")
    elif o["dblk"] < 300:
        k = "Δ2–299"
    else:
        k = "Δ300+"
        cash = word(call(e["market2"], S("getCash()"), N - 1), 0)
        rec["coll_cash_raw"], rec["coll_seized_raw"] = cash, int(e["coll_raw"])
    rec["cls"] = k
    cls[k][0] += 1
    cls[k][1] += o["pp"]
    out.append(rec)

P = sum(r["pp"] for r in out)
print(f"Moonwell Base — проверка R1 ({RUN.rsplit('/', 1)[-1]}): событий {len(out)}, премия ${P:,.0f}")
print("фиды рынков (mToken → фид, обёртка, задержка):")
for mt, (f, isw, raw, delay, s) in feed_cache.items():
    print(f"  {s:8s} {mt[:10]} → {f}  {'OEV-обёртка, delay ' + str(delay) + ' с' if isw else 'без обёртки'}")
print("\nкласс:")
for k, (n, pp) in sorted(cls.items(), key=lambda kv: -kv[1][1]):
    print(f"  {k:52s} событий {n:4d}  ${pp:9,.0f}  {pp / P:6.1%}")
lead = [u["lead_s"] for r in out for u in r["unlock"] if u["by_time"] and u["lead_s"] is not None]
if lead:
    print(f"\nразлок по времени: от апдейта Chainlink до блока N p50 {sorted(lead)[len(lead) // 2]} с (min {min(lead)}, max {max(lead)})")
eo = [r for r in out if r["early_oev"]]
print(f"победитель через обёртку (платный OEV): {len(eo)} событий, ${sum(r['pp'] for r in eo):,.0f}")
print("\nкрупные (≥ $300):")
for r in out:
    if r["pp"] < 300:
        continue
    u = "; ".join(f"{x['side']} {x['sym']} {'время' if x['by_time'] else ('transmit в N' if x['raw_new_in_N'] else '?')} {x['lead_s']} с"
                  for x in r["unlock"]) or "—"
    print(f"  ${r['pp']:6,.0f} Δ{r['dblk']:<5} {r['coll']}/{r['debt']} долг ${r['debt_usd']:,.0f}  OEV {r['early_oev']}  разлок: {u}")
print("\nвисели ≥ 300 блоков (10 мин):")
by = Counter()
for r in out:
    if r["cls"] != "Δ300+":
        continue
    cash, sz = r.get("coll_cash_raw"), r.get("coll_seized_raw")
    by[(r["coll"], r["debt"])] += r["pp"]
    flag = "кэша < изъятого" if cash is not None and sz and cash < sz else ""
    print(f"  ${r['pp']:6,.1f} Δ{r['dblk']:<6} {'>48ч' if r['beyond'] else ''} {r['coll']}/{r['debt']} долг ${r['debt_usd']:,.0f} кэш залога {cash} изъято {sz} {flag}")
print("  по парам:", ", ".join(f"{a}/{b} ${v:,.0f}" for (a, b), v in by.most_common(8)))
json.dump(out, gzip.open(RUN + "/mw_check.json.gz", "wt"))
