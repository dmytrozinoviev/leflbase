#!/usr/bin/env python3
"""G11 Gnosis: реплей обнаружения — поймали бы мы ликвидацию ДО блока transmit, зная цену из calldata (G7).

Для каждого из 204 событий R1y / G6 (Aave V3 Gnosis, ≥ $5, 365 сут): b0 — блок, после которого позиция
ликвидируема, в нём transmit-ы (G6 `tb0`). Ядро в pending видит transmit → декодирует медиану (G7) → симулирует
состояние после него: eth_call на блоке b0 − 1 со state override агрегатора(ов) этого transmit (код, отдающий
новую цену на latestAnswer / latestRoundData) и blockOverrides.time = ts(b0) → Pool.getUserAccountData(заёмщик).
Цену и HF считает сам пул (адаптеры CAPO, e-mode, проценты) — своей модели HF не нужно.

  HF_до   — без подмены на b0 − 1 (должно быть ≥ 1: позиция ещё не ликвидируема);
  HF_прог — с подменой (прогноз ядра); поймали = HF_прог < 1;
  HF_факт — на блоке b0 (по факту < 1).

    python ms_g11_gnosis_detect_replay.py --g6 g6_leaders.json.gz > g11_detect.txt
"""
import argparse, gzip, json, sys, time, urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode
from eth_utils import keccak

sys.path.insert(0, __import__("os").path.dirname(__file__))
from ms_g7_gnosis_ocr_decode import decode_transmit  # noqa: E402

RPC = "https://rpc.gnosischain.com"
POOL = "0xb50201558B00496A145fE76f7424749556E326D8"
LIQ = "0x" + keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()


def post(m, p):
    for i in range(6):
        try:
            req = urllib.request.Request(RPC, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                         {"Content-Type": "application/json", "User-Agent": "g11/1"})
            r = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "error" in r:
                raise RuntimeError(r["error"])
            return r["result"]
        except RuntimeError:
            raise
        except Exception:                               # noqa: BLE001
            time.sleep(1 + 2 * i)
    raise RuntimeError(m)


def fake_agg(answer, ts):
    """Байткод агрегатора: latestRoundData() 0xfeaf968c → (1, answer, ts, ts, 1); любой другой селектор → answer."""
    w = lambda x: x.to_bytes(32, "big", signed=True).hex()   # noqa: E731
    head = "60003560e01c" "8063feaf968c14603957"                       # sel; == latestRoundData → 0x39
    ret = "7f" + w(answer) + "60005260206000f3"                         # return answer
    code = (head + ret +
            "5b" "6001600052" "7f" + w(answer) + "602052" "7f" + w(ts) + "604052" "7f" + w(ts) + "606052"
            "6001608052" "60a06000f3")
    assert len(head + ret) == 0x39 * 2, "сдвиг метки"
    return "0x" + code


def hf(user, block, so=None, bo=None):
    p = [{"to": POOL, "data": "0x" + (keccak(text="getUserAccountData(address)")[:4] + encode(["address"], [user])).hex()}, hex(block)]
    if so or bo:
        p += [so or {}, bo or {}]
    r = post("eth_call", p)
    return decode(["uint256"] * 6, bytes.fromhex(r[2:]))[5] / 1e18


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--g6", required=True)
    a = ap.parse_args()
    ev = json.load(gzip.open(a.g6, "rt"))

    def one(e):
        b0 = e["b0"]
        rec = {"b0": b0, "N": e["N"], "pp": e["pp"], "d": e["d"], "tx": e["tx"]}
        try:
            rc = post("eth_getTransactionReceipt", [e["tx"]])
            lg = [l for l in rc["logs"] if l["topics"][0] == LIQ and l["address"].lower() == POOL.lower()]
            rec["user"] = user = "0x" + lg[0]["topics"][3][-40:]
            blk = post("eth_getBlockByNumber", [hex(b0), True])
            ts = int(blk["timestamp"], 16)
            so, feeds = {}, []
            for i, agg in e["tb0"]:
                t = blk["transactions"][i]
                d = decode_transmit(t["to"], t["input"])
                if not d:
                    continue
                so[d[0]] = {"code": fake_agg(d[1], ts)}
                feeds.append(d[0])
            rec["n_tr"] = len(so)
            rec["hf_before"] = hf(user, b0 - 1)
            rec["hf_pred"] = hf(user, b0 - 1, so, {"time": hex(ts), "number": hex(b0)}) if so else None
            rec["hf_fact"] = hf(user, b0)
        except Exception as ex:                         # noqa: BLE001
            rec["err"] = str(ex)[:150]
        return rec

    with ThreadPoolExecutor(6) as ex:
        R = list(ex.map(one, ev))

    ok = [r for r in R if "err" not in r and r.get("hf_pred") is not None]
    caught = [r for r in ok if r["hf_pred"] < 1]
    tot = sum(r["pp"] for r in R)
    print(f"G11 Gnosis — реплей обнаружения по цене из transmit (state override агрегатора на b0−1), {len(R)} событий, премия ${tot:,.0f}")
    print(f"  посчитано {len(ok)}; ошибок {sum('err' in r for r in R)}; без декодируемого transmit {sum(r.get('hf_pred') is None and 'err' not in r for r in R)}")
    print(f"  HF_до ≥ 1 (ещё не ликвидируема до блока): {sum(r['hf_before'] >= 1 for r in ok)}/{len(ok)}")
    print(f"  🎯 поймали (HF_прог < 1): {len(caught)}/{len(ok)} событий, премия ${sum(r['pp'] for r in caught):,.0f} из ${sum(r['pp'] for r in ok):,.0f}")
    print(f"  HF_факт < 1 на b0: {sum(r['hf_fact'] < 1 for r in ok)}/{len(ok)}")
    dd = [abs(r["hf_pred"] - r["hf_fact"]) / r["hf_fact"] for r in ok]
    dd.sort()
    if dd:
        print(f"  |HF_прог − HF_факт| / HF_факт: p50 {dd[len(dd) // 2]:.1e}, p99 {dd[int(len(dd) * .99)]:.1e}, max {dd[-1]:.1e}")
    miss = [r for r in ok if r["hf_pred"] >= 1]
    if miss:
        print(f"\n  промахи ({len(miss)}, премия ${sum(r['pp'] for r in miss):,.0f}):")
        for r in sorted(miss, key=lambda r: -r["pp"])[:20]:
            print(f"    b0 {r['b0']} ${r['pp']:,.0f} заёмщик {r['user'][:12]} HF до {r['hf_before']:.6f} прог {r['hf_pred']:.6f} факт {r['hf_fact']:.6f} transmit {r['n_tr']}")
    for r in [r for r in R if "err" in r][:10]:
        print(f"  ✗ b0 {r['b0']} {r['err']}")
    print("\n  по Δ = N − b0 (поймали / всего): " + ", ".join(f"Δ{k} {sum(1 for r in ok if r['d'] == k and r in caught)}/{v}"
                                                         for k, v in sorted(Counter(r["d"] for r in ok).items())[:6]))


if __name__ == "__main__":
    main()
