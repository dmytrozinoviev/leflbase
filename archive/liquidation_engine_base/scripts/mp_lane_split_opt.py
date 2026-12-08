"""Перебор раскладки газа по 4 полосам Morpho: модель mp_lane_balance_replay.run на нескольких проливах (mp_proliv_fetch).
usage: mp_lane_split_opt.py scripts/mp_lane_balance_replay.py <сумма_ETH> <proliv1.json> [proliv2.json ...]
Шаг 0.0002, полоса >= 0.0004; печатает топ-10 по сумме чистыми и эталоны (LB2 30.10)."""
import sys
src = open(sys.argv[1]).read().split("\ntot = ")[0]
T = float(sys.argv[2]); files = sys.argv[3:]
models = []
for f in files:
    g = {"__name__": "x"}; sys.argv = ["x", f]; exec(src, g); models.append(g["run"])
step = 0.0002; n = round(T / step)
res = []
for a in range(n + 1):
    for b in range(0, min(a, n - a) + 1):
        for c in range(0, min(b, n - a - b) + 1):
            d = n - a - b - c
            if d > c or d < 2: continue
            lanes = [a * step, b * step, c * step, d * step]
            nets = [run(lanes, 0.35) for run in models]
            res.append((sum(w - g for w, _, g, _ in nets), lanes, [(round(w - g), nw) for w, nw, g, _ in nets]))
res.sort(key=lambda r: -r[0])
for r in res[:10]: print(round(r[0]), [round(x, 4) for x in r[1]], r[2])
for name, lanes in [("сейчас", [0.015867, 0.001877, 0.001256, 0.000794]), ("29.10 доля", [0.0111, 0.0044, 0.0023, 0.0020]), ("ровно", [T/4]*4)]:
    nets = [run(lanes, 0.35) for run in models]
    print(name, round(sum(w - g for w, _, g, _ in nets)), [(round(w - g), nw) for w, nw, g, _ in nets])
