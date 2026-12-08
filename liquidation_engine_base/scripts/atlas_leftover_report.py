"""ALS (07.11): разбор atlas_leftover_probe.py — есть ли деньги для одиночных VT6 по крупным остаткам Atlas.

Раунд = блок с ликвидацией внутри metacall Atlas. Для каждого раунда: что взял Atlas, что взяли отдельные tx ЗА metacall
в том же блоке (туда же ложатся наши условные tx), что взяли в N+1..N+2 (туда мы бы успели раньше).
Симуляция политики «одиночная условная tx на каждую цель с премией ≥ S, ставка = min(pct × приз / газ взятой, cap)»:
  цель взял Atlas → наша tx пустая (G_EMPTY газа по своей ставке);
  взяли за metacall в том же блоке со ставкой Tw → выигрываем, если наша ставка > Tw (секвенсер сортирует по ставке),
     иначе пустая;
  взяли только в N+1..N+2 → выигрываем (мы в блоке metacall);
  выигрыш = SWAP_KEEP × премия − G_TAKE газа по своей ставке.
Цели, которые не взял никто, в данных не видны — оценка снизу.

usage: atlas_leftover_report.py probe.jsonl   (только stdlib)
"""
import json
import sys
import time
from collections import defaultdict

G_TAKE = 1_100_000          # наша взятая одиночная (cbXRP 2322: 1 ликвидация + продажа залога 4 ногами = 1.11M)
G_EMPTY = 90_000            # пустая посадка (факт 73–181k)
SWAP_KEEP = 0.95            # премия за вычетом проскальзывания свапа
LATE_BLOCKS = 2


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * (len(xs) - 1) + 0.5))] if xs else 0.0


def main() -> int:
    rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
    rows = [r for r in rows if r.get("status") == 1]
    unpriced = sum(1 for r in rows if r["prem_usd"] is None)
    for r in rows:
        r["P"] = max(0.0, r["prem_usd"] or 0.0)
    by_block = defaultdict(list)
    for r in rows:
        by_block[r["block"]].append(r)
    rounds = []
    used = set()
    for bn in sorted(by_block):
        rs = by_block[bn]
        at = [r for r in rs if r["atlas"]]
        if not at:
            continue
        mi = min(r["idx"] for r in at)
        after = [r for r in rs if not r["atlas"] and r["idx"] > mi]
        before = [r for r in rs if not r["atlas"] and r["idx"] < mi]
        late = [r for b in range(bn + 1, bn + 1 + LATE_BLOCKS) for r in by_block.get(b, []) if not r["atlas"]]
        for r in rs + late:
            used.add(id(r))
        rounds.append(dict(block=bn, ts=at[0]["ts"], eth=at[0]["eth"], base=at[0]["base_gwei"], market=at[0]["market"],
                           atlas=at, after=after, before=before, late=late))
    other = [r for r in rows if id(r) not in used]
    s = lambda xs: sum(r["P"] for r in xs)
    days = defaultdict(lambda: defaultdict(float))
    for rd in rounds:
        d = time.strftime("%m-%d", time.gmtime(rd["ts"]))
        days[d]["rounds"] += 1
        days[d]["atlas"] += s(rd["atlas"])
        days[d]["after"] += s(rd["after"])
        days[d]["late"] += s(rd["late"])
        days[d]["before"] += s(rd["before"])
    for r in other:
        days[time.strftime("%m-%d", time.gmtime(r["ts"]))]["other"] += r["P"]
    t0 = time.strftime("%Y-%m-%d %H:%M", time.gmtime(min(r["ts"] for r in rows)))
    t1 = time.strftime("%Y-%m-%d %H:%M", time.gmtime(max(r["ts"] for r in rows)))
    print(f"ALS: Morpho Base {t0} → {t1} UTC; ликвидаций {len(rows)} (без цены {unpriced}); раундов Atlas {len(rounds)}")
    print(f"Премия: Atlas ${sum(s(x['atlas']) for x in rounds):,.0f} | за metacall в том же блоке "
          f"${sum(s(x['after']) for x in rounds):,.0f} | N+1..N+{LATE_BLOCKS} ${sum(s(x['late']) for x in rounds):,.0f} | "
          f"до metacall ${sum(s(x['before']) for x in rounds):,.0f} | вне раундов ${s(other):,.0f}")
    print("\nПо дням: раунды | Atlas | за metacall | N+1..2 | вне раундов")
    for d in sorted(days):
        v = days[d]
        print(f"  {d}: {int(v['rounds']):3} | ${v['atlas']:>9,.0f} | ${v['after']:>8,.0f} | ${v['late']:>7,.0f} | "
              f"${v['other']:>8,.0f}")
    buckets = [(0, 1), (1, 100), (100, 500), (500, 2000), (2000, 1e12)]
    print("\nРаунды по деньгам за metacall (тот же блок):")
    for lo, hi in buckets:
        xs = [x for x in rounds if lo <= s(x["after"]) < hi]
        print(f"  ${lo:,.0f}–{'∞' if hi > 1e11 else f'${hi:,.0f}'}: {len(xs)} раундов, ${sum(s(x['after']) for x in xs):,.0f}; "
              f"Atlas в них ${sum(s(x['atlas']) for x in xs):,.0f}")
    print("\nТоп-12 раундов по деньгам за metacall:")
    for x in sorted(rounds, key=lambda x: -s(x["after"]))[:12]:
        big = sorted(x["after"], key=lambda r: -r["P"])[:5]
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(x['ts']))} блок {x['block']} {x['market']}: Atlas "
              f"{len(x['atlas'])} шт ${s(x['atlas']):,.0f}; за ним {len(x['after'])} шт ${s(x['after']):,.0f} — "
              + ", ".join(f"${r['P']:,.0f}@{r['tip_gwei']:.0f}gw/{r['gas'] // 1000}k" for r in big))
    win = [r for x in rounds for r in x["after"] if r["P"] >= 100]
    if win:
        print(f"\nПобедители за metacall (цели ≥ $100, n={len(win)}): ставка p25/p50/p75/p90/max = "
              + "/".join(f"{q([r['tip_gwei'] for r in win], p):.0f}" for p in (.25, .5, .75, .9, 1.0))
              + f" gwei; газ p50 {q([r['gas'] for r in win], .5) / 1e3:.0f}k; их премия ${s(win):,.0f}, "
                f"газ ${sum(r['fee_usd'] for r in {r['tx']: r for r in win}.values()):,.0f}")
    print(f"\nСимуляция одиночных (G_TAKE {G_TAKE // 1000}k, пустая {G_EMPTY // 1000}k, свап ×{SWAP_KEEP}); "
          f"итог за период, $/сут; tx; взято; пустых; макс. ставка → баланс под tx (лимит 2M)")
    ndays = max(1.0, (max(r["ts"] for r in rows) - min(r["ts"] for r in rows)) / 86400)
    res = []
    for S in (100, 250, 500, 1000, 2000):
        for pct in (0.2, 0.35, 0.5):
            for cap in (50, 100, 200, 400):
                net = 0.0; n = w = e = 0; mx = 0.0; gain = 0.0
                for x in rounds:
                    eth, base = x["eth"], x["base"]
                    for r in x["atlas"] + x["after"] + x["late"]:
                        if r["P"] < S:
                            continue
                        tip = min(pct * r["P"] / eth / G_TAKE * 1e9, cap)
                        mx = max(mx, tip)
                        n += 1
                        took = (not r["atlas"]) and (r in x["late"] or tip > r["tip_gwei"])
                        if took:
                            w += 1
                            g = SWAP_KEEP * r["P"] - G_TAKE * (base + tip) * 1e-9 * eth
                            net += g; gain += g
                        else:
                            e += 1
                            net -= G_EMPTY * (base + tip) * 1e-9 * eth
                res.append((net, S, pct, cap, n, w, e, mx))
    for net, S, pct, cap, n, w, e, mx in sorted(res, reverse=True)[:12]:
        print(f"  S≥${S:<5} pct {pct:.2f} cap {cap:>3}: ${net:>9,.0f} (${net / ndays:,.0f}/сут) tx {n} взято {w} "
              f"пустых {e} макс {mx:.0f} gwei → {mx * 2e6 / 1e9:.3f} ETH")
    worst = min(res)
    print(f"  … худшая: S≥${worst[1]} pct {worst[2]} cap {worst[3]}: ${worst[0]:,.0f}")
    print("\nОговорки: цели, которые не взял никто, не видны (оценка снизу); ничья по ставке = проигрыш; "
          "баланс полос не ограничен; премия по оракулу рынка в блоке ликвидации.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
