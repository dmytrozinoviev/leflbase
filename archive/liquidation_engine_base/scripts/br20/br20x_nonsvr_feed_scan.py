#!/usr/bin/env python3
"""BR20x (13.10.2026): каким ещё активам нужен выстрел по transmit (SVR_TRANSMIT_ASSETS, BR20b) — по данным BR20-1.

BR20b стреляет по AnswerUpdated фида БЕЗ SVR: цена такого фида применяется в блоке transmit, и остатки берут
в том же/следующем флешблоке. Вопрос: у каких рынков Morpho Base, кроме cbETH/USDC 0x0ca10126 (CBETH/USD),
цена приходит с обычного OCR2 и есть ли там деньги.

  1. Рынки Morpho Base с долгом > $50k (Morpho API) → оракул → BASE/QUOTE_FEED_1/2 → aggregator() →
     typeAndVersion(): DualAggregator = SVR, AccessControlledOCR2Aggregator = transmit применяет цену сразу,
     без aggregator() = не Chainlink (Pyth/Stork/RedStone-порт, адаптер).
  2. Деньги: br20_missed.json (все не-Atlas ликвидации Morpho Base за 30 дн, любой fr) и rows.jsonl BR20-1
     (триггер по рынку) → премия по паре и по рынку для класса transmit.
Только чтение, бесплатные узлы. Запуск: python br20x_nonsvr_feed_scan.py br20_missed.json rows.jsonl
"""
import collections
import json
import sys
import urllib.request

RPCS = ["https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.llamarpc.com"]
SEL_FEEDS = {"B1": "0xf50a4718", "B2": "0xdc53858c", "Q1": "0x56095e11", "Q2": "0xacfbd39e"}  # BASE/QUOTE_FEED_1/2()
SEL_DESC, SEL_AGG, SEL_TV = "0x7284e416", "0x245a7bfc", "0x181f5a77"     # description/aggregator/typeAndVersion


def _post(url, body, timeout=20):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json",
                                                                  "User-Agent": "radar-research"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def call(to, data):
    for u in RPCS:
        try:
            r = _post(u, {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                          "params": [{"to": to, "data": data}, "latest"]})
            if "result" in r:
                return r["result"]
        except Exception:                                  # noqa: BLE001
            pass
    return None


def as_str(r):
    if not r or len(r) < 130:
        return None
    b = bytes.fromhex(r[2:])
    return b[64:64 + int.from_bytes(b[32:64], "big")].decode(errors="replace")


def as_addr(r):
    return ("0x" + r[-40:]) if r and len(r) >= 66 and int(r, 16) else None


_feed = {}


def feed_info(f):
    if f not in _feed:
        agg = as_addr(call(f, SEL_AGG))
        tv = as_str(call(agg, SEL_TV)) if agg else None
        kind = "SVR" if tv and "Dual" in tv else "OCR2" if tv and "OCR" in tv else "не-Chainlink"
        _feed[f] = (as_str(call(f, SEL_DESC)), kind)
    return _feed[f]


MISSED, ROWS = sys.argv[1], sys.argv[2]
q = ('{ markets(first: 200, orderBy: BorrowAssetsUsd, orderDirection: Desc, where:{chainId_in:[8453]}) '
     '{ items { marketId lltv oracle{ address } collateralAsset{symbol} loanAsset{symbol} state{borrowAssetsUsd} } } }')
markets = [m for m in _post("https://blue-api.morpho.org/graphql", {"query": q}, 40)["data"]["markets"]["items"]
           if m["collateralAsset"] and (m["state"]["borrowAssetsUsd"] or 0) > 50_000]

prem_pair = collections.defaultdict(float)
for r in json.load(open(MISSED)):
    prem_pair[f'{r["c"]}/{r["d"]}'] += r["prem"] or 0
prem_transmit = collections.defaultdict(float)
for line in open(ROWS):
    r = json.loads(line)
    if r["cls"] == "transmit":
        prem_transmit[r["mid"]] += r["prem"] or 0

print(f"BR20x — фиды оракулов {len(markets)} рынков Morpho Base (долг > $50k) и не-Atlas премия за 30 дн\n")
print("Рынки, где хотя бы один фид — обычный OCR2 (transmit применяет цену сразу):")
for m in markets:
    o = (m["oracle"] or {}).get("address")
    feeds = []
    for k, sel in SEL_FEEDS.items():
        f = as_addr(call(o, sel)) if o else None
        if f:
            feeds.append((k,) + feed_info(f))
    if not any(kind == "OCR2" for _, _, kind in feeds):
        continue
    pair = f'{m["collateralAsset"]["symbol"]}/{m["loanAsset"]["symbol"]}'
    print(f'  {m["marketId"][:12]} {pair:16s} долг ${m["state"]["borrowAssetsUsd"] / 1e6:7.2f}M '
          f'lltv {int(m["lltv"]) / 1e18:.3f}  премия пары ${prem_pair.get(pair, 0):>8,.0f}  '
          f'transmit рынка ${prem_transmit.get(m["marketId"][:12], 0):>8,.0f}  | '
          + "; ".join(f"{k}:{d}[{kind}]" for k, d, kind in feeds))
