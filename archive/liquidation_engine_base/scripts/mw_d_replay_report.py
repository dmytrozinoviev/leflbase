#!/usr/bin/env python3
"""Разбор mw_d_replay.py: дым фидов + совпадение решения воркера (T+5 / T+6) с фактическим блоком цены обёртки."""
import json
import sys
from collections import Counter


def main():
    smoke, rounds = None, []
    for line in open(sys.argv[1]):
        r = json.loads(line)
        if r["kind"] == "smoke":
            smoke = r
        elif r["kind"] == "round":
            rounds.append(r)
    if not smoke:
        print("нет smoke — пробник упал до фидов")
        return
    print(f"MW-D дым (блок {smoke['block']}): классы {smoke['classes']}")
    print(f"  агрегаторов: флаг off {len(smoke['aggs_off'])}, флаг on {len(smoke['aggs_on'])}")
    for d in smoke["dual"]:
        print(f"  {d['sym']:<6} self_check={d['self_check']} delay={d['delay']} proxy={d['proxy'][:10]} agg={d['agg'][:10]}")
    print(f"\nреплей: раундов {len(rounds)}")
    if not rounds:
        return
    for key in ("pred3", "pred2"):
        ok = sum(1 for r in rounds if r["P"] is not None and r[key] == r["P"])
        early = sum(1 for r in rounds if r["P"] is not None and r[key] < r["P"])
        late = sum(1 for r in rounds if r["P"] is not None and r[key] > r["P"])
        print(f"  решение на {'T+3' if key == 'pred3' else 'T+2'}: совпало {ok}, раньше цены {early} (пустой выстрел), "
              f"позже {late} (проигрыш), P не найден {sum(1 for r in rounds if r['P'] is None)}")
    print(f"  R−T: {dict(Counter((r['R'] - r['T']) if r['R'] is not None else None for r in rounds))}")
    print(f"  P−T: {dict(Counter((r['P'] - r['T']) if r['P'] is not None else None for r in rounds))}")
    bad = [r for r in rounds if r["P"] is not None and r["pred3"] != r["P"]]
    for r in bad[:15]:
        print(f"  ✗ {r['sym']} round={r['round']} T={r['T']} R−T={None if r['R'] is None else r['R'] - r['T']} "
              f"P−T={r['P'] - r['T']} pred3−T={r['pred3'] - r['T']} pred2−T={r['pred2'] - r['T']}")


if __name__ == "__main__":
    main()
