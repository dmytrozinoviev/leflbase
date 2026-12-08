"""BR13 — разбор br13_atlas_unlock_study.py (jsonl) → report.txt (план §6: классы, Q1–Q5, самопроверка §5 шаг 1).

  python3 br13_report.py probe.jsonl
Только stdlib — раннер зовёт системным python3.
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from collections import Counter, defaultdict

CLASSES = ["A", "A'", "B", "C", "C0", "E"]
CASCADE_DAY = "2026-09-15"
# самопроверка (план §5 шаг 1): (актив, раунд | None, блок внутри окна | None, ожидаемый класс)
SELF_CHECK = [("cbDOGE", 1664, None, "A"), ("cbXRP", 1587, None, "A"), ("cbDOGE", 1673, None, "A"),
              ("cbXRP", None, 51354208, "C"), ("WETH", 6858, None, "E")]


def day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts))


def week(ts: int) -> str:
    return time.strftime("%G-W%V", time.gmtime(ts))


def prem(r: dict) -> float:
    if r["cls"] == "C0":
        return sum(h.get("prem_usd") or 0 for h in r.get("c0") or [])
    return sum(x.get("prem_usd") or 0 for x in r.get("liqs") or [])


def nev(r: dict) -> int:
    return len(r.get("c0") or []) if r["cls"] == "C0" else len(r.get("liqs") or [])


def asset(r: dict) -> str:
    return "+".join(r.get("assets") or ["?"])


def med(xs):
    xs = [x for x in xs if x is not None]
    return f"{statistics.median(xs):.3g}" if xs else "—"


def pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "—"


def table(rows, keyf, title, classes=CLASSES):
    g = defaultdict(lambda: defaultdict(lambda: [0, 0, 0.0]))
    for r in rows:
        c = g[keyf(r)][r["cls"]]
        c[0] += 1
        c[1] += nev(r)
        c[2] += prem(r)
    print(f"\n{title}  (раундов / событий / премия $)")
    print(f"{'':<14}" + "".join(f"{c:>22}" for c in classes) + f"{'разлок с целями':>17}")
    for k in sorted(g):
        tgt = sum(g[k][c][0] for c in ("A", "A'", "C", "C0"))
        unl = sum(g[k][c][0] for c in ("A", "A'"))
        print(f"{k:<14}" + "".join(f"{g[k][c][0]:>6} {g[k][c][1]:>5} {g[k][c][2]:>9,.0f}" for c in classes)
              + f"{pct(unl, tgt):>17}")


def main() -> None:
    rows, meta = [], {}
    for line in open(sys.argv[1]):
        d = json.loads(line)
        if d.get("k") == "meta":
            meta = d
        elif "cls" in d:
            rows.append(d)
    if not rows:
        print("BR13: раундов нет", meta)
        return
    print(f"BR13 — раунды Dual-фидов периметра Base, {meta.get('days')} сут, блоки {meta.get('start')}–{meta.get('head')}, "
          f"{meta.get('ts')}")
    print(f"раундов {len(rows)}, разлоков {meta.get('unlocks')}, ликвидаций Morpho рынков периметра "
          f"{meta.get('liqs_perimeter')} (вне окон раундов {meta.get('liqs_unassigned')} / "
          f"${meta.get('liqs_unassigned_prem', 0):,.0f}), Atlas tx {meta.get('atlas_tx')}, рынков {meta.get('markets')}")
    print(f"rpc {meta.get('rpc_calls')} (сбоев {meta.get('rpc_failed')}), {meta.get('elapsed_s')} с; C0: {meta.get('c0')}")

    # ── самопроверка ──
    print("\nСАМОПРОВЕРКА (план §5 шаг 1)")
    ok_all = True
    for a, rnd, blk, want in SELF_CHECK:
        cand = [r for r in rows if a in (r.get("assets") or [])
                and ((rnd is not None and r["round"] == rnd)
                     or (blk is not None and r["ev_blk"] <= blk <= r["n_star"] + 5))]
        r = cand[-1] if cand else None
        got = r["cls"] if r else "нет в данных"
        ok = got == want
        ok_all &= ok
        print(f"  {'✅' if ok else '❌'} {a} {rnd or ('блок ' + str(blk))}: {got} (ждали {want})"
              + (f" N*={r['n_star']} разлок={r['unlock_blk']} ликв={nev(r)} ${prem(r):,.0f}" if r else ""))
    print("  итог:", "сходится" if ok_all else "РАСХОЖДЕНИЕ — выводы ниже читать с поправкой")

    # ── 1. классы ──
    table(rows, lambda r: "всего", "1. КЛАССЫ")
    table(rows, lambda r: asset(r), "   по активам")
    table(rows, lambda r: week(r["ts"]), "   по неделям")

    # ── Q1 ──
    print("\nQ1. НАШ РЫНОК — C (чужие ликвидации без разлока) и C0 (ликвидируемо, никто не взял)")
    for name, sel in (("всего", lambda r: True), (f"каскад {CASCADE_DAY}", lambda r: day(r["ts"]) == CASCADE_DAY),
                      (f"без {CASCADE_DAY}", lambda r: day(r["ts"]) != CASCADE_DAY)):
        for c in ("C", "C0"):
            rs = [r for r in rows if r["cls"] == c and sel(r)]
            print(f"  {name:<18} {c:<3} раундов {len(rs):>4}  событий {sum(nev(r) for r in rs):>5}  "
                  f"премия ${sum(prem(r) for r in rs):>10,.0f}  дней с событием {len({day(r['ts']) for r in rs})}")
    c_days = Counter(day(r["ts"]) for r in rows if r["cls"] in ("C", "C0"))
    print("  дни C/C0 (топ-10):", ", ".join(f"{d} {n}" for d, n in c_days.most_common(10)) or "—")
    c_rel = Counter(x["rel"] for r in rows if r["cls"] == "C" for x in r["liqs"])
    print("  C: блок ликвидации относительно N* (rel<0 — до применения цены, не наш раунд):",
          ", ".join(f"{k:+d}:{v}" for k, v in sorted(c_rel.items())) or "—")
    c_prem_nstar = sum(x.get("prem_usd") or 0 for r in rows if r["cls"] == "C" for x in r["liqs"] if x["rel"] >= 0)
    print(f"  C, премия ликвидаций в N* и позже: ${c_prem_nstar:,.0f}")

    # ── Q2 ──
    print("\nQ2. ЧЕМ C ОТЛИЧАЕТСЯ ОТ A (медианы; доли)")
    groups = {c: [r for r in rows if r["cls"] == c] for c in ("A", "A'", "C", "C0", "B", "E")}
    hdr = ["класс", "n", "|сдвиг| bp", "соседи±30с", "metacall в окне", "солверов ok/всего", "приз $", "событий",
           "ставка поб. gwei", "час UTC (мода)"]
    print("  " + " | ".join(hdr))
    for c, rs in groups.items():
        if not rs:
            continue
        hrs = Counter(r["hour"] for r in rs).most_common(1)[0][0]
        tips = [x["tip_gwei"] for r in rs for x in r.get("liqs") or []]
        print(f"  {c} | {len(rs)} | {med([abs(r['move_bp']) if r.get('move_bp') is not None else None for r in rs])} | "
              f"{med([r['neighbors'] for r in rs])} | {pct(sum(1 for r in rs if r['atlas_metacalls']), len(rs))} | "
              f"{sum(r['atlas_solver_ok'] for r in rs)}/{sum(r['atlas_solvers'] for r in rs)} | {med([prem(r) for r in rs])} | "
              f"{med([nev(r) for r in rs])} | {med(tips)} | {hrs}")
    a_rs = groups["A"] + groups["A'"]
    print(f"  разлок A/A′: задержка transmit→разлок, блоков — медиана {med([r['unlock_delay_blk'] for r in a_rs])}, "
          f"ставка разлока gwei {med([r.get('unlock_tip_gwei') for r in a_rs])}, бид Atlas ETH "
          f"{med([r.get('unlock_bid_eth') for r in a_rs])}")
    late = [r for r in rows if not r["unlocked"] and r.get("unlock_blk")]
    print(f"  разлок в N* или позже (Atlas опоздал к cutoff): {len(late)} раундов, из них с ликвидациями "
          f"{sum(1 for r in late if r['liqs'])}")
    for c in ("C", "A"):
        sz = [prem(r) for r in groups[c]]
        if sz:
            bins = Counter("<$10" if p < 10 else "$10–100" if p < 100 else "$100–1k" if p < 1000 else ">$1k" for p in sz)
            print(f"  размер приза {c}: " + ", ".join(f"{k} {v}" for k, v in sorted(bins.items())))

    # ── Q3 ──
    print("\nQ3. ВИДНО ЛИ C ЗАРАНЕЕ (до ts(N*)−2.3 с) — признаки, известные к transmit+k")
    for c in ("A", "C", "C0"):
        rs = groups[c]
        if not rs:
            continue
        print(f"  {c}: metacall Atlas в окне без разлока своего фида — "
              f"{pct(sum(1 for r in rs if r['atlas_metacalls'] and not r['unlocked']), len(rs))}; "
              f"соседи ≥1 — {pct(sum(1 for r in rs if r['neighbors'] >= 1), len(rs))}; "
              f"|сдвиг| ≥ 50 bp — {pct(sum(1 for r in rs if abs(r.get('move_bp') or 0) >= 50), len(rs))}")

    # ── Q4 ──
    print("\nQ4. КТО БЕРЁТ C (отправитель tx, события, премия, ставка p50/max, idx p50)")
    win = defaultdict(list)
    for r in groups["C"]:
        for x in r["liqs"]:
            win[x.get("from") or "?"].append(x)
    for who, xs in sorted(win.items(), key=lambda kv: -sum(x.get("prem_usd") or 0 for x in kv[1]))[:10]:
        tips = [x["tip_gwei"] for x in xs]
        print(f"  {who[:12]} событий {len(xs):>4} ${sum(x.get('prem_usd') or 0 for x in xs):>9,.0f} "
              f"ставка {med(tips)}/{max(tips):.3g} gwei idx {med([x['idx'] for x in xs])}"
              f"{' 🏛ATLAS' if any(x['atlas'] for x in xs) else ''}")
    first_af = min((r["ts"] for r in rows for x in r.get("liqs") or [] if (x.get("from") or "").startswith("0xaf89c132")),
                   default=None)
    print(f"  0xaf89c132 — первая ликвидация в окне: {day(first_af) if first_af else 'нет'}")
    print("  что взял бы движок с нынешним капиталом — методом BR0 §5.11 по списку C (в сессии разбора)")

    # ── Q5 ──
    print("\nQ5. ДИНАМИКА ATLAS — доля разлоков по неделям и активам (все раунды / раунды с целями)")
    g = defaultdict(lambda: [0, 0, 0, 0])
    for r in rows:
        k = (week(r["ts"]), asset(r))
        g[k][0] += 1
        g[k][1] += r["unlocked"]
        if r["cls"] in ("A", "A'", "C", "C0"):
            g[k][2] += 1
            g[k][3] += r["unlocked"]
    for k in sorted(g):
        v = g[k]
        print(f"  {k[0]} {k[1]:<12} разлок {v[1]:>4}/{v[0]:<5} {pct(v[1], v[0]):>5}   с целями {v[3]}/{v[2]}")
    print("  первый разлок в окне по фиду (блок):", meta.get("first_unlock"))

    # ── список C/C0 для разбора ──
    print("\nСПИСОК C и C0 (до 40, по премии)")
    lst = sorted([r for r in rows if r["cls"] in ("C", "C0")], key=lambda r: -prem(r))[:40]
    for r in lst:
        top = (r.get("liqs") or r.get("c0") or [{}])[0]
        print(f"  {r['cls']:<3} {time.strftime('%m-%d %H:%M', time.gmtime(r['ts']))} {asset(r):<10} round={r['round']} "
              f"N*={r['n_star']} сдвиг={r.get('move_bp') or 0:+.0f}bp событий {nev(r)} ${prem(r):,.0f} "
              f"| {top.get('pair', '')} {str(top.get('from') or top.get('borrower') or '')[:10]} "
              f"rel={top.get('rel', '')} tip={top.get('tip_gwei', '')}")


if __name__ == "__main__":
    main()
