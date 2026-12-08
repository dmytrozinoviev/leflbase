#!/usr/bin/env python3
"""Разбор MW-CRASH (mw_crash_stress.py): деньги краха по классам фидов залога, с кэшем рынка и флешем Morpho.

    python3 scripts/mw_crash_report.py probe.jsonl

Колонки по классу залога (через какой фид приходит цена, открывающая позицию):
  n / долг — новые ликвидные; спрос — премия первого выстрела без ограничения кэша; кэш — с кэшем рынка залога,
  общим на всех (жадно по премии, кэш в цене шока); флеш✗ — позиций, где флеша Morpho на погашение нет;
  платный — ликвидатору на платном пути (30% излишка), только залог на обёртке.
"""
import json
import sys
from collections import defaultdict

CLS = ["ocr2_wrapper", "dual_wrapper", "composite", "unknown"]
SHORT = {"ocr2_wrapper": "OCR2-обёртка (MW-L)", "dual_wrapper": "Dual-обёртка", "composite": "композит LST/LBTC",
         "unknown": "не определён"}


def main():
    meta, base, scen = None, None, []
    for line in open(sys.argv[1]):
        r = json.loads(line)
        if r["kind"] == "meta":
            meta = r
        elif r["kind"] == "baseline":
            base = r
        elif r["kind"] == "scenario":
            scen.append(r)
    if not meta:
        print("нет meta — пробник не дошёл до рынков")
        return
    mk = {m["m"]: m for m in meta["markets"]}
    print(f"MW-CRASH — книга Moonwell на блоке {meta['block']}: позиций {meta['accounts']}, "
          f"CF закрытия {meta['close_factor']}, LI {meta['li']}")
    if base:
        print(f"сейчас уже в shortfall: {base['underwater']} (долг ${base['underwater_debt_usd']:,.0f}) — "
              f"в шоках не считаются (плохой долг / пыль)")
    print("\nрынки залога: класс фида, кэш, флеш Morpho:")
    for m in sorted(meta["markets"], key=lambda x: -x["cash_usd"]):
        if m["group"] == "stable" and m["cash_usd"] < 1000:
            continue
        print(f"  {m['sym']:<8} {m['group']:<6} {m['class']:<13} кэш ${m['cash_usd']:>12,.0f}  флеш ${m['flash_usd']:>14,.0f}")

    for s in scen:
        rows = s["rows"]
        drop = s["drop"]
        if not rows:
            print(f"\n{s['scen']} −{drop}%: новых ликвидных 0")
            continue
        # кэш общий на рынок залога: жадно по премии спроса
        by_coll = defaultdict(list)
        for x in rows:
            by_coll[x["coll_m"]].append(x)
        cash_prem = {}
        for m, xs in by_coll.items():
            g = mk[m]["group"]
            k = drop if g in ("eth", "btc") else (min(1.5 * drop, 80) if g == "alt" and s["scen"] == "all" else 0)
            left = mk[m]["cash_usd"] * (100 - k) / 100
            for x in sorted(xs, key=lambda y: -y["prem_demand_usd"]):
                need = x["repay_demand_usd"] + x["prem_demand_usd"]
                f = 1.0 if need <= left else (left / need if need > 0 else 0)
                left = max(0.0, left - need * f)
                cash_prem[x["a"] + x["coll_m"]] = x["prem_demand_usd"] * f
        agg = {c: defaultdict(float) for c in CLS}
        for x in rows:
            c = x["coll_class"] if x["coll_class"] in agg else "unknown"
            a = agg[c]
            a["n"] += 1
            a["debt"] += x["debt_usd"]
            a["demand"] += x["prem_demand_usd"]
            a["cash"] += cash_prem.get(x["a"] + x["coll_m"], 0) if x["flash_ok"] else 0
            a["noflash"] += 0 if x["flash_ok"] else 1
            a["paid"] += x["paid_usd"]
        tot_d = sum(a["demand"] for a in agg.values())
        tot_c = sum(a["cash"] for a in agg.values())
        print(f"\n{s['scen']} −{drop}%{' (альты −' + str(min(1.5 * drop, 80)) + '%)' if s['scen'] == 'all' else ''}: "
              f"новых ликвидных {len(rows)}, премия спроса ${tot_d:,.0f}, взять можно (кэш+флеш) ${tot_c:,.0f}")
        for c in CLS:
            a = agg[c]
            if not a["n"]:
                continue
            print(f"  {SHORT[c]:<20} n={int(a['n']):>4} долг ${a['debt']:>11,.0f}  спрос ${a['demand']:>9,.0f}  "
                  f"кэш+флеш ${a['cash']:>9,.0f}  флеш✗ {int(a['noflash'])}  платный ${a['paid']:>8,.0f}")

    pick = [s for s in scen if s["scen"] == "majors" and s["drop"] == 20]
    if pick and pick[0]["rows"]:
        print("\nтоп-10 позиций, majors −20% (по премии спроса):")
        for x in sorted(pick[0]["rows"], key=lambda y: -y["prem_demand_usd"])[:10]:
            print(f"  {x['a'][:10]} {x['loan']}→{x['coll']:<7} {x['coll_class']:<13} долг ${x['debt_usd']:>10,.0f} "
                  f"спрос ${x['prem_demand_usd']:>8,.0f} с кэшем ${x['prem_usd']:>8,.0f} лимит {x['limit']} "
                  f"флеш {'✓' if x['flash_ok'] else '✗'}")


if __name__ == "__main__":
    main()
