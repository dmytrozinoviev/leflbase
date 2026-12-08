"""С4b: реплей services/base_time на реальных блоках Base Sepolia (Denim с 21.10 18:00 UTC).

Прогноз без RPC (генезис Sepolia + метка) против eth_getBlockByNumber: timestamp/timestampMs по выборке
номеров от метки до головы, плотные отрезки у метки и у головы; first_block_at / apply_block — против
бинпоиска по цепи. Без якоря из заголовков (проверяем и формулу «родитель + 2 с»).
С4d: второй проход — состояние Denim из реальных заголовков у метки (`observe_head`): ждём confirmed на
первом 200-мс шаге, первый блок = плановый, и те же сверки с якорем из цепи; третий — старт посреди Denim
(первая пара заголовков у головы, как рестарт после 05.11): первый блок обязан выйти тем же.

    ./venv/bin/python scripts/base_time_replay.py [--rpc https://sepolia.base.org] [--samples 400]
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from services import base_time as bt  # noqa: E402

SEP_ACT = 1792605600
SEP_G = 1792605598 - 2 * 48418655


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://sepolia.base.org")
    ap.add_argument("--samples", type=int, default=400)
    ap.add_argument("--seed", type=int, default=31)
    a = ap.parse_args()
    config.BASE_GENESIS_TS, config.DENIM_ACTIVATION_TS = SEP_G, SEP_ACT
    rnd = random.Random(a.seed)
    cache: dict = {}

    def rpc(m, p):
        r = urllib.request.Request(a.rpc, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                   {"Content-Type": "application/json", "User-Agent": "radar-c4b"})
        j = json.load(urllib.request.urlopen(r, timeout=20))
        if "result" not in j:
            raise RuntimeError(j.get("error"))
        return j["result"]

    def blk(n):
        if n not in cache:
            x = rpc("eth_getBlockByNumber", [hex(n), False])
            cache[n] = (int(x["timestamp"], 16), int(x["timestampMs"], 16) if x.get("timestampMs") else None)
        return cache[n]

    head = int(rpc("eth_blockNumber", []), 16)
    nd = bt.denim_block()
    nums = set(range(nd - 5, nd + 30)) | set(range(head - 30, head + 1))
    nums |= {rnd.randrange(nd, head) for _ in range(a.samples)}
    evs = [(rnd.choice([rnd.randrange(nd - 50, nd + 50), rnd.randrange(nd, head - 2000)]),
            rnd.choice([0, 1, 2, 3, 10, 12, 60, 300])) for _ in range(40)]
    fails = 0
    for label in ("план (без заголовков)", "С4d: состояние из заголовков", "С4d: старт посреди Denim"):
        if label.startswith("С4d"):
            bt.reset()
            changed = []
            span = range(nd - 5, nd + 3) if "заголовков" in label else range(head - 30, head - 28)
            for n in span:
                ts, ms = blk(n)
                c = bt.observe_head(n, ms or ts * 1000, exact=ms is not None)
                if c:
                    changed.append((n, c))
            ok = [c for _, c in changed] == ["confirmed"] and bt.denim_block() == nd
            print(f"[{label}] переходы {changed}; первый блок Denim {bt.denim_block()} (план {nd}) "
                  f"{'✅' if ok else '✗'}")
            fails += 0 if ok else 1
        fails += _check(label, bt, blk, nums, nd, head, evs, a.samples)
    print(f"RPC-вызовов: {len(cache) + 1}")
    return 1 if fails else 0


def _check(label, bt, blk, nums, nd, head, evs, samples) -> int:
    bad = []
    for n in sorted(nums):
        ts, ms = blk(n)
        if bt.ts(n) != ts or (ms is not None and bt.ts_ms(n) != ms):
            bad.append((n, ts, ms, bt.ts(n), bt.ts_ms(n)))
    print(f"[{label}] блоки: {len(nums)} (у метки 35, у головы 31, выборка {samples}) от {nd - 5} до {head}; "
          f"расхождений ts/timestampMs: {len(bad)}")
    for b in bad[:10]:
        print("  ✗", b)

    def chain_first_at(x, lo, hi):           # первый блок с timestamp ≥ x на цепи
        while lo < hi:
            m = (lo + hi) // 2
            if blk(m)[0] >= x:
                hi = m
            else:
                lo = m + 1
        return lo

    bad2 = 0
    checks = 0
    for ev, c in evs:
        want = chain_first_at(blk(ev)[0] + c + 1, ev, ev + c * 5 + 20)
        got = bt.apply_block(ev, c)
        checks += 1
        if got != want:
            bad2 += 1
            print(f"  ✗ apply_block ev={ev} cutoff={c}: прогноз {got}, цепь {want}")
    print(f"[{label}] apply_block (N* = первый блок с ts > ts(ev)+cutoff) против бинпоиска по цепи: "
          f"{checks - bad2}/{checks}")
    return (1 if bad else 0) + (1 if bad2 else 0)


if __name__ == "__main__":
    sys.exit(main())
