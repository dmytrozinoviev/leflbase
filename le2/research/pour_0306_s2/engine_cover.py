"""Сверка: рынки Morpho с победителями вне Atlas в проливе 03–06.12 (по классу раунда, как cutoff() в analyze_s2)
против рынков книги движка le2-morpho (снимок 17.12). Без сети."""
import json, sys
from collections import defaultdict
sys.path.insert(0, sys.argv[3])
import analyze_s2 as A
d, src, _, mk_path = sys.argv[1:5]
R = A.receipts(d)
MK = json.load(open(f"{src}/meta.json"))["MK"]
ts_of = A.block_ts(src)
tr, un = A.rounds(A.oracle_logs(d))
rows = A.morpho_rows(src)
oa = A.oracle_aggs(R, un, MK)
mapped = {a for s_ in oa.values() for a in s_}
rs = A.eff_rounds({k: v for k, v in tr.items() if k[0] in mapped}, un, ts_of)
L = json.load(open(mk_path)); eng = set(L["engine"]); obs = set(L["observer"])
# по рынку: класс → [n, премия]
agg = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
name = {}
for h, xs in rows.items():
    v = R.get(h)
    if not v or v["to"] == A.ATLAS or v.get("status") != 1:
        continue
    for ad, tp, _d in v["logs"]:
        if ad != A.MORPHO or not tp or tp[0] != A.T_LIQ or tp[1] not in MK:
            continue
        mk = tp[1]
        aggs = oa.get(MK[mk]["oracle"], set())
        best = None
        for a in aggs:
            e = A.eff_round(rs.get(a, []), v["blk"])
            if e and (best is None or e[2] > best[2]):
                best = e
        how = best[1] if best else ("Dual, раунда нет" if aggs else "без Dual")
        prem = sum((x["prem"] or 0.0) for x in xs) / max(1, sum(1 for a2, t, _ in v["logs"] if a2 == A.MORPHO and t and t[0] == A.T_LIQ and t[1] in MK))
        agg[mk][how][0] += 1; agg[mk][how][1] += prem
        name[mk] = xs[0]["coll"]
def where(mk):
    return "движок" if mk in eng else ("отсечён" if mk in obs else "нет у наблюдателя")
tot = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
for mk, c in agg.items():
    for how, (n, p) in c.items():
        tot[how][where(mk)][0] += n; tot[how][where(mk)][1] += p
print("класс раунда → где рынок: победителей, премия")
for how, w in tot.items():
    print(f"  {how}:", "; ".join(f"{k} {n} / ${p:,.0f}" for k, (n, p) in sorted(w.items(), key=lambda kv: -kv[1][1])))
print("\nрынки с Dual-классом (разлок/cutoff/раунда нет) НЕ в движке:")
for mk, c in sorted(agg.items(), key=lambda kv: -sum(v[1] for k, v in kv[1].items() if k != "без Dual")):
    dual = {k: v for k, v in c.items() if k != "без Dual"}
    if dual and mk not in eng:
        print(f"  {mk[:12]} {name[mk]:<10} {where(mk):<18} {MK[mk]['oracle'][:10]} " + ", ".join(f"{k} {n}/${p:,.0f}" for k, (n, p) in dual.items()))
print("\nрынки «без Dual» В движке (лишние?):")
for mk, c in agg.items():
    if "без Dual" in c and mk in eng and len(c) == 1:
        print(f"  {mk[:12]} {name[mk]} {c['без Dual']}")
print(f"\nрынков с победителями {len(agg)}; в движке {sum(1 for m in agg if m in eng)}")
