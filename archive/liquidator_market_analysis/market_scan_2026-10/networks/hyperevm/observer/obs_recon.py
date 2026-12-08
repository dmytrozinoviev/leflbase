#!/usr/bin/env python3
"""Наблюдатель HyperLend, шаг 0 — разведка RedStone (README §13).

Для каждого источника цены резервов HyperLend (AaveOracle.getSourceOfAsset): feed id, адаптер, порог подписантов;
у составных источников — что внутри (перебор известных геттеров). Плюс разбор последних пушей релейера:
какие feed id пушатся, сколько пакетов, точек в пакете, подписанты.

    python obs_recon.py --rpc https://hyperliquid-rpc.publicnode.com --h1 h1_census.json
"""
import argparse
import json
import time
import urllib.request

from eth_abi import decode
from eth_utils import keccak

POOL = "0x00a89d7a5a02160f20150ebea7a2b5e4879a1a8b"
ADAPTERS = ["0xe4ae88743c3834d0c492eabc47384c84bcadc6a6", "0x24c8964338deb5204b096039147b8e8c3aea42cc"]
MARKER = "000002ed57011e0000"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 radar-research"}


def S(sig):
    return "0x" + keccak(text=sig)[:4].hex()


def rpc(url, m, p):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
    for i in range(4):
        try:
            r = json.loads(urllib.request.urlopen(urllib.request.Request(url, body, UA), timeout=30).read())
            return r.get("result"), r.get("error")
        except Exception:                               # noqa: BLE001
            time.sleep(1 + i)
    return None, "сбой узла"


def call(url, to, data):
    r, e = rpc(url, "eth_call", [{"to": to, "data": data}, "latest"])
    return None if e or not r or r == "0x" else r


def b32s(h):
    try:
        return bytes.fromhex(h[2:66]).rstrip(b"\0").decode()
    except Exception:                                   # noqa: BLE001
        return h[:66]


GETTERS = ["getDataFeedId()", "getPriceFeedAdapter()", "getDataFeedIds()", "description()", "decimals()",
           "PRIMARY_SOURCE()", "primarySource()", "primary()", "SECONDARY_SOURCE()", "secondary()", "fundamental()",
           "market()", "getSources()", "source()", "FEED()", "feed()", "ratioFeed()", "baseFeed()", "RATIO_FEED()",
           "BASE_FEED()", "assetToUsd()", "rateProvider()", "getRate()", "latestAnswer()", "owner()", "aggregator()"]


def probe_contract(url, a, depth=0, seen=None):
    seen = seen or set()
    if a in seen or depth > 2:
        return {}
    seen.add(a)
    out = {}
    for g in GETTERS:
        r = call(url, a, S(g))
        if r is None:
            continue
        if g in ("getDataFeedId()",):
            out[g] = b32s(r)
        elif g == "description()":
            try:
                out[g] = decode(["string"], bytes.fromhex(r[2:]))[0]
            except Exception:                           # noqa: BLE001
                pass
        elif g == "getDataFeedIds()":
            try:
                out[g] = [x.rstrip(b"\0").decode() for x in decode(["bytes32[]"], bytes.fromhex(r[2:]))[0]]
            except Exception:                           # noqa: BLE001
                pass
        elif len(r) == 66 and r[2:26] == "0" * 24 and int(r, 16) > 2 ** 100:
            sub = "0x" + r[26:]
            code, _ = rpc(url, "eth_getCode", [sub, "latest"])
            out[g] = {"addr": sub, "code": (len(code) - 2) // 2 if code else 0}
            if code and len(code) > 2 and g not in ("owner()",):
                out[g]["inner"] = probe_contract(url, sub, depth + 1, seen)
        else:
            out[g] = int(r[:66], 16) if len(r) >= 66 else r
    return out


def parse_payload(inp):
    h = inp[2:]
    i = h.rfind(MARKER)
    b = bytes.fromhex(h[:i])
    p = len(b)
    msz = int.from_bytes(b[p - 3:p], "big")
    meta = b[p - 3 - msz:p - 3].decode(errors="replace")
    p = p - 3 - msz
    cnt = int.from_bytes(b[p - 2:p], "big"); p -= 2
    pk = []
    for _ in range(cnt):
        sig = b[p - 65:p]; p -= 65
        npts = int.from_bytes(b[p - 3:p], "big"); p -= 3
        vsz = int.from_bytes(b[p - 4:p], "big"); p -= 4
        ts = int.from_bytes(b[p - 6:p], "big"); p -= 6
        pts = []
        for _k in range(npts):
            v = int.from_bytes(b[p - vsz:p], "big"); p -= vsz
            fid = b[p - 32:p].rstrip(b"\0").decode(errors="replace"); p -= 32
            pts.append((fid, v))
        pk.append({"ts": ts, "npts": npts, "vsz": vsz, "points": pts[::-1], "sig": sig.hex()[:10]})
    head = b[:p]
    return {"meta": meta, "count": cnt, "packages": pk[::-1], "head_len": len(head), "head": head.hex()[:200]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rpc", default="https://hyperliquid-rpc.publicnode.com")
    ap.add_argument("--h1", required=True)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    R = a.rpc
    h1 = json.load(open(a.h1))
    hl = [p for p in h1["aave"] if p["pool"] == POOL][0]
    res = {"sources": {}, "adapters": {}, "pushes": []}
    for r in hl["reserves"]:
        src = call(R, hl["oracle"], S("getSourceOfAsset(address)") + r["asset"][2:].rjust(64, "0"))
        sa = "0x" + src[26:] if src else r["source"]["addr"]
        info = probe_contract(R, sa)
        res["sources"][r["sym"]] = {"addr": sa, **info}
        print(f"\n{r['sym']:20s} {sa} {json.dumps(info, ensure_ascii=False)[:900]}")
    for ad in ADAPTERS:
        info = {}
        for g in ("getUniqueSignersThreshold()", "getDataFeedIds()", "getDataTimestampFromLatestUpdate()"):
            r = call(R, ad, S(g))
            if r and g == "getDataFeedIds()":
                info[g] = [x.rstrip(b"\0").decode() for x in decode(["bytes32[]"], bytes.fromhex(r[2:]))[0]]
            elif r:
                info[g] = int(r[:66], 16)
        signers = []
        for i in range(0, 0):
            pass
        res["adapters"][ad] = info
        print(f"\nадаптер {ad}: {json.dumps(info)[:600]}")
    hd = int(rpc(R, "eth_blockNumber", [])[0], 16)
    logs, _ = rpc(R, "eth_getLogs", [{"fromBlock": hex(hd - 900), "toBlock": hex(hd), "address": ADAPTERS}])
    txs = []
    for x in logs or []:
        if x["transactionHash"] not in txs:
            txs.append(x["transactionHash"])
    print(f"\nпушей за 900 блоков: {len(txs)}")
    for h in txs[-6:]:
        t, _ = rpc(R, "eth_getTransactionByHash", [h])
        rc, _ = rpc(R, "eth_getTransactionReceipt", [h])
        pl = parse_payload(t["input"])
        fids = []
        if t["input"][:10] == "0xb7a16251":
            try:
                fids = [x.rstrip(b"\0").decode() for x in decode(["bytes32[]"], bytes.fromhex(t["input"][10:]))[0]]
            except Exception:                           # noqa: BLE001
                fids = ["(не разобрано)"]
        row = {"tx": h, "to": t["to"], "from": t["from"], "sel": t["input"][:10], "feeds": fids,
               "gas_used": int(rc["gasUsed"], 16), "len": len(t["input"]) // 2,
               "meta": pl["meta"], "count": pl["count"], "head_len": pl["head_len"],
               "packages": [{"ts": q["ts"], "npts": q["npts"], "vsz": q["vsz"], "points": q["points"][:6]} for q in pl["packages"]]}
        res["pushes"].append(row)
        print(json.dumps(row, ensure_ascii=False)[:1500])
    if a.out:
        json.dump(res, open(a.out, "w"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
