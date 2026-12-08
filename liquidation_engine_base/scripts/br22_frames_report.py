"""BR22 С1+С3 (30.10): разбор br22_frames_probe.py.

  python3 scripts/br22_frames_report.py probe.jsonl [--hours 24] [--logs /opt/le-base/logs]

1. Источник: опоздание кадра = rel − медиана rel кадров того же номера (rel = t_recv − (ts(N) − 2)).
2. Мы или источник: время приёма кадра движком (строки unlock_frame/transmit_frame/fx_trail) − пробой.
3. С1: каждая ликвидация Morpho в блоке с триггером (разлок Atlas / transmit cbETH, AERO) — её кадр
   относительно кадра триггера (0 = тот же, 1 = k+1 …); Atlas / не-Atlas, приз, чаевые; наши выстрелы — там же.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import statistics
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

URLS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org")
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
ATLAS = "0x583dcfef"
ETH_USD = "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70"
STABLE = {"0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": (6, 1.0),
          "0x60a3e35cc302bfa44cb288bc5a4f316fdb1adb42": (6, 1.16)}
WETH = "0x4200000000000000000000000000000000000006"
GENESIS, BT = 1686789347, 2


def rpc(method, params):
    for i in range(9):
        try:
            req = urllib.request.Request(URLS[i % 3], json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                {"content-type": "application/json", "user-agent": "Mozilla/5.0"})
            r = json.loads(urllib.request.urlopen(req, timeout=40).read())
            if r.get("result") is not None:
                return r["result"]
        except Exception:
            pass
        time.sleep(0.7 * (i + 1))
    raise RuntimeError(method)


def q(v):
    if not v:
        return "—"
    v = sorted(v)
    return f"n={len(v)} p50={v[len(v) // 2]:.0f} p90={v[int(len(v) * .9)]:.0f} max={v[-1]:.0f}"


def load_probe(path, since):
    frames, ts, where, trig = {}, {}, {}, []
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:
            continue
        if "blk" not in r or r["t"] < since:
            continue
        k = (r["blk"], r["idx"])
        frames[k] = r
        if r.get("ts"):
            ts[r["blk"]] = r["ts"]
        for h in r.get("all") or ():
            where.setdefault(h[:14], k)
        for kind, h in r.get("trig") or ():
            trig.append((r["blk"], r["idx"], kind, h))
    return frames, ts, where, trig


def source_lateness(frames, ts):
    rel = defaultdict(list)
    for (b, i), r in frames.items():
        if b in ts and i >= 0:
            rel[i].append((r["t"] - (ts[b] - BT)) * 1000)
    med = {i: statistics.median(v) for i, v in rel.items() if v}
    late, late_trig = [], []
    for (b, i), r in frames.items():
        if b in ts and i in med:
            d = (r["t"] - (ts[b] - BT)) * 1000 - med[i]
            late.append(d)
            if r.get("trig"):
                late_trig.append(d)
    return med, late, late_trig


_FR = re.compile(r"^(\d{4}-\d\d-\d\d) [\d:]+ \| \[FLASHBLOCKS\] (unlock_frame|transmit_frame|fx_trail) "
                 r".*?blk=(\d+) idx=(\d+) recv=(\d\d:\d\d:\d\d\.\d{3})")
_OURS = re.compile(r"\[(?:SVR_SHOT\] (?:unlock|transmit) FIRE|SNIPER\] FIRE) .*?tx=(0x[0-9a-f]{12})")


def engine_lines(logs_dir, since):
    files = [f for f in glob.glob(os.path.join(logs_dir, "engine_*.log")) if os.path.getmtime(f) >= since]
    eng, ours = {}, set()
    for f in sorted(files):
        for line in open(f, errors="replace"):
            m = _FR.search(line)
            if m:
                t = datetime.strptime(f"{m.group(1)} {m.group(5)}", "%Y-%m-%d %H:%M:%S.%f") \
                    .replace(tzinfo=timezone.utc).timestamp()
                eng[(int(m.group(3)), int(m.group(4)))] = t
                continue
            m = _OURS.search(line)
            if m:
                ours.add(m.group(1))
    return eng, ours


def liquidations(blocks):
    """Morpho Liquidate в блоках триггеров → строки с кадром, Atlas, призом, чаевыми."""
    if not blocks:
        return []
    want = set(blocks)
    lo, hi = min(blocks), max(blocks)
    logs = []
    for a in range(lo, hi + 1, 1000):
        logs += [lg for lg in rpc("eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(min(hi, a + 999)),
                                                    "address": MORPHO, "topics": [T_LIQ]}])
                 if int(lg["blockNumber"], 16) in want]
    eth = int(rpc("eth_call", [{"to": ETH_USD, "data": "0xfeaf968c"}, "latest"])[2 + 64:2 + 128], 16) / 1e8
    mk, base, txc, out = {}, {}, {}, []
    for lg in logs:
        mid, h, b = lg["topics"][1], lg["transactionHash"], int(lg["blockNumber"], 16)
        if mid not in mk:
            w = rpc("eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"])[2:]
            w = [w[i:i + 64] for i in range(0, len(w), 64)]
            mk[mid] = ("0x" + w[0][-40:], int(w[4], 16) / 1e18)
        if h not in txc:
            txc[h] = rpc("eth_getTransactionByHash", [h])
        if b not in base:
            base[b] = int(rpc("eth_getBlockByNumber", [hex(b), False])["baseFeePerGas"], 16)
        tx, (loan, lltv) = txc[h], mk[mid]
        dec, px = STABLE.get(loan.lower(), (18, eth) if loan.lower() == WETH else (18, None))
        lif = min(1.15, 1 / (0.3 * lltv + 0.7))
        repaid = int(lg["data"][2:66], 16) / 10 ** dec
        mf = int(tx.get("maxFeePerGas") or tx["gasPrice"], 16)
        mp = int(tx.get("maxPriorityFeePerGas") or tx["gasPrice"], 16)
        out.append({"blk": b, "idx": int(lg["transactionIndex"], 16), "tx": h,
                    "atlas": (tx.get("to") or "").lower().startswith(ATLAS),
                    "prize": repaid * px * (lif - 1) if px else 0.0, "tip": min(mp, mf - base[b]) / 1e9})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("probe")
    ap.add_argument("--hours", type=float, default=0.0, help="только последние N часов (0 — всё)")
    ap.add_argument("--logs", default="/opt/le-base/logs")
    a = ap.parse_args()
    since = time.time() - a.hours * 3600 if a.hours else 0.0
    frames, ts, where, trig = load_probe(a.probe, since)
    span = f"{a.hours:.0f} ч" if a.hours else "всё"
    print(f"BR22 кадры ({span}): кадров {len(frames)}, триггеров {len(trig)} "
          f"(разлок {sum(1 for t in trig if t[2] == 'unlock')}, transmit {sum(1 for t in trig if t[2] != 'unlock')})")

    med, late, late_trig = source_lateness(frames, ts)
    print(f"\n1. Источник — опоздание кадра от медианы своего номера, мс: все {q(late)}")
    print(f"   кадры-триггеры: {q(late_trig)}")

    eng, ours = engine_lines(a.logs, since)
    d = [(eng[k] - frames[k]["t"]) * 1000 for k in eng if k in frames]
    print(f"\n2. Движок − проба (тот же кадр, мс): {q(d)}; ≥100 мс: {sum(1 for x in d if x >= 100)}, "
          f"≥300 мс: {sum(1 for x in d if x >= 300)}")
    print("   (≈0 — опоздание у источника, общее для всех; ≫0 — опаздывает наш процесс)")

    tblk = defaultdict(list)
    for b, i, kind, _h in trig:
        tblk[b].append((i, kind))
    rows = liquidations(sorted(tblk))
    agg = defaultdict(lambda: [0, 0.0, 0.0])          # (класс, сдвиг) → n, $, $ при tip ≤ 0.15
    for r in rows:
        k = where.get(r["tx"][:14])
        cls = "Atlas" if r["atlas"] else "не-Atlas"
        if k is None or k[0] != r["blk"]:
            off = "≥k+4/вне окна"
        else:
            tr = [i for i, _kd in tblk[r["blk"]] if i <= k[1]]
            off = f"k+{k[1] - max(tr)}" if tr else "до триггера"
        a_ = agg[(cls, off)]
        a_[0] += 1
        a_[1] += r["prize"]
        a_[2] += r["prize"] if r["tip"] <= 0.15 else 0.0
    print(f"\n3. С1 — ликвидации Morpho в блоках триггеров: {len(rows)}")
    for (cls, off), (n, s, s15) in sorted(agg.items(), key=lambda x: (x[0][0], x[0][1])):
        print(f"   {cls:8s} {off:14s} n={n:4d} ${s:10,.0f}   из них tip≤0.15: ${s15:,.0f}")
    mine = defaultdict(int)
    for h in ours:
        k = where.get(h[:14])
        if k is None:
            mine["вне окна"] += 1
        else:
            tr = [i for i, _kd in tblk.get(k[0], []) if i <= k[1]]
            mine[f"k+{k[1] - max(tr)}" if tr else "без триггера"] += 1
    print(f"\n   наши выстрелы по кадрам: {dict(mine) or '—'} (всего в журнале {len(ours)})")


if __name__ == "__main__":
    main()
