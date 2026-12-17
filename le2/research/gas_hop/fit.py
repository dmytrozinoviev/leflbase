"""3б (17.12): подгонка газа ноги роутера gas = a + b·тики по площадкам из вывода `contracts/test/GasHop.fork.t.sol`.
    python3 research/gas_hop/fit.py research/gas_hop/run.log
Печатает по площадке: n, a, b (МНК), факт ÷ модель (min / p50 / max) и то же для модели роутера `dex/router.py` GAS_HOP.
Контроль метода — uniswap и slipstreamN против калибровки G18 (реплей пролива)."""
import sys
from collections import defaultdict

ROUTER = {"uniswap": (101_000, 24_000), "pancake": (325_000, 32_000)}      # ⚠ модель ДО калибровки 17.12 (сравнение «было»); действующая — dex/router.py GAS_HOP
DEFAULT = (306_000, 63_000)


def q(xs, f):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(f * len(xs)))] if xs else float("nan")


rows, fails = defaultdict(list), defaultdict(int)
for line in open(sys.argv[1]):
    w = line.split()
    if "GASHOP_FAIL" in w:
        fails[w[w.index("GASHOP_FAIL") + 1]] += 1
    elif "GASHOP" in w:
        i = w.index("GASHOP")
        venue, pool, _dir, frac, gas, ticks = w[i + 1:i + 7]
        rows[venue].append((int(ticks), int(gas), pool))
for v, rs in sorted(rows.items()):
    n = len(rs)
    mx = sum(t for t, _, _ in rs) / n
    my = sum(g for _, g, _ in rs) / n
    sxx = sum((t - mx) ** 2 for t, _, _ in rs)
    b = sum((t - mx) * (g - my) for t, g, _ in rs) / sxx if sxx else 0.0
    a = my - b * mx
    fit = [g / (a + b * t) for t, g, _ in rs]
    ra, rb = ROUTER.get(v, DEFAULT)
    old = [g / (ra + rb * t) for t, g, _ in rs]
    print(f"{v:12s} n {n:3d} (пулов {len({p for *_, p in rs})}, сбоев {fails[v]}) тики p50/max {q([t for t, _, _ in rs], .5)}/"
          f"{max(t for t, _, _ in rs)}  a {a / 1e3:6.1f}k  b {b / 1e3:5.1f}k/тик  газ p50 {q([g for _, g, _ in rs], .5) / 1e3:.0f}k"
          f"  факт/модель {min(fit):.2f}/{q(fit, .5):.2f}/{max(fit):.2f}  против роутера {min(old):.2f}/{q(old, .5):.2f}/{max(old):.2f}")
