#!/usr/bin/env python3
"""G8 Gnosis: кто стоит у границы HF = 1 в Aave V3 Gnosis и какое движение цены их ликвидирует.

Вход — книга `_p2/scripts/g4_book.py` (getUserAccountData + балансы aToken / variableDebt, цены AaveOracle,
калибровка k = HF·долг / Σ(залог·цена·LT) ловит e-mode). Для каждой позиции и каждого ценового фактора по
отдельности ищется сдвиг r, при котором HF = k·Σ залог·LT·m / Σ долг·m падает до 1 (m = 1 + r для активов
фактора, иначе 1). Факторы: ETH (WETH, wstETH — wstETH/ETH считаем неподвижным), GNO, EUR (EURe), DAI (sDAI, WXDAI —
фид DAI/USD против USDC / USDC.e; курс sDAI считаем неподвижным).
Премия при достижении: долг × close factor (50%, 100% при HF < 0.95) × бонус крупнейшего залога.

    python ms_g8_gnosis_hf.py --book g4.json.gz > g8_hf.txt
"""
import argparse, gzip, json
from collections import defaultdict

FACT = {"WETH": "ETH", "wstETH": "ETH", "GNO": "GNO", "EURe": "EUR", "sDAI": "DAI", "WXDAI": "DAI"}  # DAI = DAI/USD против USDC
POOL = "Aave V3 Gnosis Market 0xb50201"
BUCKETS = (1.02, 1.05, 1.1, 1.2, 1.5)


def hf_at(p, f, r):
    m = lambda s: 1 + r if FACT.get(s) == f else 1   # noqa: E731
    W = sum(v * lt * m(s) for s, v, lt, _ in p["coll"])
    D = sum(v * m(s) for s, v in p["debt"])
    return p["k"] * W / D if D else 9e9


def move_to_liq(p, f):
    """Наименьший |r| ∈ (−0.95, +3], при котором HF ≤ 1 от одного фактора; None — фактор не двигает HF вниз."""
    if not any(FACT.get(s) == f for s, *_ in p["coll"]) and not any(FACT.get(s) == f for s, _ in p["debt"]):
        return None
    for lo, hi in ((0.0, -0.95), (0.0, 3.0)):        # сначала падение, потом рост
        if hf_at(p, f, hi) > 1:
            continue
        a, b = lo, hi
        for _ in range(60):
            c = (a + b) / 2
            a, b = (c, b) if hf_at(p, f, c) > 1 else (a, c)
        return b
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--book", required=True)
    ap.add_argument("--near", type=float, default=1.1)
    a = ap.parse_args()
    bk = json.load(gzip.open(a.book, "rt"))
    P = bk["aave"][POOL]
    for p in P:
        p["D"] = sum(v for _, v in p["debt"])
        p["C"] = sum(v for _, v, *_ in p["coll"])
        p["main"] = max(p["coll"], key=lambda x: x[1])[0] if p["coll"] else "—"
        p["bonus"] = max(p["coll"], key=lambda x: x[1])[3] if p["coll"] else 0
        p["mv"] = {f: move_to_liq(p, f) for f in ("ETH", "GNO", "EUR", "DAI")}
    tot = sum(p["D"] for p in P)
    print(f"G8 Aave V3 Gnosis — граница HF = 1, книга {bk['generated']}, блок {bk['head']:,}; позиций с долгом ≥ $20: {len(P)}, долг ${tot:,.0f}")
    print("\nпо HF (накопительно): n / долг / премия при входе в ликвидацию (CF 50%)")
    for b in BUCKETS:
        s = [p for p in P if p["hf"] < b]
        print(f"  HF < {b:<4}: {len(s):>3}  ${sum(p['D'] for p in s):>11,.0f}  ${sum(p['D'] * .5 * p['bonus'] for p in s):>8,.0f}")

    print("\nдолг по главному залогу, HF < 1.1 / всего:")
    by = defaultdict(lambda: [0, 0])
    for p in P:
        by[p["main"]][1] += p["D"]
        if p["hf"] < 1.1:
            by[p["main"]][0] += p["D"]
    for k_, (n, t) in sorted(by.items(), key=lambda x: -x[1][1]):
        print(f"  {k_:<8} ${n:>10,.0f} / ${t:>11,.0f}")

    print("\nкакой сдвиг одного фактора ликвидирует (накопительно, долг / премия CF 50%):")
    for f in ("ETH", "GNO", "EUR", "DAI"):
        cells = []
        for th in (0.01, 0.02, 0.05, 0.10, 0.15, 0.20, 0.30):
            s = [p for p in P if p["mv"][f] is not None and abs(p["mv"][f]) <= th]
            cells.append(f"{'±' if f in ('EUR', 'DAI') else '−'}{th:.0%}: ${sum(p['D'] for p in s) / 1e3:,.0f}k/${sum(p['D'] * .5 * p['bonus'] for p in s) / 1e3:,.1f}k")
        print(f"  {f}: " + " · ".join(cells))

    near = sorted((p for p in P if p["hf"] < a.near), key=lambda p: p["hf"])
    print(f"\nпозиции с HF < {a.near} ({len(near)}):")
    print(f"  {'заёмщик':<12} {'HF':>7} {'долг $':>10} {'залог $':>10}  e-mode  долг → залог;  сдвиг до HF=1: ETH / GNO / EUR / DAI")
    for p in near:
        mv = " / ".join("—" if p["mv"][f] is None else f"{p['mv'][f]:+.1%}" for f in ("ETH", "GNO", "EUR", "DAI"))
        d = ",".join(f"{s} {v:,.0f}" for s, v in sorted(p["debt"], key=lambda x: -x[1]))
        c = ",".join(f"{s} {v:,.0f}" for s, v, *_ in sorted(p["coll"], key=lambda x: -x[1]) if v > 1)
        print(f"  {p['user'][:12]} {p['hf']:7.4f} {p['D']:>10,.0f} {p['C']:>10,.0f}  {'да' if abs(p['k'] - 1) > .01 else 'нет':<6}  {d} → {c};  {mv}")


if __name__ == "__main__":
    main()
