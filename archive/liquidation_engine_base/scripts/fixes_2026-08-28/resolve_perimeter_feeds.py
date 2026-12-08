"""P1 (fixplan 2026-08-28): резолв НАСТОЯЩИХ Chainlink-фидов, которыми оцениваются рынки
Morpho нашего периметра.

Почему: рынок cbADA/USDC двигается по transmit'у Chainlink ADA/USD, а у нас ADA/USD нет ни
в CHAINLINK_FEEDS, ни в oracle_tx_worker.feed_map, ни в preconf-вотче — значит нет ~2с форы,
и позиция становится добычей ровно в блоке, где её забирает конкурент (§2.4 разбора).

Метод (тот же, что probe4.py в forensics_2026-08-28): blue-api → список рынков Base →
для рынков с коллатералем из периметра читаем ончейн `MorphoChainlinkOracleV2`:
BASE_FEED_1/2, QUOTE_FEED_1/2 → у каждого непустого фида description() + decimals() +
latestRoundData() + aggregator().

Только бесплатные публичные RPC (feedback_no_alchemy_for_adhoc_checks).
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from web3 import Web3

import config

RPCS = ["https://base.drpc.org", "https://base-rpc.publicnode.com",
        "https://base.gateway.tenderly.co", "https://1rpc.io/base"]
ENDPOINT = "https://blue-api.morpho.org/graphql"
CHAIN_ID = 8453

PERIMETER = {s.upper() for s in
             ("cbADA", "cbDOGE", "cbXRP", "SOL", "KTA", "USDe", "cbBTC", "WETH", "tBTC")}

MARKETS_Q = """
query M($chainId: Int!, $first: Int!, $skip: Int!) {
  markets(first: $first, skip: $skip,
          where: { chainId_in: [$chainId], borrowShares_gte: "1" }) {
    items { marketId oracleAddress lltv
            collateralAsset { address symbol decimals }
            loanAsset { address symbol decimals }
            state { borrowAssetsUsd } }
  }
}"""

ORACLE_ABI = [{"inputs": [], "name": n, "outputs": [{"name": "", "type": "address"}],
               "stateMutability": "view", "type": "function"}
              for n in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2")]
FEED_ABI = [
    {"inputs": [], "name": "description", "outputs": [{"name": "", "type": "string"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals", "outputs": [{"name": "", "type": "uint8"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "aggregator", "outputs": [{"name": "", "type": "address"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "latestRoundData",
     "outputs": [{"name": "r", "type": "uint80"}, {"name": "a", "type": "int256"},
                 {"name": "s", "type": "uint256"}, {"name": "u", "type": "uint256"},
                 {"name": "ar", "type": "uint80"}],
     "stateMutability": "view", "type": "function"},
]


_w3_idx = 0
_w3_cur = None


def w3s(rotate: bool = False):
    """Живой публичный RPC с ротацией: у бесплатных нод потолок ~10 rps, а мы делаем
    4 вызова на оракул × сотни рынков — без ротации всё превращается в 429."""
    global _w3_idx, _w3_cur
    if rotate or _w3_cur is None:
        if rotate:
            _w3_idx = (_w3_idx + 1) % len(RPCS)
        for step in range(len(RPCS)):
            u = RPCS[(_w3_idx + step) % len(RPCS)]
            w = Web3(Web3.HTTPProvider(u, request_kwargs={"timeout": 25}))
            try:
                w.eth.block_number
            except Exception:
                continue
            _w3_idx = (_w3_idx + step) % len(RPCS)
            _w3_cur = w
            print(f"# RPC: {u}", flush=True)
            return w
        raise SystemExit("no live RPC")
    return _w3_cur


def _call(fn, tries: int = 4):
    """Один view-вызов с ретраем через ротацию RPC. Возвращает (value, err)."""
    global _w3_cur
    last = None
    for _ in range(tries):
        try:
            return fn(w3s()), None
        except Exception as e:
            last = e
            if "429" in str(e) or "Too Many" in str(e):
                w3s(rotate=True)
                time.sleep(0.4)
                continue
            return None, e
    return None, last


def fetch_markets():
    out, skip = [], 0
    while True:
        data = json.dumps({"query": MARKETS_Q,
                           "variables": {"chainId": CHAIN_ID, "first": 100, "skip": skip}}).encode()
        req = urllib.request.Request(ENDPOINT, data=data, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": "radar-bot/1.0"})
        with urllib.request.urlopen(req, timeout=40) as r:
            body = json.loads(r.read().decode())
        if "errors" in body:
            raise SystemExit(body["errors"])
        items = (body.get("data", {}).get("markets", {}) or {}).get("items") or []
        if not items:
            break
        out.extend(items)
        skip += len(items)
        if len(items) < 100:
            break
    return out


def main():
    w3s()
    markets = fetch_markets()
    print(f"# markets on Base: {len(markets)}", flush=True)

    # интересуют рынки, чей КОЛЛАТЕРАЛЬ в периметре (его цена задаёт момент срабатывания)
    rows = []
    for m in markets:
        ca = m.get("collateralAsset") or {}
        sym = (ca.get("symbol") or "").upper()
        if sym not in PERIMETER:
            continue
        borrow_usd = float(((m.get("state") or {}).get("borrowAssetsUsd")) or 0.0)
        rows.append((borrow_usd, ca.get("symbol"), (m.get("loanAsset") or {}).get("symbol"),
                     m.get("oracleAddress"), m.get("marketId")))
    rows.sort(reverse=True)

    seen_oracles = set()
    feed_by_symbol: dict[str, dict] = {}
    for borrow_usd, coll, loan, oracle, mid in rows:
        if not oracle or int(oracle, 16) == 0:
            print(f"{coll}/{loan}  borrow=${borrow_usd:,.0f}  oracle=NONE  mid={mid[:12]}")
            continue
        key = (coll, oracle.lower())
        if key in seen_oracles:
            continue
        seen_oracles.add(key)
        print(f"\n=== {coll}/{loan}  borrow=${borrow_usd:,.0f}  mid={mid[:12]}…  oracle={oracle}")
        ocs = Web3.to_checksum_address(oracle)
        for name in ("BASE_FEED_1", "BASE_FEED_2", "QUOTE_FEED_1", "QUOTE_FEED_2"):
            addr, err = _call(lambda ww, _n=name: getattr(
                ww.eth.contract(address=ocs, abi=ORACLE_ABI).functions, _n)().call())
            if err is not None or not addr:
                if name == "BASE_FEED_1":
                    print(f"    {name}: ERR {str(err)[:70]}")
                continue
            if int(addr, 16) == 0:
                continue
            acs = Web3.to_checksum_address(addr)
            _fc = lambda ww: ww.eth.contract(address=acs, abi=FEED_ABI)
            desc, e1 = _call(lambda ww: _fc(ww).functions.description().call())
            if e1 is not None:
                desc = f"ERR {str(e1)[:40]}"
            dec, _ = _call(lambda ww: _fc(ww).functions.decimals().call())
            agg, _ = _call(lambda ww: _fc(ww).functions.aggregator().call())
            rd, e4 = _call(lambda ww: _fc(ww).functions.latestRoundData().call())
            if e4 is not None:
                rd = f"ERR {str(e4)[:40]}"
            price = None
            if isinstance(rd, (list, tuple)) and dec:
                price = rd[1] / (10 ** dec)
            print(f"    {name} = {addr}  desc={desc!r} dec={dec} "
                  f"price={price} aggr={agg}")
            if name == "BASE_FEED_1" and isinstance(desc, str) and "ERR" not in desc:
                feed_by_symbol.setdefault(coll, {"proxy": addr, "desc": desc,
                                                 "decimals": dec, "aggregator": agg,
                                                 "price": price})

    print("\n\n===== ИТОГ: BASE_FEED_1 по символу коллатераля =====")
    for sym, info in sorted(feed_by_symbol.items()):
        in_cfg = sym in config.CHAINLINK_FEEDS
        print(f'    "{sym}": "{info["proxy"]}",  # {info["desc"]} '
              f'dec={info["decimals"]} price={info["price"]} '
              f'{"[уже в CHAINLINK_FEEDS]" if in_cfg else "[НОВЫЙ]"}')


if __name__ == "__main__":
    main()
