"""Книга главного рынка Lendle (Mantle, Aave v2-форк 0xcfa5…): G1 не нашёл оракул (v2: getAddressesProvider)."""
import json, gzip
from collections import defaultdict
import g4_book as G
from p2lib import chain, h4, log
c = chain("../chains.json", 5000)
g1 = json.load(open("out_5000/g1.json"))
info = [p for p in g1["aave"] if p["pool"] == "0xcfa5ae7c2ce8fadc6426c1ff872ca45378fb7cf3"][0]
info["oracle"] = "0x870c9692ab04944c86ec6feef63f261226506efc"
hd = c.head()
lo = 61_500_000                                    # до миграции Mantle v2 (03.2024) pocket не отдаёт getLogs
log(f"lendle с блока {lo:,}")
users, _ = G.borrowers(c, [info["pool"]], None, lo, hd)
pos = G.aave_book(c, info, users.get(info["pool"], set()), 50)
json.dump(pos, gzip.open("out_5000/g4_lendle.json.gz", "wt"))
D = sum(sum(v for _, v in p["debt"]) for p in pos)
print(f"Lendle Mantle (v2, резервы заморожены): позиций {len(pos)}, долг ${D:,.0f}; ликвидируемо сейчас {h4.aave_shock(pos, 0, 'A')}")
for sc, lab in (("A", "ETH-семейство"), ("B", "все волатильные")):
    print(lab + ": " + " · ".join(f"−{s:.0%}: ${h4.aave_shock(pos, s, sc)[0] / 1e3:,.0f}k/${h4.aave_shock(pos, s, sc)[1] / 1e3:,.1f}k" for s in h4.SHOCKS))
agg = defaultdict(float)
for p in pos:
    if p["coll"]:
        agg[max(p["coll"], key=lambda z: z[1])[0]] += sum(v for _, v in p["debt"])
print("долг по главному залогу: " + ", ".join(f"{k} ${v / 1e3:,.0f}k" for k, v in sorted(agg.items(), key=lambda kv: -kv[1])))
