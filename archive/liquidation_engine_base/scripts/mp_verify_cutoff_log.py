"""Тень SVR_SHOT: раунды Dual, применённые по cutoff (без разлока Atlas) — кто и что брал в N*…N*+1.
stdin: строки `[SVR_SHOT] verify` и `[MORPHO_MISSED]` из logs/engine_*.log."""
import collections
import re
import sys

V, M = [], []
for l in sys.stdin:
    ts = l[:19]
    m = re.search(r"verify (\S+) round=(\d+) N\*=(\d+) price_changed_at_N\*=(\w+) earlier=(\w+) (unlocked )?"
                  r"\| liquidations=(\d+) predicted=(\d+)/(\d+) ?(.*)$", l)
    if m:
        V.append(dict(ts=ts, a=m.group(1), n=int(m.group(3)), ch=m.group(4) == "True", ea=m.group(5) == "True",
                      ul=bool(m.group(6)), liq=int(m.group(7)), pr=int(m.group(8)), wf=int(m.group(9)),
                      w=m.group(10).strip()))
        continue
    m = re.search(r"MORPHO_MISSED\] (\S+) (0x[0-9a-fA-F]+) repaid.\$?([\d,.]+) premium.\$?([\d,.]+) by (\S+) "
                  r"block=(\d+)(.*)$", l)
    if m:
        M.append((int(m.group(6)), m.group(2).lower()[:10], float(m.group(4).replace(",", "")),
                  m.group(5), m.group(1), m.group(7)[:40]))

print("verify lines", len(V), "from", V[0]["ts"] if V else "-", "to", V[-1]["ts"] if V else "-")
cls = collections.Counter()
for v in V:
    k = "unlocked" if v["ul"] else ("cutoff@N*" if v["ch"] and not v["ea"] else ("early" if v["ea"] else "nochange"))
    cls[(k, "wf>0" if v["wf"] else "wf=0", "liq>0" if v["liq"] else "liq=0")] += 1
for k, c in sorted(cls.items()):
    print(k, c)

mm = {}
for b, bor, p, by, mk, tail in M:
    mm.setdefault(bor, []).append((b, p, by, mk, tail))
print("--- cutoff@N*, с ликвидациями в N*…N*+1:")
tot = totp = ours = 0
by_win = collections.Counter()
for v in V:
    if v["ul"] or not v["ch"] or v["ea"] or v["liq"] == 0:
        continue
    prem = 0.0
    bys = []
    for t in v["w"].split():
        bor = t.split("@")[0].lower()
        off = int(t.split("@")[1].split("/")[0])
        for b, p, by, mk, tail in mm.get(bor, []):
            if b == v["n"] + off:
                prem += p
                bys.append(by[:10])
                by_win[by[:10]] += p
    tot += 1
    totp += prem
    ours += v["pr"]
    print(v["ts"], v["a"], "N*", v["n"], "liq", v["liq"], "pred", f"{v['pr']}/{v['wf']}", v["w"][:110],
          f"prem=${prem:.2f}", ",".join(sorted(set(bys))))
print(f"rounds {tot}, premium ${totp:.2f}, наши цели среди взятых {ours}")
print("победители:", {k: round(x, 2) for k, x in by_win.most_common(8)})

print("--- по N* (без двойного счёта соседей), по дням:")
seen = set()
day = collections.defaultdict(lambda: [0, 0, 0, 0.0, 0])   # раунды, ликвидаций, сопоставлено, премия, наших целей
for v in V:
    if v["ul"] or not v["ch"] or v["ea"] or v["liq"] == 0 or v["n"] in seen:
        continue
    seen.add(v["n"])
    d = day[v["ts"][:10]]
    d[0] += 1
    d[1] += v["liq"]
    d[4] += v["pr"]
    for t in v["w"].split():
        bor = t.split("@")[0].lower()
        off = int(t.split("@")[1].split("/")[0])
        for b, p, by, mk, tail in mm.get(bor, []):
            if b == v["n"] + off:
                d[2] += 1
                d[3] += p
for k in sorted(day):
    r, lq, mt, p, o = day[k]
    print(k, f"раундов {r} ликвидаций {lq} (в MISSED {mt}) премия ${p:.2f} наших целей {o}")
