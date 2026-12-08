#!/usr/bin/env python3
"""MAP (02.11): разбор data/rpc_budget_matrix.jsonl — по каждому узлу вызовы/с, ошибки, топ потоков и методов.

Карта и правила — .claude/RPC_MAP.md. Запуск на сервере:
    python3 scripts/rpc_matrix_report.py [N_окон=1] [--file data/rpc_budget_matrix.jsonl] [--sum]
--sum — сложить N последних окон в одно.
"""
import argparse
import datetime as _dt
import json
from collections import Counter


def _merge(rows):
    out = {"t": rows[-1]["t"], "dt": sum(r["dt"] for r in rows), "calls": Counter(), "err": {}, "thr": {}, "meth": {}}
    for r in rows:
        out["calls"].update(r["calls"])
        for key in ("err", "thr", "meth"):
            for lab, d in r[key].items():
                out[key].setdefault(lab, Counter()).update(d)
    return out


def _print(m):
    dt = m["dt"] or 1.0
    t = _dt.datetime.fromtimestamp(m["t"], _dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    print(f"== окно до {t} UTC, {dt / 60:.0f} мин")
    for lab, c in sorted(m["calls"].items(), key=lambda x: -x[1]):
        thr = sorted(m["thr"].get(lab, {}).items(), key=lambda x: -x[1])[:7]
        meth = sorted(m["meth"].get(lab, {}).items(), key=lambda x: -x[1])[:4]
        print(f"{lab:34s} {c / dt:6.2f}/s err={dict(m['err'].get(lab, {}))}")
        print("     thr:", thr)
        print("     meth:", meth)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("n", nargs="?", type=int, default=1)
    ap.add_argument("--file", default="data/rpc_budget_matrix.jsonl")
    ap.add_argument("--sum", action="store_true")
    a = ap.parse_args()
    rows = [json.loads(l) for l in open(a.file) if l.strip()][-a.n:]
    if not rows:
        print("пусто")
        return
    for m in ([_merge(rows)] if a.sum else rows):
        _print(m)


if __name__ == "__main__":
    main()
