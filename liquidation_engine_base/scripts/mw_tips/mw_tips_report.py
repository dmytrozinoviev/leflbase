"""Разбор mw_tips_fetch: какая доля премии уходила на чаевые у победителей Moonwell и что проигрывало.
python3 -I mw_tips_report.py IN.json OUT.md"""
import json, statistics as st, sys
from collections import Counter, defaultdict
d = json.load(open(sys.argv[1])); rows = d["rows"]
OURS = {"0x1c1370931b3e893e13e03f3a50907db7c5024a64", "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b",
        "0xedbd00e52545161e682f92bf1d0c81355f533c19", "0x1cd78507094ed8f16221d82f3c039641f3bb9e9e"}
def q(xs, p):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")
# по tx: премия суммой (мульти-ликвидации в одной tx), чаевые одни
tx = {}
for r in rows:
    t = tx.setdefault(r["tx"], {**r, "prem_usd": 0.0, "repay_usd": 0.0, "n": 0})
    t["prem_usd"] += r["prem_usd"]; t["repay_usd"] += r["repay_usd"]; t["n"] += 1
T = list(tx.values())
for t in T:
    t["share"] = t["prio_usd"] / t["prem_usd"] if t["prem_usd"] > 0.01 else float("nan")
    t["contested"] = bool(t["lost"])
    t["lost_max_gwei"] = max((x["prio_gwei"] for x in t["lost"]), default=0.0)
L = []
P = lambda *a: L.append(" ".join(str(x) for x in a))
days = (d["head"] - d["start"]) * 0.2 / 86400
P(f"# Чаевые победителей Moonwell (Base) за {days:.1f} сут, блоки {d['start']}–{d['head']}, ETH ${d['eth_usd']:.0f}")
P(f"\nЛиквидаций {len(rows)}, tx {len(T)}, премия ${sum(t['prem_usd'] for t in T):,.0f}, "
  f"чаевые победителей ${sum(t['prio_usd'] for t in T):,.2f}, L1 ${sum(t['l1_usd'] for t in T):,.2f}")
P(f"Спорных tx (в блоке реверт на контракт-ликвидатор) {sum(t['contested'] for t in T)}; наших побед "
  f"{sum(t['from'].lower() in OURS for t in T)}")
good = [t for t in T if t["share"] == t["share"]]
def block(title, xs):
    if not xs: P(f"\n## {title}: нет"); return
    sh = [t["share"] for t in xs]; g = [t["prio_gwei"] for t in xs]
    P(f"\n## {title}: {len(xs)} tx, премия ${sum(t['prem_usd'] for t in xs):,.0f}")
    P(f"- доля премии на чаевые: p10 {q(sh,.1):.1%} · p25 {q(sh,.25):.1%} · медиана {q(sh,.5):.1%} · p75 {q(sh,.75):.1%} · p90 {q(sh,.9):.1%}")
    P(f"- приоритет, gwei: p10 {q(g,.1):.4f} · медиана {q(g,.5):.4f} · p90 {q(g,.9):.4f} · max {max(g):.3f}")
    P(f"- индекс в блоке: медиана {q([t['idx'] for t in xs],.5)} · доля idx≤3 {sum(t['idx']<=3 for t in xs)/len(xs):.0%}")
block("Все", good)
block("Спорные (были проигравшие в блоке)", [t for t in good if t["contested"]])
block("Бесспорные", [t for t in good if not t["contested"]])
P("\n## По размеру премии")
for lo, hi in ((0, 2), (2, 5), (5, 20), (20, 100), (100, 1e12)):
    xs = [t for t in good if lo <= t["prem_usd"] < hi]
    if xs:
        sh = [t["share"] for t in xs]
        P(f"- ${lo}–{hi if hi < 1e12 else '∞'}: {len(xs)} tx, спорных {sum(t['contested'] for t in xs)}; доля медиана "
          f"{q(sh,.5):.1%}, p75 {q(sh,.75):.1%}, p90 {q(sh,.9):.1%}; приоритет медиана {q([t['prio_gwei'] for t in xs],.5):.4f} gwei")
P("\n## Спорные: победитель против лучшего проигравшего (gwei приоритета)")
cs = [t for t in good if t["contested"]]
ratio = [t["prio_gwei"] / t["lost_max_gwei"] for t in cs if t["lost_max_gwei"] > 0]
beat = sum(t["prio_gwei"] > t["lost_max_gwei"] for t in cs)
P(f"- победитель дороже лучшего проигравшего в {beat}/{len(cs)}; отношение победитель/проигравший: медиана {q(ratio,.5):.2f}, p25 {q(ratio,.25):.2f}")
P(f"- проигравшие по индексу: позже победителя {sum(all(x['idx']>t['idx'] for x in t['lost']) for t in cs)}/{len(cs)}")
P("\n## Кто берёт (to контракта): tx, премия, медиана доли, медиана gwei")
by = defaultdict(list)
for t in good: by[t["to"]].append(t)
for to, xs in sorted(by.items(), key=lambda kv: -sum(t["prem_usd"] for t in kv[1]))[:12]:
    P(f"- {to[:10]} {len(xs)} tx, ${sum(t['prem_usd'] for t in xs):,.0f}, доля {q([t['share'] for t in xs],.5):.1%}, "
      f"{q([t['prio_gwei'] for t in xs],.5):.4f} gwei, спорных {sum(t['contested'] for t in xs)}")
P("\n## Наши проигрыши в окне (наши реверты в блоках ликвидаций)")
ol = [(t, x) for t in T for x in t["lost"] if x["from"].lower() in OURS]
for t, x in ol[:20]:
    P(f"- блок {t['blk']}: мы idx {x['idx']} {x['prio_gwei']:.4f} gwei vs победитель idx {t['idx']} {t['prio_gwei']:.4f} gwei "
      f"(доля {t['share']:.1%}, премия ${t['prem_usd']:.2f})")
# что бы дала наша доля: при доле s мы дороже победителя в скольких спорных
P("\n## Если платить долю s премии — в скольких спорных tx мы дороже победителя (по gwei на его газ)")
for s in (0.05, 0.1, 0.15, 0.2, 0.3, 0.4, 0.5, 0.7):
    win = sum(s >= t["share"] for t in cs)
    P(f"- s={s:.0%}: ≥ победителя в {win}/{len(cs)} спорных ({win/len(cs):.0%})" if cs else f"- s={s:.0%}: —")
open(sys.argv[2], "w").write("\n".join(L) + "\n")
print("\n".join(L))
