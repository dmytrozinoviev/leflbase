"""BR2a-2 — разбор jsonl пробника `br2a2_confirm_capacity_probe.py`.

    python3 scripts/br2a2_report.py probe.jsonl

По каждому узлу: R2 (последовательно) p50/p95/max и ошибки; R3 (всплеск ×burst в один узел) — p50/p95/max,
доля ответов в бюджете confirm (MORPHO_CONFIRM_TIMEOUT_MS), ошибки по типу; R3s — всплеск, разложенный по
первым SPREAD_N звеньям, итог по раундам: «все ×burst в бюджете» / сколько кандидатов каскада потеряно.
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


def f(x) -> str:
    return "-" if x is None else f"{x:.0f}"


def main(path: str) -> None:
    start, ans = {}, []
    for line in open(path):
        r = json.loads(line)
        if r.get("k") == "start":
            start = r
        elif r.get("k") == "ans":
            ans.append(r)
    # раунд 1 — прогрев: каждый поток пула открывает новые TLS-соединения (~250 мс), у движка они тёплые
    if any(a["rnd"] > 1 for a in ans):
        ans = [a for a in ans if a["rnd"] > 1]
    budget = float(start.get("budget", 250))
    nodes = start.get("nodes") or sorted({a["node"] for a in ans})
    rounds = max((a["rnd"] for a in ans), default=0)
    print(f"раундов {rounds} (первый — прогрев, исключён) · узлов {len(nodes)} · всплеск ×{start.get('burst')} · бюджет {budget:.0f} мс · "
          f"spread {start.get('spread')} · payload'ов {start.get('payloads')}")

    by = defaultdict(lambda: defaultdict(list))
    errs = defaultdict(lambda: defaultdict(Counter))
    for a in ans:
        if "err" in a:
            errs[a["node"]][a["kind"]][a["err"][:26]] += 1
            by[a["node"]][a["kind"] + "_err"].append(a["ms"])
        else:
            by[a["node"]][a["kind"]].append(a["ms"])

    print("\nR2 последовательно (постоянная сессия), мс       |  R3 всплеск в один узел, мс")
    print(f"{'узел':<12}{'n':>5}{'p50':>6}{'p95':>6}{'max':>7}{'ош':>5}   |{'n':>5}{'p50':>6}{'p95':>6}{'max':>7}"
          f"{'в бюдж.':>9}{'ош':>5}  ошибки всплеска")
    for n in nodes:
        s, se = by[n]["seq"], by[n]["seq_err"]
        b, be = by[n]["burst"], by[n]["burst_err"]
        nb = len(b) + len(be)
        inb = sum(1 for x in b if x <= budget)
        e = ", ".join(f"{k}×{v}" for k, v in errs[n]["burst"].most_common(2)) or "—"
        print(f"{n:<12}{len(s) + len(se):>5}{f(pct(s, .5)):>6}{f(pct(s, .95)):>6}{f(max(s) if s else None):>7}"
              f"{len(se):>5}   |{nb:>5}{f(pct(b, .5)):>6}{f(pct(b, .95)):>6}{f(max(b) if b else None):>7}"
              f"{(f'{100 * inb / nb:.0f}%' if nb else '-'):>9}{len(be):>5}  {e}")

    sp = defaultdict(lambda: [0, 0])          # rnd → [в бюджете, всего]
    spn = defaultdict(lambda: [0, 0, 0])      # узел → [в бюджете, всего, ошибок]
    for a in ans:
        if a["kind"] != "spread":
            continue
        ok = "err" not in a and a["ms"] <= budget
        sp[a["rnd"]][0] += ok
        sp[a["rnd"]][1] += 1
        spn[a["node"]][0] += ok
        spn[a["node"]][1] += 1
        spn[a["node"]][2] += "err" in a
    if sp:
        full = sum(1 for v in sp.values() if v[0] == v[1])
        lost = Counter(v[1] - v[0] for v in sp.values())
        print(f"\nR3s всплеск, разложенный по цепочке: раундов {len(sp)}, все кандидаты в бюджете — {full} "
              f"({100 * full / len(sp):.0f}%); потеряно кандидатов за раунд: "
              + ", ".join(f"{k}→{v}" for k, v in sorted(lost.items())))
        for n, (ok, tot, er) in spn.items():
            print(f"  {n:<12} в бюджете {ok}/{tot}, ошибок {er}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/tmp/br2a2.jsonl")
