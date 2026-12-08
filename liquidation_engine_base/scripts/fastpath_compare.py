"""FP (30.10): движок против теневого быстрого пути — на сколько позже движок видит те же tx.

Тень (services/fastpath) пишет data/probes/fastpath_shadow.jsonl: хэш, t_recv, t_det. Движок печатает
  [FLASHBLOCKS] unlock_preconf <asset> blk=… tx=<12 знаков> src=stream recv→seen=X ms
  [FLASHBLOCKS] unlock_frame / transmit_frame <asset> blk=… idx=… recv=HH:MM:SS.mmm … handled=Y ms tx=<12>
Сопоставление по префиксу хэша: engine_recv − fast_recv (мс: доставка кадра до потока движка),
engine_seen − fast_det (разлок: момент решения), engine_handled − fast_det (transmit: конец разбора кадра).

  venv/bin/python scripts/fastpath_compare.py [--since "-6h"] [--shadow data/probes/fastpath_shadow.jsonl]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess


def _q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))] if xs else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="-6h")
    ap.add_argument("--shadow", default="data/probes/fastpath_shadow.jsonl")
    a = ap.parse_args()
    fast = {}
    for line in open(a.shadow):
        r = json.loads(line)
        fast.setdefault(r["h"][:12], r)
    out = subprocess.run(["journalctl", "-u", "le-base", "--since", a.since, "--no-pager", "-o", "short-iso-precise"],
                         capture_output=True, text=True).stdout.splitlines()
    rx_frame = re.compile(r"^(\S+) .*\[FLASHBLOCKS\] (unlock|transmit)_frame (\S+) blk=(\d+) idx=(-?\d+) "
                          r"recv=(\d\d:\d\d:\d\d\.\d+) .*handled=(-?\d+)ms tx=(0x[0-9a-f]+)")
    rx_seen = re.compile(r"\[FLASHBLOCKS\] unlock_preconf \S+ blk=\d+ tx=(0x[0-9a-f]+) src=stream recv→seen=([\d.]+)ms")
    seen = {}
    for l in out:
        m = rx_seen.search(l)
        if m:
            seen[m.group(1)] = float(m.group(2))
    rows = {"unlock": [], "transmit": []}
    for l in out:
        m = rx_frame.search(l)
        if not m:
            continue
        ts_line, kind, asset, blk, idx, recv_hms, handled, tx = m.groups()
        f = fast.get(tx[:12])
        if f is None:
            continue
        day = dt.datetime.fromisoformat(ts_line[:26].replace("T", " ")).date()
        t_eng = dt.datetime.strptime(f"{day} {recv_hms}", "%Y-%m-%d %H:%M:%S.%f").replace(
            tzinfo=dt.timezone.utc).timestamp()
        recv_lag = (t_eng - f["t_recv"]) * 1000
        if abs(recv_lag) > 5000:
            continue
        dec = (t_eng + (seen.get(tx, float(handled)) / 1000.0) - f["t_det"]) * 1000
        rows[kind].append((recv_lag, dec, asset, int(blk), int(idx)))
    for kind, rs in rows.items():
        if not rs:
            print(f"{kind}: нет совпадений")
            continue
        rl = [r[0] for r in rs]
        dc = [r[1] for r in rs]
        print(f"{kind}: n={len(rs)} | приём кадра движком позже тени p50={_q(rl, .5):.1f} p90={_q(rl, .9):.1f} "
              f"max={max(rl):.1f} мс | решение позже p50={_q(dc, .5):.1f} p90={_q(dc, .9):.1f} max={max(dc):.1f} мс")
        for r in sorted(rs, key=lambda r: -r[1])[:5]:
            print(f"   худшее: {r[2]} blk={r[3]} idx={r[4]} приём +{r[0]:.0f} мс, решение +{r[1]:.0f} мс")


if __name__ == "__main__":
    main()
