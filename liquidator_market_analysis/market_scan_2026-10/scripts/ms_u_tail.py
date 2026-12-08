#!/usr/bin/env python3
"""U4/U5 (11.10): разбор по протоколу из уже собранного скана (без RPC).

U5 — хвост Base вне Atlas (Moonwell = compound_v2, Comet, Fluid, Euler): сегменты (atlas / oracle_in_tx по виду
оракула / open), чаевые и полная комиссия к премии, победители, по месяцам — был ли там OEV, который скан видит.
U4 — оценки, которым сводка «не верить» (Plasma Fluid, Sonic Silo V2, Berachain Dolomite): распределение
отношения залог/долг в $, источники цен, ошибки декода, топ событий с символами и decimals — откуда «поправка
98%»: кривые цены/decimals или настоящие события.

    python ms_u_tail.py --out out --chain 8453 --protocols compound_v2,comet,fluid,euler_v2
    python ms_u_tail.py --out out --chain 9745 --protocols fluid --diag
"""
import argparse, gzip, json, time
from collections import Counter, defaultdict


def q(l, p):
    l = sorted(l)
    return l[min(len(l) - 1, int(p * len(l)))] if l else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--chain", type=int, required=True)
    ap.add_argument("--protocols", required=True)
    ap.add_argument("--days", type=int, default=90, help="окно «текущего потока»")
    ap.add_argument("--diag", action="store_true", help="U4: разбор цен и decimals")
    a = ap.parse_args()
    d = json.load(gzip.open(f"{a.out}/{a.chain}.json.gz"))
    evs, now = d["events"], d["hi_ts"]
    print(f"{d['name']} ({a.chain}): событий {len(evs)}, окно {time.strftime('%F', time.gmtime(d['lo_ts'] or 0))} → "
          f"{time.strftime('%F', time.gmtime(now))}")
    for p in a.protocols.split(","):
        E = [e for e in evs if e["protocol"] == p]
        if not E:
            print(f"\n== {p}: событий нет")
            continue
        good = [e for e in E if (e.get("premium_usd") or 0) > 0]
        P = sum(e["premium_usd"] for e in good)
        r90 = [e for e in good if e["ts"] >= now - a.days * 86400]
        print(f"\n== {p}: событий {len(E)}, эмиттеров {len({e['emitter'] for e in E})}, ошибок декода "
              f"{sum(1 for e in E if e.get('decode_error'))}; премия (валовая, без чистки) ${P:,.0f}, за {a.days} дн "
              f"${sum(e['premium_usd'] for e in r90):,.0f}")
        seg = defaultdict(float)
        for e in good:
            k = e.get("segment") or "?"
            if k == "oracle_in_tx":
                k += ":" + str(e.get("oracle_kind"))
            seg[k] += e["premium_usd"]
        print("  сегменты (доля премии): " + ", ".join(f"{k} {v / P:.0%}" for k, v in sorted(seg.items(), key=lambda x: -x[1])))
        en = [e for e in good if e.get("fee_usd") is not None]
        if en:
            tip = sum(e.get("tip_usd") or 0 for e in en)
            fee = sum(e["fee_usd"] for e in en)
            pe = sum(e["premium_usd"] for e in en)
            print(f"  чаевые приоритета {tip / pe:.1%} премии, полная комиссия tx {fee / pe:.1%} (по {len(en)} событиям)")
        w = Counter()
        for e in good:
            w[e.get("tx_to") or "?"] += e["premium_usd"]
        print(f"  победителей {len(w)}; топ: " + ", ".join(f"{k[:10]} {v / P:.0%}" for k, v in w.most_common(5)))
        mon = defaultdict(float)
        for e in good:
            mon[time.strftime("%Y-%m", time.gmtime(e["ts"]))] += e["premium_usd"]
        print("  по месяцам: " + " ".join(f"{k[2:]}:{v / 1000:.1f}k" for k, v in sorted(mon.items())))
        if a.diag:
            rat = [e["coll_usd"] / e["debt_usd"] for e in E if e.get("coll_usd") and e.get("debt_usd")]
            ins = [x for x in rat if 0.85 <= x <= 1.35]
            print(f"  отношение залог/долг ($): n={len(rat)} p10 {q(rat, .1):.3g} p50 {q(rat, .5):.3g} p90 {q(rat, .9):.3g}; "
                  f"в [0.85, 1.35] — {len(ins) / max(1, len(rat)):.0%} событий")
            src = Counter((e.get("coll_px_src"), e.get("debt_px_src")) for e in E)
            print(f"  источники цен (залог, долг): {dict(src.most_common(6))}")
            pairs = defaultdict(lambda: [0, 0.0, []])
            for e in E:
                k = (e.get("coll_sym"), e.get("coll_dec"), e.get("debt_sym"), e.get("debt_dec"))
                pairs[k][0] += 1
                pairs[k][1] += max(0, e.get("premium_usd") or 0)
                if e.get("coll_usd") and e.get("debt_usd"):
                    pairs[k][2].append(e["coll_usd"] / e["debt_usd"])
            print("  пары (залог/dec → долг/dec): событий, «премия», медиана залог/долг:")
            for k, (n, pr, rr) in sorted(pairs.items(), key=lambda x: -x[1][1])[:12]:
                print(f"    {k[0]}/{k[1]} → {k[2]}/{k[3]}: {n:5}  ${pr:>14,.0f}  {q(rr, .5):.4g}")
            print("  топ-8 событий по «премии»:")
            for e in sorted(good, key=lambda e: -e["premium_usd"])[:8]:
                print(f"    {e['tx'][:12]} {time.strftime('%F', time.gmtime(e['ts']))} {e.get('coll_sym')} {int(e['coll_raw']) / 10 ** (e.get('coll_dec') or 18):.6g} "
                      f"(${e.get('coll_usd') or 0:,.0f}, {e.get('coll_px_src')}) → {e.get('debt_sym')} {int(e['debt_raw']) / 10 ** (e.get('debt_dec') or 18):.6g} "
                      f"(${e.get('debt_usd') or 0:,.0f}, {e.get('debt_px_src')}); эмиттер {e['emitter'][:10]}")


if __name__ == "__main__":
    main()
