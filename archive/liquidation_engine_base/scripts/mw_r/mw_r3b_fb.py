#!/usr/bin/env python3
"""MW-R3b (12.10.2026): разбор записи флешблоков (mw_fb_recorder) — в каком флешблоке приходят триггеры и победители Moonwell.

Берёт блоки, покрытые mw_fb.jsonl (можно на неполной записи), логи Moonwell за этот диапазон (Tenderly, свой файл
mw_fb_logs.jsonl.gz с чекпоинтом) и для каждого блока знает границы флешблоков (cum по индексу tx).
  1. transmit Chainlink (AnswerUpdated всех агрегаторов): распределение флешблока, в котором он лёг.
  2. каждая ликвидация (LiquidateBorrow): класс (платный — через обёртку; цена сменилась N−1→N — по getUnderlyingPrice;
     приток кэша в том же блоке раньше; иначе — проценты/прочее), флешблок победителя, время его прихода от fb0 (мс),
     разрыв от триггера в том же блоке (transmit / приток кэша / платный разлок) — во флешблоках и мс;
  3. реверты конкурентов в блоке ликвидации (to ∈ ликвидаторы Compound v2 за год или селектор liquidateBorrow /
     updatePriceEarlyAndLiquidate): их флешблоки относительно победителя.

    python mw_r3b_fb.py [mw_fb.jsonl]
"""
import bisect
import gzip
import json
import os
import statistics
import sys
from collections import Counter, defaultdict

from mw_common import (EV, HERE, ORA, S, chain, da, ev_name, load_meta, mc, p32, scan_logs, u)

FB = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "mw_fb.jsonl")
c = chain(gap=0.12)
meta = load_meta()
M = {m["m"]: m for m in meta["markets"]}
WR = {m["feed"]: m["m"] for m in meta["markets"] if m["wrapper"]}
AGG = {m["aggregator"] for m in meta["markets"] if m.get("aggregator")}

fb = {}
for line in open(FB):
    try:
        r = json.loads(line)
    except Exception:                                   # noqa: BLE001
        continue
    if r["fb"] and r["fb"][0][0] == 0:                  # только блоки, записанные с fb0
        fb[r["b"]] = r["fb"]
if not fb:
    sys.exit("нет блоков в записи")
lo, hi = min(fb), max(fb)
print(f"MW-R3b — флешблоки: записано блоков {len(fb)} из {hi - lo + 1} ({lo}..{hi}, {(hi - lo) * 2 / 3600:.1f} ч)\n")


def fb_of(b, ti):
    """(индекс флешблока, мс от прихода fb0) для tx с transactionIndex ti; None — блока нет в записи."""
    f = fb.get(b)
    if not f:
        return None
    for idx, cum, t, _ in f:
        if ti < cum:
            return idx, t - f[0][2]
    return None


addrs = sorted(set(M) | set(WR) | AGG)
path = os.path.join(HERE, "mw_fb_logs.jsonl.gz")
lo_w = lo - (lo - 48426126) % 1000                      # окна выровнены, чекпоинт переживает дозапись
hi_s = lo_w + (hi - lo_w + 1) // 1000 * 1000 - 1         # только полные окна: неполное попало бы в чекпоинт «готовым»
if hi_s < lo_w:
    sys.exit("записано меньше одного окна (1000 блоков) — рано")
scan_logs(c, lo_w, hi_s, addrs, list(EV.values()), path, threads=2, progress_every=200)
fb = {b: v for b, v in fb.items() if b <= hi_s}
logs = [json.loads(x) for x in gzip.open(path, "rt")]
logs = [l for l in logs if l["b"] in fb]
by_block = defaultdict(list)
for l in logs:
    by_block[l["b"]].append(l)

# 1. transmit
tr = [fb_of(l["b"], l["ti"]) for l in logs if l["t"][0] == EV["AnswerUpdated"]]
tr = [x for x in tr if x]
print(f"1. transmit Chainlink: {len(tr)}; флешблок: {dict(sorted(Counter(x[0] for x in tr).items()))}; "
      f"мс от fb0 p50 {statistics.median([x[1] for x in tr]) if tr else '—'}")

# 2. ликвидации
BOTS = set(WR)
for e in json.load(gzip.open("/home/ubuntu/research/ms/out/8453.json.gz"))["events"]:
    if e["protocol"] == "compound_v2" and e.get("liquidator"):
        BOTS.add(e["liquidator"].lower())
for l in logs:
    if l["t"][0] == EV["LiquidateBorrow"]:
        BOTS.add(da(l, 0))
SEL = {S("liquidateBorrow(address,uint256,address)"), S("updatePriceEarlyAndLiquidate(address,uint256,address,address)")}
INFLOW = {"Mint", "RepayBorrow", "ReservesAdded"}
rows = []
for l in logs:
    if l["t"][0] != EV["LiquidateBorrow"]:
        continue
    N, coll, debt = l["b"], da(l, 3), l["a"]
    w = fb_of(N, l["ti"])
    if not w:
        continue
    blk = by_block[N]
    prior = [x for x in blk if (x["ti"], x["i"]) < (l["ti"], l["i"]) and x["x"] != l["x"]]
    via = da(l, 0) in WR
    paid_before = [x for x in prior if x["t"][0] == EV["PriceUpdatedEarlyAndLiquidated"]]
    tx_in_block = [x for x in prior if x["t"][0] == EV["AnswerUpdated"]]
    cash_in = [x for x in prior if x["a"] == coll and ev_name(x) in INFLOW]
    calls = [(ORA, S("getUnderlyingPrice(address)") + p32(coll)), (ORA, S("getUnderlyingPrice(address)") + p32(debt))]
    try:
        a0, a1 = mc(c, calls, N - 1), mc(c, calls, N)
        changed = u(a0[0]) != u(a1[0]) or u(a0[1]) != u(a1[1])
    except Exception:                                   # noqa: BLE001
        changed = None
    if via:
        k, trig = "платный (через обёртку)", None
    elif paid_before:
        k, trig = "за чужим платным разлоком", paid_before[-1]
    elif changed and tx_in_block:
        k, trig = "цена: transmit в этом блоке", tx_in_block[-1]
    elif changed:
        k, trig = "цена: разлок по времени / Atlas (без transmit в блоке)", None
    elif cash_in:
        k, trig = "приток кэша в этом блоке", cash_in[-1]
    else:
        k, trig = "цена не менялась (проценты / прочее)", None
    tf = fb_of(N, trig["ti"]) if trig else None
    rows.append({"tx": l["x"], "b": N, "cls": k, "w_fb": w[0], "w_ms": w[1], "trig_fb": tf[0] if tf else None,
                 "trig_ms": tf[1] if tf else None, "w_ti": l["ti"], "liquidator": da(l, 0),
                 "coll": M.get(coll, {}).get("sym"), "debt": M.get(debt, {}).get("sym")})

rev = defaultdict(list)
for N in sorted({r["b"] for r in rows}):
    try:
        blk = c.rpc("eth_getBlockByNumber", [hex(N), True], nonnull=True, timeout=30)
        rc = {x["transactionHash"]: x for x in c.rpc("eth_getBlockReceipts", [hex(N)], nonnull=True, timeout=30)}
    except Exception:                                   # noqa: BLE001
        continue
    for t in blk["transactions"]:
        r = rc.get(t["hash"], {})
        if r.get("status") == "0x0" and ((t.get("to") or "").lower() in BOTS or (t.get("input") or "")[:10] in SEL):
            f = fb_of(N, int(t["transactionIndex"], 16))
            if f:
                rev[N].append(f[0])

print(f"\n2. ликвидаций в записанных блоках: {len(rows)}")
for k, rr in sorted(defaultdict(list, {k: [r for r in rows if r["cls"] == k] for k in {r["cls"] for r in rows}}).items(),
                    key=lambda kv: -len(kv[1])):
    wf = Counter(r["w_fb"] for r in rr)
    line = f"   {k}: {len(rr)}; флешблок победителя {dict(sorted(wf.items()))}; мс от fb0 p50 {statistics.median([r['w_ms'] for r in rr]):.0f}"
    gaps = [r["w_fb"] - r["trig_fb"] for r in rr if r["trig_fb"] is not None]
    if gaps:
        gms = [r["w_ms"] - r["trig_ms"] for r in rr if r["trig_ms"] is not None]
        line += f"; от триггера: флешблоков {dict(sorted(Counter(gaps).items()))}, мс p50 {statistics.median(gms):.0f}"
    print(line)
    rv = [(x - r["w_fb"]) for r in rr for x in rev.get(r["b"], [])]
    if rv:
        print(f"      реверты конкурентов: {len(rv)}, флешблок относительно победителя {dict(sorted(Counter(rv).items()))}")
    print("      победители: " + ", ".join(f"{a[:10]}×{v}" for a, v in Counter(r["liquidator"] for r in rr).most_common(4)))
json.dump(rows, gzip.open(os.path.join(HERE, "mw_r3b_fb.json.gz"), "wt"))
