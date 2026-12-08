#!/usr/bin/env python3
"""R1 Robinhood Chain: рынки Morpho из скана — параметры, состояние, токен залога, оракул и его фиды (K1, R5).

Только eth_call на latest (официальный узел, темп 1.2 с — лимит устойчивого потока, README §10.6).
Выход: <out>.json + сводка в stdout.
"""
import argparse
import json
import time
import urllib.request

from eth_abi import decode
from eth_utils import keccak

RPC = "https://rpc.mainnet.chain.robinhood.com"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
GAP = 1.2
_last = [0.0]


def rpc(m, p):
    for i in range(5):
        w = _last[0] + GAP - time.time()
        if w > 0:
            time.sleep(w)
        _last[0] = time.time()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(RPC, body, UA), timeout=30) as r:
                d = json.loads(r.read())
        except Exception as e:                          # noqa: BLE001 — 429/таймаут → пауза и повтор
            time.sleep(10 * (i + 1))
            last = str(e)
            continue
        if "error" in d:
            raise ValueError(str(d["error"])[:160])
        return d["result"]
    raise RuntimeError(f"{m}: {last}")


def sel(sig):
    return keccak(text=sig)[:4].hex()


def call(to, sig, args_hex="", types=None):
    """eth_call; types — типы ответа (None → сырой hex). Реверт/пусто → None."""
    try:
        r = rpc("eth_call", [{"to": to, "data": "0x" + sel(sig) + args_hex}, "latest"])
    except ValueError:
        return None
    if r in (None, "0x"):
        return None
    if types is None:
        return r
    try:
        v = decode(types, bytes.fromhex(r[2:]))
        return v[0] if len(v) == 1 else list(v)
    except Exception:                                   # noqa: BLE001
        return None


def code_size(a):
    return (len(rpc("eth_getCode", [a, "latest"])) - 2) // 2


def impl_1967(a):
    s = rpc("eth_getStorageAt", [a, "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc", "latest"])
    return "0x" + s[-40:] if int(s, 16) else None


def a32(a):
    return a[2:].lower().rjust(64, "0")


def token(a):
    t = {"addr": a, "code": code_size(a), "impl": impl_1967(a),
         "name": call(a, "name()", types=["string"]), "symbol": call(a, "symbol()", types=["string"]),
         "decimals": call(a, "decimals()", types=["uint8"]), "totalSupply": call(a, "totalSupply()", types=["uint256"]),
         "owner": call(a, "owner()", types=["address"])}
    asset = call(a, "asset()", types=["address"])         # ERC-4626?
    if asset:
        t["erc4626"] = {"asset": asset, "totalAssets": call(a, "totalAssets()", types=["uint256"]),
                        "convertToAssets_1": call(a, "convertToAssets(uint256)", hex(10 ** (t["decimals"] or 18))[2:].rjust(64, "0"), ["uint256"])}
        t["asset_meta"] = {"name": call(asset, "name()", types=["string"]), "symbol": call(asset, "symbol()", types=["string"]),
                           "decimals": call(asset, "decimals()", types=["uint8"]), "code": code_size(asset)}
    return t


def feed(a):
    if not a or int(a, 16) == 0:
        return None
    f = {"addr": a, "code": code_size(a), "impl": impl_1967(a),
         "description": call(a, "description()", types=["string"]), "decimals": call(a, "decimals()", types=["uint8"]),
         "version": call(a, "version()", types=["uint256"]),
         "latestRoundData": call(a, "latestRoundData()", types=["uint80", "int256", "uint256", "uint256", "uint80"]),
         "aggregator": call(a, "aggregator()", types=["address"]), "typeAndVersion": call(a, "typeAndVersion()", types=["string"])}
    if f["latestRoundData"]:
        f["age_s"] = int(time.time()) - f["latestRoundData"][3]
    return f


def oracle(a):
    o = {"addr": a, "code": code_size(a), "impl": impl_1967(a), "price": call(a, "price()", types=["uint256"]),
         "owner": call(a, "owner()", types=["address"]), "typeAndVersion": call(a, "typeAndVersion()", types=["string"])}
    for g in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()", "BASE_VAULT()", "QUOTE_VAULT()"):
        v = call(a, g, types=["address"])
        if v and int(v, 16):
            o[g[:-2]] = feed(v) if "FEED" in g else v
    o["SCALE_FACTOR"] = call(a, "SCALE_FACTOR()", types=["uint256"])
    o["BASE_VAULT_CONVERSION_SAMPLE"] = call(a, "BASE_VAULT_CONVERSION_SAMPLE()", types=["uint256"])
    return o


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--markets", required=True, help="json: [[morpho, marketId], …]")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    res = []
    for morpho, mid in json.load(open(a.markets)):
        p = call(morpho, "idToMarketParams(bytes32)", mid[2:], ["address", "address", "address", "address", "uint256"])
        st = call(morpho, "market(bytes32)", mid[2:], ["uint128"] * 6)
        loan, coll, orc, irm, lltv = p
        r = {"morpho": morpho, "morpho_code": code_size(morpho), "id": mid, "loan": token(loan), "collateral": token(coll),
             "oracle": oracle(orc), "irm": irm, "lltv": lltv / 1e18,
             "state": dict(zip(["totalSupplyAssets", "totalSupplyShares", "totalBorrowAssets", "totalBorrowShares",
                                "lastUpdate", "fee"], st))}
        res.append(r)
        c, l, o = r["collateral"], r["loan"], r["oracle"]
        print(f"\n=== {c['symbol']}/{l['symbol']}  {mid[:12]}  LLTV {r['lltv']:.3f}  Morpho {morpho}")
        print(f"  долг {st[2] / 10 ** (l['decimals'] or 6):,.0f} {l['symbol']}, предложение {st[0] / 10 ** (l['decimals'] or 6):,.0f}")
        print(f"  залог {c['addr']} «{c['name']}» dec {c['decimals']} supply {(c['totalSupply'] or 0) / 10 ** (c['decimals'] or 18):,.0f}"
              f" code {c['code']} impl {c['impl']} owner {c['owner']}")
        if c.get("erc4626"):
            e = c["erc4626"]
            print(f"  ERC-4626 над {e['asset']} «{c['asset_meta']['name']}» ({c['asset_meta']['symbol']}), "
                  f"1 доля = {(e['convertToAssets_1'] or 0) / 10 ** (c['asset_meta']['decimals'] or 18):.6f}")
        px = (o["price"] or 0) / 1e36 * 10 ** ((c["decimals"] or 18) - (l["decimals"] or 6))
        print(f"  оракул {o['addr']} code {o['code']} impl {o['impl']} owner {o['owner']} → цена залога {px:.6f} {l['symbol']}")
        for k in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2"):
            f = o.get(k)
            if f:
                lr = f["latestRoundData"]
                ans = (lr[1] / 10 ** (f["decimals"] or 8)) if lr else None
                print(f"   {k} {f['addr']} «{f['description']}» {f['typeAndVersion'] or ''} ответ {ans} возраст {f.get('age_s')} с"
                      f" aggregator {f['aggregator']} impl {f['impl']} code {f['code']}")
        for k in ("BASE_VAULT", "QUOTE_VAULT"):
            if o.get(k):
                print(f"   {k} {o[k]}")
    json.dump(res, open(a.out, "w"), indent=1, default=str)


if __name__ == "__main__":
    main()
