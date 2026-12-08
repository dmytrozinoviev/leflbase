"""Общее для N0 (ИТОГ §0.4): площадки-кандидаты, расстояние → оценка RTT, макрорегион, сводки по весу.

RTT по прямой: свет в волокне ≈ 200 000 км/с, маршрут длиннее прямой в ≈ 1.5 раза →
RTT_ms ≈ 2 · км · 1.5 / 200 = км / 66.7. Это нижняя оценка для сравнения площадок между собой, не замер (замер — N1).
"""
import math
import collections

SITES = {  # площадки, где почасово арендуется ВМ / bare metal (N1 уточнит провайдера)
    'Helsinki (Hetzner, мы сейчас)': (60.17, 24.94),
    'Falkenstein (Hetzner)': (50.48, 12.37),
    'Frankfurt': (50.11, 8.68),
    'Amsterdam': (52.37, 4.90),
    'London': (51.51, -0.13),
    'Paris/Roubaix': (50.69, 3.17),
    'Warsaw': (52.23, 21.01),
    'Ashburn (us-east)': (39.04, -77.49),
    'New York': (40.71, -74.01),
    'Chicago': (41.88, -87.63),
    'Los Angeles': (34.05, -118.24),
    'Singapore': (1.35, 103.82),
    'Tokyo': (35.68, 139.69),
}


def km(a, b):
    (la1, lo1), (la2, lo2) = a, b
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = p2 - p1, math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def rtt_ms(a, b):
    return km(a, b) / 66.7


def macro(lat, lon):
    if lat is None or lon is None:
        return '?'
    if -30 <= lon <= 45 and lat > 34:
        return 'Европа'
    if lon < -30:
        return 'Сев. Америка: восток' if lon > -95 else 'Сев. Америка: центр/запад'
    if lon > 60:
        return 'Азия/Океания'
    return 'прочее'


def wquant(pairs, q):
    """Взвешенный квантиль: pairs = [(значение, вес)]."""
    pairs = sorted(pairs)
    tot = sum(w for _, w in pairs)
    acc = 0
    for v, w in pairs:
        acc += w
        if acc >= q * tot:
            return v
    return pairs[-1][0] if pairs else None


def site_table(points, title, out):
    """points = [(lat, lon, вес)]; печатает по площадкам: взвешенный p50/p90 RTT и долю веса ≤ 10/25/50 мс."""
    tot = sum(w for *_, w in points) or 1
    out(f'\n── {title}: оценка RTT от площадки до лидеров (по весу; км/66.7, нижняя граница) ──')
    out(f'{"площадка":32} {"p50 мс":>7} {"p90 мс":>7} {"≤10 мс":>7} {"≤25 мс":>7} {"≤50 мс":>7}')
    rows = []
    for name, s in SITES.items():
        pr = [(rtt_ms(s, (la, lo)), w) for la, lo, w in points]
        f = lambda t: 100 * sum(w for r, w in pr if r <= t) / tot
        rows.append((wquant(pr, .5), name, wquant(pr, .9), f(10), f(25), f(50)))
    for p50, name, p90, a, b, c in sorted(rows):
        out(f'{name:32} {p50:7.1f} {p90:7.1f} {a:6.1f}% {b:6.1f}% {c:6.1f}%')
    return sorted(rows)


def share_table(items, key, weight, title, out, top=15):
    c = collections.Counter()
    n = collections.Counter()
    for it in items:
        c[key(it)] += weight(it)
        n[key(it)] += 1
    tot = sum(c.values()) or 1
    out(f'\n── {title} ──')
    for k, w in c.most_common(top):
        out(f'  {str(k)[:44]:44} {100 * w / tot:6.1f}%   ({n[k]})')
    return c
