"""18.12: модель газа ноги роутера `dex/router.py` — gas = (a + [тики ≥ 1]·cross + b·тики) × gas_k пула.
    python3 research/gas_hop/fit3.py research/gas_hop/run_all.log [hops.json] [--write]
run_all.log — вывод GasHop (форк, pylnist ~/research/le2_fork/research/gas_hop/run_all.log, блок 71580760);
hops.json — реальные хопы посадок из реплеев (`[[venue, pool, ticks, gas], …]`, rows[].hops из result.json реплеев) —
контроль на факте. a и b — прежние (`GAS_HOP`: G18 по трассам реплея + медианы форка 17.12); cross — p90 остатка
факт − (a + b·тики) по свопам рабочей зоны (сдвиг ≤ 4%) с тиками ≥ 1; gas_k — пулы, где форк ÷ FORK_BIAS выше модели
больше чем на K_MIN (худшее отношение, вверх до 0.05). --write — вписать gas_k в networks/base/pools.json.
Почему не «b по p90»: в форке почти все свопы с 0–2 тиками, p90 наклона ловит разовую плату первого пересечения и
завышает газ реальных посадок с 5–50 тиками ×2–3 (slipstreamN 11 тиков: факт 992k, модель была бы 3.3M)."""
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dex.router import GAS_CROSS, GAS_HOP, GAS_HOP_DEFAULT as DEFAULT  # noqa: E402 — a, b — из роутера (не копия)
MAX_MOVE, FORK_BIAS, K_MIN = 0.04, 1.06, 1.10
DT_MAX = math.log(1 / (1 - MAX_MOVE)) / math.log(1.0001)


def q(xs, f):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(f * len(xs)))]


rows = defaultdict(list)
for line in open(sys.argv[1]):
    w = line.split()
    if "GASHOP" not in w:
        continue
    i = w.index("GASHOP")
    if len(w) < i + 10:
        continue
    venue, pool, _d, _frac, gas, ticks, t0, t1, _sp = w[i + 1:i + 10]
    if abs(int(t1) - int(t0)) <= DT_MAX:
        rows[venue].append((int(ticks), int(gas), pool.lower()))

cross = {}
for v, rs in rows.items():
    a, b = GAS_HOP.get(v, DEFAULT)
    r = [g - a - b * t for t, g, _ in rs if t >= 1]
    cross[v] = max(0, int(round(q(r, .9), -3))) if r else GAS_CROSS.get(v, 0)   # нет свопов с тиками — как в роутере
print("cross (p90 доплаты за первое пересечение):", dict(sorted(cross.items())))
if any(GAS_CROSS.get(v) != c for v, c in cross.items() if v in GAS_CROSS):
    print("⚠ расходится с dex/router.py GAS_CROSS:", {v: (GAS_CROSS.get(v), c) for v, c in cross.items()})


def model(v, t, k=1.0):
    a, b = GAS_HOP.get(v, DEFAULT)
    return k * (a + (cross.get(v, 0) + b * t if t else 0))


ks = {}
for v, rs in sorted(rows.items()):
    by = defaultdict(list)
    for t, g, p in rs:
        by[p].append(g / FORK_BIAS / model(v, t))
    for p, xs in by.items():
        if max(xs) > K_MIN:
            ks[p] = math.ceil(max(xs) * 20 - 1e-9) / 20
    rat = [g / model(v, t, ks.get(p, 1.0)) for t, g, p in rs]
    print(f"{v:12s} n {len(rs):4d} форк факт/модель с gas_k: p50 {q(rat, .5):.2f} p90 {q(rat, .9):.2f} max {max(rat):.2f}")
print(f"gas_k: {len(ks)} пулов {dict(sorted(Counter(ks.values()).items()))}")

args = [a for a in sys.argv[2:] if a != "--write"]
if args:
    hops = {tuple(h) for h in json.load(open(args[0]))}
    rr = sorted(g / model(v, t, ks.get(p.lower(), 1.0)) for v, p, t, g in hops)
    print(f"реальные посадки ({len(rr)} хопов): факт/модель min {rr[0]:.2f} p50 {rr[len(rr) // 2]:.2f} max {rr[-1]:.2f}")
if "--write" in sys.argv:
    path = Path(__file__).resolve().parents[2] / "networks" / "base" / "pools.json"
    table = json.loads(path.read_text())
    for e in table:
        e.pop("gas_k", None)
        if e["pool"].lower() in ks:
            e["gas_k"] = ks[e["pool"].lower()]
    path.write_text("[\n" + ",\n".join(json.dumps(e) for e in table) + "\n]\n")
    print("pools.json: gas_k вписан")
