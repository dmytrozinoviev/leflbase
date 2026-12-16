#!/bin/bash
# 16.12 G18: калибровка модели газа ног — реплей M1 N=30 с лимитом ×3 (все посадки), в строке газ каждого пула по
# трассе и пересечённые тики (`hops`); consume по залогу (решение владельца 16.12). Прошлый result.json — в prev/.
cd ~/research/le2_fork || exit 1
mkdir -p research/replay_0306/prev
cp -n research/replay_0306/result.json research/replay_0306/prev/result_full2_20261216.json 2>/dev/null
GASM=${GASM:-3} DATA=research/pour_0306_s2/data N=30 research/replay_0306/run.sh > research/replay_0306/run_g18cal.log 2>&1; rc=$?
echo "G18 калибровка: реплей M1 N=30, лимит ×${GASM:-3} (rc=$rc): $(grep ИТОГ research/replay_0306/run_g18cal.log)"
echo "ошибок стенда: $(grep -c "\"skip\": \"ошибка\"" research/replay_0306/run_g18cal.log)"
python3 - <<PY
import json, collections
d=json.load(open("research/replay_0306/result.json"))
by=collections.defaultdict(list)
for r in d["rows"]:
    if "skip" in r: print(r["tx"][:10], "—", r["skip"], (r.get("err") or "")[:60]); continue
    hs=r.get("hops") or []
    hg=sum(h.get("gas") or 0 for h in hs)
    print(r["tx"][:10], r.get("klass"), r.get("what"), "gas", r.get("gas"), "exp", r.get("gas_exp"), "вне пулов", (r.get("gas") or 0)-hg,
          " ".join(f'{h.get("venue")}:{h.get("gas")}/{h.get("ticks")}' for h in hs))
    for h in hs:
        if h.get("gas") is not None and h.get("ticks") is not None: by[h["venue"]].append((h["ticks"], h["gas"]))
print("по площадкам (n, газ p50, тики p50, МНК газ = a + b·тики):")
for v, xs in sorted(by.items()):
    n=len(xs); t=sorted(x for x,_ in xs); g=sorted(y for _,y in xs)
    mt=sum(t)/n; mg=sum(g)/n; vt=sum((x-mt)**2 for x,_ in xs)
    b=sum((x-mt)*(y-mg) for x,y in xs)/vt if vt else 0.0
    print(f"  {v}: n={n} газ p50 {g[n//2]} тики p50 {t[n//2]} a≈{mg-b*mt:.0f} b≈{b:.0f}")
PY
exit $rc
