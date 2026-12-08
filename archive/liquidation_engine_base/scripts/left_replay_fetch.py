"""LEFT (13.11): данные повтора — остатки Atlas сверх его потолка (≈30 ликвидаций на metacall) и ставки их победителей.

Вход: журнал le-base с MORPHO_MISSED (journalctl -o cat | grep MORPHO_MISSED). Раунд = блок с ≥ MIN_ATLAS ликвидациями
Atlas. Остаток раунда = чужая ликвидация в блоках [B, B+WINDOW] того же залога с долгом < минимального долга Atlas в B
(ранг ниже потолка). По цепи — tx победителя: индекс в блоке, ставка (effectiveGasPrice − base), газ, комиссия.
Выход: JSON-строки по раундам. Только stdlib.

usage: left_replay_fetch.py missed.log out.jsonl [MIN_ATLAS=28] [WINDOW=50]
"""
import json
import re
import sys
import time
import urllib.request
from collections import defaultdict

URLS = ("https://base-rpc.publicnode.com", "https://base.drpc.org", "https://mainnet.base.org")
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_LIQ = "0xa4946ede45d0c6f06a0f5ce92c9ad3b4751452d2fe0e25010783bcab57a67e41"
RX = re.compile(r"MORPHO_MISSED\] (\S+) (\S+) repaid≈\$([\d,]+) premium≈\$([\d,.]+) by (\S+)( 🏛ATLAS)?.* "
                r"block=(\d+) \(([^,]+), hf_last=(\S+)\)")


def rpc(method, params):
    err = None
    for i in range(15):
        try:
            req = urllib.request.Request(URLS[i % len(URLS)], json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                {"content-type": "application/json", "user-agent": "Mozilla/5.0"})
            r = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if r.get("result") is not None:
                return r["result"]
            err = r.get("error")
        except Exception as e:                       # noqa: BLE001 — публичные узлы: 429/таймауты, крутим дальше
            err = e
        time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"rpc {method}: {err}")


def main() -> int:
    src, out = sys.argv[1], sys.argv[2]
    min_atlas = int(sys.argv[3]) if len(sys.argv) > 3 else 28
    window = int(sys.argv[4]) if len(sys.argv) > 4 else 50
    rows = defaultdict(lambda: {"A": [], "N": []})
    for line in open(src, encoding="utf-8"):
        m = RX.search(line)
        if not m:
            continue
        rec = {"pair": m.group(1), "borrower": m.group(2).lower(), "debt": float(m.group(3).replace(",", "")),
               "prize": float(m.group(4).replace(",", "")), "by": m.group(5), "blk": int(m.group(7)),
               "addr": m.group(8), "hf": m.group(9)}
        rows[rec["blk"]]["A" if m.group(6) else "N"].append(rec)
    blocks = sorted(rows)
    n_out = 0
    with open(out, "w", encoding="utf-8") as fo:
        for b in blocks:
            atl = rows[b]["A"]
            if len(atl) < min_atlas:
                continue
            colls = {r["pair"].split("/")[0] for r in atl}
            min_debt = min(r["debt"] for r in atl if r["pair"].split("/")[0] in colls)
            left = []
            seen = set()
            for bb in range(b, b + window + 1):
                for r in rows.get(bb, {}).get("N", []) if bb in rows else []:
                    if r["pair"].split("/")[0] in colls and r["debt"] < min_debt and r["borrower"] not in seen:
                        seen.add(r["borrower"])
                        left.append(r)
            by_blk = defaultdict(list)
            for r in left:
                by_blk[r["blk"]].append(r)
            for bb, rs in by_blk.items():
                blk = rpc("eth_getBlockByNumber", [hex(bb), False])
                base = int(blk["baseFeePerGas"], 16)
                logs = rpc("eth_getLogs", [{"fromBlock": hex(bb), "toBlock": hex(bb), "address": MORPHO,
                                            "topics": [T_LIQ]}])
                tx_of = {"0x" + lg["topics"][3][-40:]: lg["transactionHash"] for lg in logs}
                # в журнале адрес заёмщика усечён (0x + 8 hex) — сопоставление по префиксу
                by_pref = defaultdict(list)
                for a, h_ in tx_of.items():
                    by_pref[a[:10]].append(h_)
                rc_cache = {}
                for r in rs:
                    hs = by_pref.get(r["borrower"][:10], [])
                    if len(hs) != 1:
                        continue
                    h = hs[0]
                    if h not in rc_cache:
                        rc_cache[h] = rpc("eth_getTransactionReceipt", [h])
                    rc = rc_cache[h]
                    egp = int(rc["effectiveGasPrice"], 16)
                    r.update({"tx": h, "idx": int(rc["transactionIndex"], 16), "tip_gwei": (egp - base) / 1e9,
                              "gas_used": int(rc["gasUsed"], 16), "base_gwei": base / 1e9,
                              "fee_eth": (int(rc["gasUsed"], 16) * egp + int(rc.get("l1Fee", "0x0"), 16)) / 1e18,
                              "n_in_tx": sum(1 for v in tx_of.values() if v == h)})
            fo.write(json.dumps({"blk": b, "n_atlas": len(atl), "atlas_prize": sum(r["prize"] for r in atl),
                                 "min_atlas_debt": min_debt, "colls": sorted(colls), "left": left}) + "\n")
            n_out += 1
            print(f"{b}: Atlas {len(atl)} мин.долг ${min_debt:,.0f}; остатков {len(left)} "
                  f"${sum(r['prize'] for r in left):,.0f}", flush=True)
    print(f"раундов {n_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
