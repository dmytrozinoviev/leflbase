#!/usr/bin/env python3
"""MW-R (12.10.2026): история агрегаторов под фидами Moonwell в окне ресёрча + AnswerUpdated прежних агрегаторов.

Прокси Chainlink (сырой фид под обёрткой и base композитов) за окно меняли агрегатор (ETH/BTC/XRP — между 50M и 52M),
а mw_logs сканировал только нынешние. Здесь: aggregator() каждого прокси раз в 50k блоков + бинпоиск точного блока
смены, typeAndVersion каждого (OCR2 или DualAggregator — был ли SVR до смены), затем AnswerUpdated прежних
агрегаторов в их диапазонах → mw_logs_aggs.jsonl.gz (читают R2/R5 через iter_rounds).

    python mw_logs_aggs.py
"""
import json
import os
import sys

from mw_common import EV, HERE, S, call, chain, load_meta, logs_meta, scan_logs

c = chain()
meta = load_meta()
LG = logs_meta() if os.path.exists(os.path.join(HERE, "mw_logs.jsonl.gz.meta.json")) else {"lo": 48426126, "hi": 52510722}
lo, hi = LG["lo"], LG["hi"]
proxies = {}
for m in meta["markets"]:
    if m.get("proxy"):
        proxies.setdefault(m["proxy"], m["sym"])
proxies.setdefault(next(m for m in meta["markets"] if m["sym"] == "WETH")["proxy"], "WETH")


def agg_at(p, b):
    try:
        r = call(c, p, S("aggregator()"), b)
    except ValueError:                                  # revert — прокси ещё не развёрнут
        return None
    return "0x" + r[-40:] if r and len(r) >= 42 else None


def tv(a):
    try:
        r = call(c, a, S("typeAndVersion()"))
        n = int(r[66:130], 16)
        return bytes.fromhex(r[130:130 + 2 * n]).decode()
    except Exception:                                   # noqa: BLE001
        return None


hist = {}
extra = []                                              # (agg, from, to)
STEP = 50_000
for p, sym in proxies.items():
    pts = list(range(lo, hi, STEP)) + [hi]
    seq = [(b, agg_at(p, b)) for b in pts]
    spans = []
    cur_a, cur_from = seq[0][1], lo
    for (b0, a0), (b1, a1) in zip(seq, seq[1:]):
        if a1 != a0:
            x, y = b0, b1                               # agg(x) = a0, agg(y) = a1
            while y - x > 1:
                mid = (x + y) // 2
                if agg_at(p, mid) == a0:
                    x = mid
                else:
                    y = mid
            spans.append((cur_a, cur_from, y - 1))
            cur_a, cur_from = a1, y
    spans.append((cur_a, cur_from, hi))
    spans = [s_ for s_ in spans if s_[0]]
    hist[p] = {"sym": sym, "spans": [(a, f, t, tv(a)) for a, f, t in spans]}
    print(f"{sym:8s} прокси {p}: " + " → ".join(f"{a[:10]} [{f}..{t}] {tv(a)}" for a, f, t in spans), flush=True)
    for a, f, t in spans[:-1]:
        extra.append((a, f, t))
json.dump(hist, open(os.path.join(HERE, "mw_agg_history.json"), "w"), indent=1)
if "--history-only" in sys.argv:
    sys.exit(0)
if extra:
    f0 = min(f for _, f, _ in extra)
    t0 = max(t for _, _, t in extra)
    addrs = sorted({a for a, _, _ in extra})
    print(f"\nдосканирую AnswerUpdated прежних агрегаторов ({len(addrs)}) в [{f0}..{t0}] — {(t0 - f0) // 1000 + 1} окон", flush=True)
    n, missing = scan_logs(c, f0, t0, addrs, [EV["AnswerUpdated"]], os.path.join(HERE, "mw_logs_aggs.jsonl.gz"),
                           threads=2, progress_every=500)
    print(f"логов {n}, потерянных окон {len(missing)}")
else:
    print("смен агрегатора в окне нет")
