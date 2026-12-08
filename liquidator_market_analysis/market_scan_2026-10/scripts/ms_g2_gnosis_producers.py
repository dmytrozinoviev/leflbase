#!/usr/bin/env python3
"""G2 (14.10): Gnosis — кто собирает блоки (неделя, выборка). Только чтение.

Выборка каждого --step-го блока за --days: получатель комиссии (`miner` = fee recipient предлагающего), extraData
(подпись клиента / оператора), число tx, пустые блоки. Плюс beacon (rpc-gbc.gnosischain.com): proposer_index по слотам
той же выборки и доля пропущенных слотов. География предлагающих из публичных данных не извлекается (IP пиров ни один
публичный beacon-API не отдаёт) — G2 показывает концентрацию операторов, а не места.

    python ms_g2_gnosis_producers.py --days 7 --step 40 --out g2.json.gz > report.txt
"""
import argparse, gzip, json, sys, time, urllib.request
from collections import Counter

EL = "https://rpc.gnosischain.com"
CL = "https://rpc-gbc.gnosischain.com"


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


def batch(calls, tries=5):
    body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    for k in range(tries):
        try:
            r = urllib.request.Request(EL, body, {"Content-Type": "application/json", "User-Agent": "g2"})
            res = sorted(json.load(urllib.request.urlopen(r, timeout=30)), key=lambda x: x["id"])
            return [x.get("result") for x in res]
        except Exception as e:      # noqa: BLE001
            log(f"batch: {str(e)[:80]}")
            time.sleep(2 + 3 * k)
    return [None] * len(calls)


def cl(path):
    r = urllib.request.Request(CL + path, headers={"User-Agent": "g2"})
    return json.load(urllib.request.urlopen(r, timeout=15))


def xd(h):
    try:
        s = bytes.fromhex(h[2:]).decode("utf-8", "replace")
        s = "".join(c if c.isprintable() else "·" for c in s).strip("·").strip()
        return s or h[:18]
    except Exception:               # noqa: BLE001
        return h[:18]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--step", type=int, default=40)
    ap.add_argument("--cl-sample", type=int, default=400, help="сколько слотов спросить у beacon")
    ap.add_argument("--out", default="")
    a = ap.parse_args()

    head = int(batch([("eth_blockNumber", [])])[0], 16)
    nums = list(range(head - int(a.days * 86400 / 5), head, a.step))
    blocks = []
    for i in range(0, len(nums), 20):
        for b in batch([("eth_getBlockByNumber", [hex(n), False]) for n in nums[i:i + 20]]):
            if b:
                blocks.append({"n": int(b["number"], 16), "ts": int(b["timestamp"], 16), "miner": b["miner"].lower(),
                               "extra": xd(b["extraData"]), "ntx": len(b["transactions"]),
                               "gas": int(b["gasUsed"], 16)})
        if i % 1000 == 0:
            log(f"блоки {i}/{len(nums)}")
    tot = len(blocks) or 1
    print(f"G2 Gnosis: {len(blocks)} блоков за {a.days:.0f} сут (каждый {a.step}-й, {nums[0]}…{nums[-1]})")
    m = Counter(b["miner"] for b in blocks)
    print(f"\nполучателей комиссии: {len(m)}; топ-1 {m.most_common(1)[0][1] / tot:.1%}, топ-5 "
          f"{sum(c for _, c in m.most_common(5)) / tot:.1%}, топ-20 {sum(c for _, c in m.most_common(20)) / tot:.1%}")
    for k, c in m.most_common(15):
        print(f"  {k}  {c / tot:6.1%}")
    e = Counter(b["extra"] for b in blocks)
    print("\nextraData (клиент / оператор), топ-15:")
    for k, c in e.most_common(15):
        print(f"  {k[:40]:40}  {c / tot:6.1%}")
    print(f"\nпустых блоков (0 tx): {sum(1 for b in blocks if b['ntx'] == 0) / tot:.1%}; "
          f"tx в блоке p50 {sorted(b['ntx'] for b in blocks)[tot // 2]}")
    # пропуски слотов по меткам времени соседних блоков выборки нельзя — берём beacon
    miss = 0
    props = Counter()
    try:
        h = int(cl("/eth/v1/beacon/headers/head")["data"]["header"]["message"]["slot"])
        for s in range(h - a.cl_sample * 7, h, 7):
            try:
                d = cl(f"/eth/v1/beacon/headers/{s}")["data"]["header"]["message"]
                props[int(d["proposer_index"])] += 1
            except Exception:       # noqa: BLE001
                miss += 1
            time.sleep(0.05)
        n = sum(props.values()) + miss
        print(f"\nbeacon: {n} слотов (каждый 7-й до {h}); пропущено {miss / max(1, n):.1%}; разных предлагающих "
              f"{len(props)} из {sum(props.values())} блоков (повторов почти нет — валидаторов сотни тысяч)")
    except Exception as e2:         # noqa: BLE001
        print(f"\nbeacon недоступен: {str(e2)[:80]}")
    if a.out:
        json.dump({"blocks": blocks, "props": props, "miss": miss}, gzip.open(a.out, "wt"))


if __name__ == "__main__":
    main()
