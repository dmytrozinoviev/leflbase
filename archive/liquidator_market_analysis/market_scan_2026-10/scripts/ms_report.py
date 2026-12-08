#!/usr/bin/env python3
"""Фаза 1 — сводка скана ms_scan.py: рейтинг «сеть × протокол» по открытой премии за 365 сут.

Ключ рынка — (сеть, семейство, эмиттер-группа): для Aave/Comet/Fluid/Euler/Silo/Compound-v2 эмиттер = пул/хранилище;
для Aave форки различаются адресом пула. Колонки: события, валовая премия (> 0), доли atlas / oracle_in_tx / open,
открытая премия, победителей и доля лидера, медиана комиссии tx и чаевых в $ и их доля от премии (K2),
активных месяцев (≥ $100 открытой) и доля топ-3 дней (насколько всё в крахах).

v2 (09.10, п. 1.3–1.4 README §12.1): если есть <out>/bonus.json (ms_bonus.py) — вторая таблица «по протоколу»:
премия = долг · ставка из контракта (без ставки — чистка DefiLlama, доля таких — колонка «llama%»), и K2 по
ПОЛНОЙ комиссии tx победителя (не только чаевым): Σкомиссия / Σпремия и медиана по корзинам приза.

    python ms_report.py --out ms_out [--min-open 300]
"""
import argparse
import glob
import os
import gzip
import json
import statistics
import sys
import time
from collections import Counter, defaultdict

LO, HI, BONUS_DEFAULT = 0.85, 1.35, 0.07
BUCKETS = ((1, 100), (100, 1000), (1000, 10000), (10000, float("inf")))


def clean(chains):
    """Премия «чистая»: залог/долг вне [LO, HI] — не бонус, а сбой оценки (часовая цена DefiLlama в крах 10.10.2025
    21:19 — залог по цене до обвала; займ в том же активе у Silo V2 — залог взят из парного silo). Такие события
    переоцениваются как долг × медианный бонус своего рынка (по событиям в диапазоне), исходное — premium_raw."""
    for d in chains:
        groups = defaultdict(list)
        for e in d["events"]:
            groups[(e["protocol"], e["emitter"])].append(e)
        for g in groups.values():
            ok = [e["coll_usd"] / e["debt_usd"] - 1 for e in g
                  if e.get("coll_usd") and (e.get("debt_usd") or 0) > 1 and LO <= e["coll_usd"] / e["debt_usd"] <= HI]
            bonus = statistics.median(ok) if len(ok) >= 5 else BONUS_DEFAULT
            for e in g:
                e["premium_raw"] = e.get("premium_usd")
                if e.get("premium_usd") is None or not (e.get("debt_usd") or 0) > 0:
                    continue
                r = e["coll_usd"] / e["debt_usd"]
                if not LO <= r <= HI:
                    e["premium_usd"] = e["debt_usd"] * max(0.0, bonus)
                    e["adjusted"] = True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--min-open", type=float, default=300)
    a = ap.parse_args()
    chains = []
    for f in sorted(glob.glob(f"{a.out}/*.json.gz")):
        if f.endswith(".logs.json.gz") or not os.path.basename(f).split(".")[0].isdigit():   # ordering_* и пр.
            continue
        chains.append(json.load(gzip.open(f, "rt")))
    clean(chains)
    print(f"Фаза 1 — ликвидации по сетям за 365 сут (сгенерировано {time.strftime('%F %H:%M', time.gmtime())} UTC)")
    print("Премия валовая (залог·P − долг·P, DefiLlama/час). open = нет Atlas/SVR-разлока и апдейта оракула в той же tx.")
    print("Комиссия/чаевые — у победителей событий ≥ $1; доля = медиана (чаевые / премия).")
    print(f"Чистка: залог/долг вне [{LO}, {HI}] → долг × медианный бонус рынка (крах 10.10.2025 по часовой цене, "
          "Silo same-asset); «сырая» — до чистки, «попр.» — доля премии рынка из поправленных событий.\n")

    print("По сетям:")
    rows = []
    for d in chains:
        ev = d["events"]
        pos = [e for e in ev if (e.get("premium_usd") or 0) > 0]
        tot = sum(e["premium_usd"] for e in pos)
        op = sum(e["premium_usd"] for e in pos if e.get("segment") == "open")
        at = sum(e["premium_usd"] for e in pos if e.get("segment") == "atlas")
        oi = sum(e["premium_usd"] for e in pos if e.get("segment") == "oracle_in_tx")
        days = ((d["hi_ts"] - (d["lo_ts"] or d["hi_ts"])) / 86400) or 0
        drop_blocks = sum(b - a_ + 1 for a_, b, _ in d["drops"])
        raw = sum(e["premium_raw"] for e in ev if (e.get("premium_raw") or 0) > 0)
        print(f"  {d['name']:16} событий {len(ev):6}  сырая ${raw:>14,.0f}  валовая ${tot:>10,.0f}  open ${op:>10,.0f}  atlas ${at:>9,.0f}  "
              f"oracle_in_tx ${oi:>9,.0f}  окно {days:5.0f} сут  дропов {len(d['drops'])} ({drop_blocks:,} бл)"
              f"{'  ⚠ без истории логов' if d.get('young') else ''}")
        groups = defaultdict(list)
        for e in ev:
            groups[(e["protocol"], e["emitter"] if e["protocol"] != "morpho" else "morpho:" + e["emitter"])].append(e)
        for (proto, em), g in groups.items():
            gp = [e for e in g if (e.get("premium_usd") or 0) > 0]
            if not gp:
                continue
            o = [e for e in gp if e.get("segment") == "open"]
            osum = sum(e["premium_usd"] for e in o)
            win = Counter(e.get("tx_from") for e in o if e.get("tx_from"))
            wsum = defaultdict(float)
            for e in o:
                wsum[e.get("tx_from")] += e["premium_usd"]
            lead = max(wsum.values()) / osum if osum else 0
            fees = [e["fee_usd"] for e in o if e.get("fee_usd") is not None]
            tips = [e["tip_usd"] / e["premium_usd"] for e in o if e.get("tip_usd") is not None and e["premium_usd"] >= 1]
            by_m, by_d = defaultdict(float), defaultdict(float)
            for e in o:
                by_m[time.strftime("%Y-%m", time.gmtime(e["ts"]))] += e["premium_usd"]
                by_d[time.strftime("%Y-%m-%d", time.gmtime(e["ts"]))] += e["premium_usd"]
            top3 = sum(sorted(by_d.values(), reverse=True)[:3]) / osum if osum else 0
            pairs = Counter(f"{e.get('coll_sym')}/{e.get('debt_sym')}" for e in gp)
            rows.append({"chain": d["name"], "proto": proto, "emitter": em, "events": len(g),
                         "gross": sum(e["premium_usd"] for e in gp), "open": osum,
                         "atlas": sum(e["premium_usd"] for e in gp if e.get("segment") == "atlas"),
                         "oracle": sum(e["premium_usd"] for e in gp if e.get("segment") == "oracle_in_tx"),
                         "adj": sum(e["premium_usd"] for e in gp if e.get("adjusted")),
                         "winners": len(win), "lead": lead, "fee_med": statistics.median(fees) if fees else None,
                         "tip_share": statistics.median(tips) if tips else None,
                         "months": sum(1 for v in by_m.values() if v >= 100), "top3": top3,
                         "per_month": osum / max(1, days / 30.4), "pairs": pairs.most_common(3), "days": days})
    rows.sort(key=lambda r: -r["open"])
    print(f"\nРынки (сеть × протокол × пул) с открытой премией ≥ ${a.min_open:,.0f}, по убыванию:")
    print("  сеть             протокол     пул/хранилище  открыто,$  /мес,$  валовая,$  atlas%  ор.в tx%  побед  лидер  "
          "мес≥$100  топ3дн  комиссия$  чаевые/премия  попр.%  пары")
    for r in rows:
        if r["open"] < a.min_open:
            continue
        g = r["gross"] or 1
        fee = "—" if r["fee_med"] is None else "%.3f" % r["fee_med"]
        tip = "—" if r["tip_share"] is None else "%.1f%%" % (100 * r["tip_share"])
        print(f"  {r['chain']:16} {r['proto']:12} {r['emitter'][-12:]:>13} {r['open']:>10,.0f} {r['per_month']:>7,.0f} "
              f"{r['gross']:>10,.0f} {100 * r['atlas'] / g:6.0f} {100 * r['oracle'] / g:8.0f} {r['winners']:6} "
              f"{100 * r['lead']:5.0f}% {r['months']:8} {100 * r['top3']:6.0f}% {fee:>9} {tip:>13} {100 * r['adj'] / g:6.0f}  "
              + ", ".join(f"{p} x{n}" for p, n in r["pairs"]))
    json.dump(rows, open(f"{a.out}/report_rows.json", "w"), default=str)
    bp = os.path.join(a.out, "bonus.json")
    if os.path.exists(bp):
        proto_table(chains, json.load(open(bp)), a.min_open, a.out)


def proto_table(chains, bonus, min_open, out):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from ms_bonus import key
    print("\n\n=== По протоколу (п. 1.3): премия = долг · ставка из контракта; K2 по полной комиссии победителя (п. 1.4) ===")
    print("llama% — доля открытой премии без ставки протокола (fluid/silo/dolomite, нет ставки) — там чистка DefiLlama.")
    print("комиссия/премия: Σ по открытым событиям ≥ $1 и медиана в корзинах приза <$100 | $100–1k | $1k–10k | ≥$10k.\n")
    print("По сетям (по протоколу): open, Σкомиссия/Σпремия")
    rows = []
    for d in chains:
        br = bonus.get(str(d["chain"]), {})
        days = ((d["hi_ts"] - (d["lo_ts"] or d["hi_ts"])) / 86400) or 0
        for e in d["events"]:
            k = key(e)
            r = br.get(k) if k else None
            debt = e.get("debt_usd")
            e["prem_src"] = "llama"
            e["prem_proto"] = e.get("premium_usd")
            if r is not None and debt:
                pp = debt * r
                if e["protocol"] == "euler_v2" and e.get("premium_usd") is not None:
                    pp = min(max(e["premium_usd"], 0), pp)
                e["prem_proto"], e["prem_src"] = pp, "proto"
        op = [e for e in d["events"] if e.get("segment") == "open" and (e.get("prem_proto") or 0) > 0]
        tot = sum(e["prem_proto"] for e in op)
        big = [e for e in op if e["prem_proto"] >= 1 and e.get("fee_usd") is not None]
        fs = sum(e["fee_usd"] for e in big) / max(1e-9, sum(e["prem_proto"] for e in big))
        print(f"  {d['name']:16} open ${tot:>12,.0f}  комиссия/премия Σ {fs:6.1%}")
        groups = defaultdict(list)
        for e in op:
            groups[(e["protocol"], e["emitter"] if e["protocol"] != "morpho" else "morpho:" + e["emitter"])].append(e)
        for (proto, em), g in groups.items():
            osum = sum(e["prem_proto"] for e in g)
            by_m, by_d = defaultdict(float), defaultdict(float)
            for e in g:
                by_m[time.strftime("%Y-%m", time.gmtime(e["ts"]))] += e["prem_proto"]
                by_d[time.strftime("%Y-%m-%d", time.gmtime(e["ts"]))] += e["prem_proto"]
            fb = [e for e in g if e["prem_proto"] >= 1 and e.get("fee_usd") is not None]
            bk = []
            for lo_, hi_ in BUCKETS:
                xs = [e["fee_usd"] / e["prem_proto"] for e in fb if lo_ <= e["prem_proto"] < hi_]
                bk.append((statistics.median(xs), len(xs)) if xs else None)
            last90 = d["hi_ts"] - 90 * 86400
            rows.append({"chain": d["name"], "proto": proto, "emitter": em, "open": osum,
                         "per_month": osum / max(1, days / 30.4),
                         "q_month": sum(e["prem_proto"] for e in g if e["ts"] >= last90) / 3,
                         "llama": sum(e["prem_proto"] for e in g if e["prem_src"] == "llama") / osum if osum else 0,
                         "months": sum(1 for v in by_m.values() if v >= 100),
                         "top3": sum(sorted(by_d.values(), reverse=True)[:3]) / osum if osum else 0,
                         "fee_share": sum(e["fee_usd"] for e in fb) / max(1e-9, sum(e["prem_proto"] for e in fb)),
                         "buckets": bk})
    rows.sort(key=lambda r: -r["open"])
    print(f"\nРынки по протоколу (open ≥ ${min_open:,.0f}):")
    print("  сеть             протокол     пул/хранилище  открыто,$   /мес,$  /мес 90д  llama%  мес≥$100  топ3дн  "
          "ком/прем Σ   <$100   $100–1k  $1k–10k   ≥$10k")
    fmt = lambda b: "      —" if b is None else f"{100 * b[0]:5.1f}%{'' if b[1] >= 5 else '*'}"   # noqa: E731
    for r in rows:
        if r["open"] < min_open:
            continue
        print(f"  {r['chain']:16} {r['proto']:12} {r['emitter'][-12:]:>13} {r['open']:>10,.0f} {r['per_month']:>8,.0f} "
              f"{r['q_month']:>9,.0f} {100 * r['llama']:6.0f}  {r['months']:8} {100 * r['top3']:6.0f}%  "
              f"{100 * r['fee_share']:8.1f}%  " + "  ".join(fmt(b) for b in r["buckets"]))
    print("  * — меньше 5 событий в корзине")
    json.dump(rows, open(f"{out}/report_rows_proto.json", "w"), default=str)


if __name__ == "__main__":
    sys.exit(main())
