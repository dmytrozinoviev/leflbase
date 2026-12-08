"""LEFT2 (13.11): сетка ставки против «подметальщиков» — первая пачка остатков меньше и с большей долей приза.

Модель как в left_replay_sim.py (наша цепочка — в блоке Atlas по своей ставке; чужие tx блока Atlas со ставкой выше — раньше нас;
страж — самая мелкая цель пачки; окупаемость: приз ≥ 2 × лимит × 0.5 × ставка), плюс:
  первая пачка — FIRST целей с долей PCT_FIRST, остальные — пачками по CHUNK с долей PCT_REST;
  ставка = доля × приз пачки / (лимит × 0.625) (как в коде: _tip_gas с V6_VT_LEFT_TIP_GAS_FRAC 0.5 / gas_scale 0.8),
  потолок — баланс полосы × 0.9 / лимит.
Ночь: зона LEFT = цели ранга > 30 (как в коде); при Atlas < 30 первые 30 − n_atlas остатков вне зоны.
Стресс: ставки чужих в блоке Atlas × STRESS.

usage: left_replay_grid.py left_rounds.jsonl night_all.jsonl
"""
import json
import sys

ETH = 2214.0
BASE = 0.005
KEEP = 0.95
G0, G1 = 250_000, 75_000


def lim(n: int) -> int:
    return int(0.8 * (500_000 + 60_000 * n) + 1.3 * 400_000)


def sim(rounds, first, pct_first, chunk, pct_rest, bal=0.20, maxn=40, minp=5.0, payback=2.0, stress=1.0):
    net = won_t = gas_t = 0.0
    for r in rounds:
        left = [t for t in r["left"] if "tx" in t]
        tg = sorted([t for t in left if t["prize"] >= minp], key=lambda t: -t["prize"])[:maxn]
        chunks = ([tg[:first]] if first > 0 else []) + [tg[i:i + chunk] for i in range(max(0, first), len(tg), chunk)]
        chunks = [c for c in chunks if c]
        taken = set()
        for k, ch in enumerate(chunks):
            p = sum(t["prize"] for t in ch)
            L = lim(len(ch))
            pct = pct_first if k == 0 else pct_rest
            tip = min(pct * p / ETH * 1e9 / (L * 0.625), bal * 0.9 * 1e9 / L - 4 * BASE)
            if p < payback * L * 0.5 * (tip + BASE) / 1e9 * ETH:
                break
            before = {t["borrower"] for t in left if t["blk"] == r["blk"] and t["tip_gwei"] * stress > tip}
            if ch[-1]["borrower"] in before:
                break                                   # страж ложен — цепочка дальше стоит
            won = [t for t in ch if t["borrower"] not in before and t["borrower"] not in taken]
            taken |= {t["borrower"] for t in won}
            gas = (G0 + G1 * len(won)) * (tip + BASE) / 1e9 * ETH
            w = KEEP * sum(t["prize"] for t in won)
            net += w - gas
            won_t += w
            gas_t += gas
    return net, won_t, gas_t


def night_scope(rows):
    out = []
    for r in rows:
        left = sorted(r["left"], key=lambda t: -t["prize"])
        rr = dict(r)
        rr["left"] = left[max(0, 30 - int(r["n_atlas"])):]
        out.append(rr)
    return out


def main() -> int:
    week = [json.loads(x) for x in open(sys.argv[1], encoding="utf-8") if x.strip()]
    night = night_scope([json.loads(x) for x in open(sys.argv[2], encoding="utf-8") if x.strip()])
    base = (sim(week, 0, 0.35, 8, 0.35), sim(night, 0, 0.35, 8, 0.35), sim(week, 0, 0.35, 8, 0.35, stress=1.5))
    print(f"текущий код (8×0.35): 7 сут ${base[0][0]:,.0f} | ночь ${base[1][0]:,.0f} | стресс ×1.5 ${base[2][0]:,.0f}")
    res = []
    for first in (1, 2, 3, 4, 6, 8):
        for pf in (0.35, 0.45, 0.55, 0.6):
            for chunk in (4, 6, 8):
                for pr in (0.2, 0.3, 0.35, 0.45):
                    a = sim(week, first, pf, chunk, pr)[0]
                    b = sim(night, first, pf, chunk, pr)[0]
                    c = sim(week, first, pf, chunk, pr, stress=1.5)[0]
                    res.append((a + b, a, b, c, first, pf, chunk, pr))
    res.sort(reverse=True)
    print("\nлучшие (7 сут + ночь): first pct_first chunk pct_rest → 7 сут | ночь | стресс")
    for s, a, b, c, f, pf, ch, pr in res[:15]:
        print(f"  {f} {pf:.2f} {ch} {pr:.2f} → ${a:,.0f} | ${b:,.0f} | ${c:,.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
