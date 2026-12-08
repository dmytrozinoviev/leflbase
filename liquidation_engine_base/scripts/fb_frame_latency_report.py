"""FBLAT (18.10): разбор fb_frame_latency_probe.py.

off_k = t_recv − (ts(N) − 2) — приход кадра index k блока N от начала сборки блока (мс).
Шаг между кадрами ~200 мс: off_k − 200·k показывает, насколько кадр отстаёт от своего слота.
Сверка с журналом движка (journalctl -o short-precise): строки `unlock_preconf|oracle_preconf … tx=0x… src=stream`
— на сколько позже кадра пробника движок напечатал tx (верхняя оценка задержки в процессе).

  python3 scripts/fb_frame_latency_report.py probe.jsonl [journal.log]
"""
from __future__ import annotations

import json
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone


def q(v):
    if not v:
        return "-"
    v = sorted(v)
    return f"n={len(v)} min={v[0]:.0f} p10={v[len(v) // 10]:.0f} p50={v[len(v) // 2]:.0f} " \
           f"p90={v[int(len(v) * .9)]:.0f} max={v[-1]:.0f}"


def main(path: str, journal: str | None) -> None:
    rows = [json.loads(l) for l in open(path)]
    ts = {r["blk"]: r["ts"] for r in rows if r.get("ts")}
    by_k = defaultdict(list)
    slot = defaultdict(list)
    parse = []
    gaps = []
    prev = None
    for r in rows:
        parse.append(r["decomp_ms"] + r["json_ms"] + r["scan_ms"])
        if prev is not None:
            gaps.append((r["t"] - prev) * 1000)
        prev = r["t"]
        t0 = ts.get(r["blk"])
        if t0 is None or r["idx"] < 0:
            continue
        off = (r["t"] - (t0 - 2.0)) * 1000
        by_k[r["idx"]].append(off)
        slot[r["idx"]].append(off - 200 * r["idx"])
    print(f"кадров {len(rows)}, блоков с ts {len(ts)}")
    print(f"разбор кадра (brotli+json+поиск) мс: {q(parse)}")
    print(f"интервал между кадрами мс: {q(gaps)}")
    for k in sorted(by_k):
        print(f"index {k:2d}: off {q(by_k[k])} | off−200k {q(slot[k])}")
    if not journal:
        return
    hit_t = {}
    for r in rows:
        for h in r["hits"]:
            hit_t.setdefault(h[:12], r["t"])
    lag = defaultdict(list)
    pat = re.compile(r"^(\w+ \d+ [\d:.]+) .*?\[FLASHBLOCKS\] (unlock_preconf|oracle_preconf) .*?tx=(0x[0-9a-f]{10}).*src=stream")
    year = datetime.now(timezone.utc).year
    for line in open(journal, errors="replace"):
        m = pat.search(line)
        if not m or m.group(3) not in hit_t:
            continue
        t = datetime.strptime(f"{year} {m.group(1)}", "%Y %b %d %H:%M:%S.%f").replace(tzinfo=timezone.utc).timestamp()
        lag[m.group(2)].append((t - hit_t[m.group(3)]) * 1000)
    for kind, v in lag.items():
        print(f"движок {kind}: журнал − кадр пробника мс: {q(v)}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
