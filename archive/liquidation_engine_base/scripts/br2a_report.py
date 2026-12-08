"""BR2a — разбор jsonl пробника `br2a_confirm_state_probe.py`.

    python3 scripts/br2a_report.py /tmp/br2a.jsonl

Печатает: события (сколько со сменой цены ровно в N*, раньше N* — разлок, без смены); по каждому узлу и тегу —
ответы, ошибки (по типу), задержка p50/p95, отставание номера блока от лучшего узла того же тега; классы ответов на
событиях со сменой цены (ok_new / ok_old / STALE / fail) по отметкам; доля ответов с НОВОЙ ценой по отметкам.
Классы — в докстринге пробника.
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict


def pct(xs: list, q: float):
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def main(path: str) -> None:
    evs, truths, ans, unlocks, late = {}, {}, [], [], []
    for line in open(path):
        r = json.loads(line)
        k = r.get("k")
        if k == "ev":
            evs[r["ev"]] = r
        elif k == "truth":
            truths[r["ev"]] = r
        elif k == "ans":
            ans.append(r)
        elif k == "unlock":
            unlocks.append(r)
        elif k == "late":
            late.append(r)
    # события
    kinds = Counter()
    flip_of = {}
    for ev, e in evs.items():
        t = truths.get(ev)
        if not t:
            kinds["no_truth"] += 1
            continue
        f = t["flip"]
        if f is None:
            kinds["no_flip"] += 1
        elif f == e["nstar"]:
            kinds["flip_at_nstar"] += 1
            flip_of[ev] = f
        elif f < e["nstar"]:
            kinds["flip_before_nstar"] += 1
            flip_of[ev] = f
        else:
            kinds["flip_after_nstar"] += 1
            flip_of[ev] = f
    print(f"события: {len(evs)} · {dict(kinds)} · разлоков в окне (логи): {len(unlocks)} · опоздавших отметок: {len(late)}")
    marks = sorted({a["mark"] for a in ans})

    # лучший номер блока по (событие, отметка, тег)
    best = defaultdict(int)
    for a in ans:
        if "b" in a:
            key = (a["ev"], a["mark"], a["tag"])
            best[key] = max(best[key], a["b"])

    per = defaultdict(lambda: {"n": 0, "err": Counter(), "ms": [], "lag": [], "cls": defaultdict(Counter),
                               "new": defaultdict(lambda: [0, 0])})
    for a in ans:
        p = per[(a["node"], a["tag"])]
        p["n"] += 1
        if "err" in a:
            p["err"][a["err"][:28]] += 1
        else:
            p["ms"].append(a["ms"])
            p["lag"].append(best[(a["ev"], a["mark"], a["tag"])] - a["b"])
        ev = a["ev"]
        f = flip_of.get(ev)
        t = truths.get(ev)
        if f is None or t is None:
            continue
        if "err" in a:
            p["cls"][a["mark"]]["fail"] += 1
            continue
        tr = t["tr"].get(str(a["b"]))
        if tr is None:
            # ответ на блоке вне окна E…E+12 — истину знаем только про смену
            p["cls"][a["mark"]]["inconcl"] += 1
            continue
        if a["px"] != tr:
            c = "STALE"
        elif a["b"] >= f:
            c = "ok_new"
        else:
            c = "ok_old"
        p["cls"][a["mark"]][c] += 1
        nw = p["new"][a["mark"]]
        nw[1] += 1
        nw[0] += int(a["px"] == t["tr"][str(f)])

    print("\nузел@тег           ответов  ошибки                         p50мс  p95мс  отст.блоков p50/max")
    for (node, tag), p in sorted(per.items(), key=lambda kv: (kv[0][1] != "pending", kv[0][0])):
        errs = ", ".join(f"{k}×{v}" for k, v in p["err"].most_common(2)) or "—"
        lag = p["lag"]
        print(f"{node + '@' + tag:<20}{p['n']:>6}   {errs:<30} {pct(p['ms'], .5) or '-':>6} {pct(p['ms'], .95) or '-':>6}"
              f"   {pct(lag, .5) if lag else '-'}/{max(lag) if lag else '-'}")

    print("\nклассы на событиях со сменой цены (ok_new / ok_old / STALE / fail / inconcl) по отметкам, с от ts(N*):")
    print(f"{'узел@тег':<20}" + "".join(f"{m:>22}" for m in marks))
    for (node, tag), p in sorted(per.items(), key=lambda kv: (kv[0][1] != "pending", kv[0][0])):
        cells = []
        for m in marks:
            c = p["cls"][m]
            cells.append(f"{c['ok_new']}/{c['ok_old']}/{c['STALE']}/{c['fail']}/{c['inconcl']}")
        print(f"{node + '@' + tag:<20}" + "".join(f"{x:>22}" for x in cells))

    print("\nдоля ответов с НОВОЙ ценой (из успешных) по отметкам:")
    print(f"{'узел@тег':<20}" + "".join(f"{m:>10}" for m in marks))
    for (node, tag), p in sorted(per.items(), key=lambda kv: (kv[0][1] != "pending", kv[0][0])):
        cells = []
        for m in marks:
            n_new, n = p["new"][m]
            cells.append(f"{n_new}/{n}" if n else "-")
        print(f"{node + '@' + tag:<20}" + "".join(f"{x:>10}" for x in cells))

    stale = [a for a in ans if flip_of.get(a["ev"]) and "b" in a
             and truths[a["ev"]]["tr"].get(str(a["b"])) not in (None, a["px"])]
    if stale:
        print(f"\nSTALE ({len(stale)}), первые 15:")
        for a in stale[:15]:
            e = evs[a["ev"]]
            print(f"  {a['ev']} N*={e['nstar']} F={flip_of[a['ev']]} {a['node']}@{a['tag']} mark={a['mark']} "
                  f"b={a['b']} px={a['px']} truth(b)={truths[a['ev']]['tr'][str(a['b'])]}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/br2a.jsonl")
