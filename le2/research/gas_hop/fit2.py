"""3б (17.12 вечер): подгонка газа ноги gas = a + b·тики + c·слова по площадкам из вывода GasHop с тиком до/после.
    python3 research/gas_hop/fit2.py research/gas_hop/run_all.log [max_move=0.04]
Строка лога: `GASHOP venue pool dir frac gas ticks t0 t1 spacing`. Слова — 256-тиковые слова битовой карты (в шагах
spacing), которые прошёл своп: на каждое пустое слово цикл свопа делает лишний шаг (17.12: газ рос с объёмом при тех же
тиках). Рабочая зона роутера — сдвиг цены ≤ max_move (`[dex]`/router max_move 4%): строки вне неё печатаются отдельно и
в подгонку не идут. В конце — пулы, у которых в рабочей зоне факт ÷ модель > 1.35 (лимит ×1.35 их не покрывает)."""
import math
import sys
from collections import defaultdict

MAX_MOVE = float(sys.argv[2]) if len(sys.argv) > 2 else 0.04
DT_MAX = math.log(1 / (1 - MAX_MOVE)) / math.log(1.0001)          # тиков на сдвиг цены MAX_MOVE


def word(t: int, sp: int) -> int:
    return (t // sp) >> 8                                         # // — пол и для отрицательных, как в пуле


def lstsq3(rows):
    """МНК gas = a + b·x + c·y (нормальные уравнения 3×3, без numpy)."""
    n = len(rows)
    sx = sum(r[0] for r in rows); sy = sum(r[1] for r in rows); sg = sum(r[2] for r in rows)
    sxx = sum(r[0] ** 2 for r in rows); syy = sum(r[1] ** 2 for r in rows); sxy = sum(r[0] * r[1] for r in rows)
    sxg = sum(r[0] * r[2] for r in rows); syg = sum(r[1] * r[2] for r in rows)
    m = [[n, sx, sy, sg], [sx, sxx, sxy, sxg], [sy, sxy, syy, syg]]
    for i in range(3):                                            # Гаусс с выбором ведущего
        k = max(range(i, 3), key=lambda r: abs(m[r][i]))
        m[i], m[k] = m[k], m[i]
        if abs(m[i][i]) < 1e-9:
            return None
        for r in range(3):
            if r != i:
                f = m[r][i] / m[i][i]
                m[r] = [m[r][j] - f * m[i][j] for j in range(4)]
    return [m[i][3] / m[i][i] for i in range(3)]


def q(xs, f):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(f * len(xs)))] if xs else float("nan")


rows, out_zone, fails = defaultdict(list), defaultdict(int), defaultdict(int)
for line in open(sys.argv[1]):
    w = line.split()
    if "GASHOP_FAIL" in w:
        fails[w[w.index("GASHOP_FAIL") + 1]] += 1
        continue
    if "GASHOP" not in w:
        continue
    i = w.index("GASHOP")
    if len(w) < i + 10:
        continue                                                  # старый формат без t0/t1
    venue, pool, _d, frac, gas, ticks, t0, t1, sp = w[i + 1:i + 10]
    t0, t1, sp = int(t0), int(t1), max(1, int(sp))
    r = (int(ticks), abs(word(t1, sp) - word(t0, sp)), int(gas), pool.lower(), int(frac), abs(t1 - t0))
    if abs(t1 - t0) > DT_MAX:
        out_zone[venue] += 1
    else:
        rows[venue].append(r)

model = {}
print(f"рабочая зона: сдвиг ≤ {MAX_MOVE:.0%} (|Δtick| ≤ {DT_MAX:.0f})")
for v, rs in sorted(rows.items()):
    fit = lstsq3([(t, wd, g) for t, wd, g, *_ in rs])
    if fit is None:
        print(f"{v:12s} n {len(rs)} — вырожденно")
        continue
    a, b, c = fit
    ratio = [g / max(1.0, a + b * t + c * wd) for t, wd, g, *_ in rs]
    model[v] = (a, b, c)
    print(f"{v:12s} n {len(rs):4d} (пулов {len({r[3] for r in rs})}, вне зоны {out_zone[v]}, сбоев {fails[v]})  "
          f"a {a / 1e3:6.1f}k  b {b / 1e3:5.1f}k/тик  c {c / 1e3:5.1f}k/слово  факт/модель "
          f"{min(ratio):.2f}/{q(ratio, .5):.2f}/{q(ratio, .9):.2f}/{max(ratio):.2f} (min/p50/p90/max)")

print("\nпулы с факт/модель > 1.35 в рабочей зоне (площадка, пул, худшее отношение, газ, тики, слова, доля б.п.):")
bad = []
for v, rs in rows.items():
    if v not in model:
        continue
    a, b, c = model[v]
    by = defaultdict(list)
    for t, wd, g, p, f, _dt in rs:
        by[p].append((g / max(1.0, a + b * t + c * wd), g, t, wd, f))
    for p, xs in by.items():
        worst = max(xs)
        if worst[0] > 1.35:
            bad.append((worst[0], v, p, worst))
for r, v, p, (_, g, t, wd, f) in sorted(bad, reverse=True):
    print(f"  {r:6.2f} {v:11s} {p} газ {g / 1e3:.0f}k тиков {t} слов {wd} доля {f}")
print(f"всего {len(bad)}")
