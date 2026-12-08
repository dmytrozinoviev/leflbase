"""B5b (2026-09-28): таблица пулов для контракта v5 — core/adapters/v5_pools.py.

Контракт v5 свопает прямо в пул (`pool.swap`), поэтому фабрика не важна: годится любой
UniV3-совместимый пул — Uniswap V3, Aerodrome SlipStream (старая фабрика и SlipStream-3),
PancakeSwap V3. Скрипт перебирает getPool() всех четырёх фабрик для пар
«коллатераль периметра × {WETH, cbBTC, USDC, EURC}» и «мид × мид», читает с каждого пула
token0/token1/fee()/liquidity()/slot0()/балансы токенов (Multicall3, один проход) и печатает
таблицу в формате V5_POOLS. Цены токенов — из самих пулов, от USDC = $1 по самым глубоким парам.

    PYTHONPATH=. venv/bin/python scripts/b5b_discover_pools.py [RPC] > /tmp/v5_pools.txt

RPC по умолчанию — publicnode (без ключа; mainnet.base.org отвечает 429 на пачки).
Порог попадания в таблицу — min(резерв0, резерв1) ≥ MIN_RESERVE_USD.

MW-FIX R4 (15.10.2026): B5B_EXTRA="AERO=0x9401…,VVV=0xacfe…" — токены вне периметра Morpho (рынки Moonwell);
печатаются только пулы с ними (таблица V5_POOLS_MOONWELL), адреса — config.V5_EXTRA_TOKENS.
PERIMETER_EXTRA (22.10.2026): B5B_MIN_RESERVE — порог резерва вместо $5k (пыль: wbCOIN с пулом ~$1.6k).
"""
from __future__ import annotations

import os
import sys
import time

from eth_abi import decode, encode
from web3 import Web3

import config

RPC = sys.argv[1] if len(sys.argv) > 1 else "https://base-rpc.publicnode.com"
MIN_RESERVE_USD = float(os.getenv("B5B_MIN_RESERVE", "5000"))
MIDS = ("WETH", "cbBTC", "USDC", "EURC")
SKIP = {"GHO", "syrupUSDC", "USDT", "DAI", "USDbC"}
FACTORIES = {
    "uniswap":     ("0x33128a8fC17869897dcE68Ed026d694621f6FDfD", "uint24", (100, 500, 3000, 10000)),
    "pancake":     ("0x0BFbCF9fa4f9C56B0F40a671Ad40E0805A091865", "uint24", (100, 500, 2500, 10000)),
    "slipstream":  ("0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A", "int24", (1, 10, 50, 100, 200, 2000)),
    "slipstream3": ("0xf8f2eB4940CFE7d13603DDDD87f123820Fc061Ef", "int24", (1, 10, 50, 100, 200, 2000)),
    # NF (05.11.2026): ещё две фабрики Aerodrome CL с тем же getPool(address,address,int24) и slot0 из 6 полей —
    # на них глубокие пулы cbHYPE/USDC ($614k), cbXRP, cbLTC, cbETH, SOL, EURC, LST; до 05.11 скрипт их не видел.
    "slipstreamN": ("0x9CB220581b91b0C83223012FE69688b92aD07a76", "int24", (1, 10, 50, 100, 200, 2000)),
    "slipstream2": ("0xaDe65c38CD4849aDBA595a4323a8C7DdfE89716a", "int24", (1, 10, 50, 100, 200, 2000)),
}
# NF: B5B_NEW_ONLY=1 — печатать только пулы, которых ещё нет ни в одной таблице V5_POOLS* (core/adapters/v5_pools.py).
NEW_ONLY = os.getenv("B5B_NEW_ONLY", "0") == "1"
Q96 = 2 ** 96

w3 = Web3(Web3.HTTPProvider(RPC, request_kwargs={"timeout": 30}))
MC = w3.eth.contract(address="0xcA11bde05977b3631167028862bE2a173976CA11", abi=[{
    "name": "aggregate3", "type": "function", "stateMutability": "payable",
    "inputs": [{"name": "calls", "type": "tuple[]", "components": [
        {"name": "target", "type": "address"}, {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}]}],
    "outputs": [{"name": "", "type": "tuple[]", "components": [
        {"name": "success", "type": "bool"}, {"name": "returnData", "type": "bytes"}]}]}])


def sel(sig: str) -> bytes:
    return Web3.keccak(text=sig)[:4]


def agg(calls: list, chunk: int = 150) -> list:
    out = []
    for i in range(0, len(calls), chunk):
        out += MC.functions.aggregate3([(t, True, d) for t, d in calls[i:i + chunk]]).call()
    return out


def _known_pools() -> set:
    from core.adapters import v5_pools as vp
    return {p["pool"].lower() for n in dir(vp) if n.startswith("V5_POOLS")
            and isinstance(getattr(vp, n), list) for p in getattr(vp, n)}


def main() -> None:
    tok = {s: Web3.to_checksum_address(a) for s, a in config.COLLATERAL_BY_SYMBOL.items() if s not in SKIP}
    extra = dict(x.split("=", 1) for x in os.getenv("B5B_EXTRA", "").split(",") if "=" in x)
    tok.update({s.strip(): Web3.to_checksum_address(a.strip()) for s, a in extra.items()})
    sym = {a.lower(): s for s, a in tok.items()}
    pairs = sorted({tuple(sorted((c, m))) for c in tok for m in MIDS if c != m and m in tok})

    calls, meta = [], []
    for a, b in pairs:
        for venue, (fac, typ, params) in FACTORIES.items():
            for p in params:
                calls.append((fac, sel(f"getPool(address,address,{typ})")
                              + encode(["address", "address", typ], [tok[a], tok[b], p])))
                meta.append((venue, p))
    pools = []
    for (venue, p), (ok, rd) in zip(meta, agg(calls)):
        if ok and len(rd) >= 32:
            addr = decode(["address"], rd)[0]
            if int(addr, 16):
                pools.append({"venue": venue, "param": p, "pool": Web3.to_checksum_address(addr)})

    res = agg([(P["pool"], sel(s)) for P in pools
               for s in ("token0()", "token1()", "fee()", "liquidity()", "slot0()")])
    live = []
    for i, P in enumerate(pools):
        r = res[i * 5:(i + 1) * 5]
        if not all(x[0] for x in r):
            continue
        P["t0"] = sym[decode(["address"], r[0][1])[0].lower()]
        P["t1"] = sym[decode(["address"], r[1][1])[0].lower()]
        P["fee_ppm"] = decode(["uint24"], r[2][1])[0]
        P["L"] = decode(["uint128"], r[3][1])[0]
        P["sqrtP"] = int.from_bytes(r[4][1][:32], "big")
        live.append(P)
    dec = {s: decode(["uint8"], rd)[0] for s, (ok, rd) in
           zip(tok, agg([(tok[s], sel("decimals()")) for s in tok]))}
    br = agg([(tok[P[k]], sel("balanceOf(address)") + encode(["address"], [P["pool"]]))
              for P in live for k in ("t0", "t1")])
    for i, P in enumerate(live):
        P["bal0"] = decode(["uint256"], br[2 * i][1])[0] if br[2 * i][0] else 0
        P["bal1"] = decode(["uint256"], br[2 * i + 1][1])[0] if br[2 * i + 1][0] else 0
        sp = P["sqrtP"] / Q96
        P["px"] = sp * sp * 10 ** (dec[P["t0"]] - dec[P["t1"]])       # token1 per token0
        P["y1"] = P["L"] * sp / 10 ** dec[P["t1"]]                       # virtual token1
        P["x0"] = (P["L"] / sp if sp else 0.0) / 10 ** dec[P["t0"]]      # virtual token0

    price = {"USDC": 1.0}
    for _ in range(5):
        best: dict = {}
        for P in live:
            for known, other in ((P["t1"], P["t0"]), (P["t0"], P["t1"])):
                if known in price and other not in price and P["px"] > 0:
                    depth = (P["y1"] if known == P["t1"] else P["x0"]) * price[known]
                    pr = P["px"] * price[known] if known == P["t1"] else price[known] / P["px"]
                    if depth > best.get(other, (0.0, 0.0))[0]:
                        best[other] = (depth, pr)
        for k, (depth, pr) in best.items():
            if depth > 20_000:
                price[k] = pr

    rows = []
    for P in live:
        p0, p1 = price.get(P["t0"], 0.0), price.get(P["t1"], 0.0)
        r0, r1 = P["bal0"] / 10 ** dec[P["t0"]] * p0, P["bal1"] / 10 ** dec[P["t1"]] * p1
        if min(r0, r1) < MIN_RESERVE_USD:
            continue
        if extra and not ({P["t0"], P["t1"]} & set(extra)):
            continue
        if NEW_ONLY and P["pool"].lower() in _known_pools():
            continue
        rows.append((P, P["y1"] * p1, r0, r1))
    rows.sort(key=lambda x: (x[0]["t0"], x[0]["t1"], -(x[2] + x[3])))
    print(f"# generated {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} via {RPC}; "
          f"prices: " + ", ".join(f"{k} {v:.4g}" for k, v in sorted(price.items())))
    for P, vdepth, r0, r1 in rows:
        print(f'    {{"pool": "{P["pool"]}", "venue": "{P["venue"]}", "t0": "{P["t0"]}", '
              f'"t1": "{P["t1"]}", "fee_ppm": {P["fee_ppm"]}, "vdepth_usd": {vdepth:.0f}, '
              f'"res0_usd": {r0:.0f}, "res1_usd": {r1:.0f}}},')


if __name__ == "__main__":
    main()
