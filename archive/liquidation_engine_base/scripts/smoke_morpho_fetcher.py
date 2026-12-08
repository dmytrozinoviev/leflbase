#!/usr/bin/env python3
"""
Morpho read-model SMOKE (Phase C, sprint S1 / C4, 2026-07-20).

STRICTLY READ-ONLY: no gate, no fire, no DB writes, no engine touch. A stand-alone process
that (1) light-discovers a few real Morpho Blue markets + borrowers from recent Borrow logs,
(2) resolves market params via idToMarketParams, (3) registers them into the fetcher registry,
(4) runs the real MorphoPositionsFetcher and prints per-position HF / liq_price / LIF / the raw
oracle.price() (×1e36). This validates the three read paths on live markets:
    oracle.price() 1e36 · market() shares→assets · position() via Multicall3.

Usage (server or local with .env):
    python3 scripts/smoke_morpho_fetcher.py --lookback-blocks 300000 --max-markets 6
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from eth_abi import decode as _abi_decode           # noqa: E402
from web3 import Web3                                # noqa: E402


_BORROW_SIG = "Borrow(bytes32,address,address,address,uint256,uint256)"
_BORROW_TOPIC = "0x" + Web3.keccak(text=_BORROW_SIG).hex()

_ID2PARAMS_ABI = [{
    "inputs": [{"name": "id", "type": "bytes32"}],
    "name": "idToMarketParams",
    "outputs": [
        {"name": "loanToken", "type": "address"},
        {"name": "collateralToken", "type": "address"},
        {"name": "oracle", "type": "address"},
        {"name": "irm", "type": "address"},
        {"name": "lltv", "type": "uint256"},
    ],
    "stateMutability": "view", "type": "function",
}]


def _mid_hex(raw) -> str:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).hex()
    s = str(raw)
    return s[2:] if s.startswith("0x") else s


def _addr_from_topic(raw):
    h = raw.hex() if isinstance(raw, (bytes, bytearray)) else str(raw)
    h = h[-40:]
    a = "0x" + h
    return Web3.to_checksum_address(a) if Web3.is_address(a) else None


def main(lookback: int, chunk: int, max_markets: int, per_market: int) -> None:
    import config
    import main as _m  # bootstrap_prices (no engine start on import)
    from services.rpc_protocol_pool import get_protocol_w3
    from services import morpho_positions_fetcher as mf

    w3 = get_protocol_w3()
    _m.bootstrap_prices(w3)   # collateral USD prices for liq_price / USD sizing

    morpho = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    code = w3.eth.get_code(morpho)
    print(f"[SMOKE] Morpho core {morpho} code_len={len(code)} "
          f"({'OK' if len(code) > 2 else 'DEAD — wrong address!'})")

    contract = w3.eth.contract(address=morpho, abi=_ID2PARAMS_ABI)
    coll_wl = {a.lower() for a in config.COLLATERAL_WHITELIST}

    head = w3.eth.block_number
    start = max(0, head - lookback)
    print(f"[SMOKE] scanning Borrow logs blocks {start}–{head} (chunk {chunk})…")

    markets: dict[str, dict] = {}          # mid → params
    market_borrowers: dict[str, set] = {}  # mid → {borrower}
    b = start
    while b <= head and len(markets) < max_markets:
        to = min(b + chunk, head)
        try:
            logs = w3.eth.get_logs({"fromBlock": b, "toBlock": to,
                                    "address": morpho, "topics": [_BORROW_TOPIC]})
        except Exception as e:
            print(f"[SMOKE] getLogs {b}-{to} error: {e}")
            b = to + 1
            continue
        for lg in logs:
            topics = lg.get("topics", [])
            if len(topics) < 3:
                continue
            mid = _mid_hex(topics[1])
            borrower = _addr_from_topic(topics[2])
            if not borrower:
                continue
            market_borrowers.setdefault(mid, set()).add(borrower)
            if mid in markets or len(markets) >= max_markets:
                continue
            try:
                r = contract.functions.idToMarketParams(bytes.fromhex(mid)).call()
            except Exception:
                continue
            if Web3.to_checksum_address(r[1]).lower() not in coll_wl:
                continue   # collateral not whitelisted → skip (matches discovery filter)
            markets[mid] = {"loanToken": r[0], "collateralToken": r[1],
                            "oracle": r[2], "irm": r[3], "lltv_wad": int(r[4])}
        b = to + 1

    if not markets:
        print("[SMOKE] no whitelisted-collateral markets found in window — widen --lookback-blocks")
        return

    mf.register_markets(markets)
    print(f"[SMOKE] registered {len(markets)} markets:")
    for mid, p in markets.items():
        cs = mf._get_symbol(p["collateralToken"]) or p["collateralToken"][:10]
        ls = mf._get_symbol(p["loanToken"]) or p["loanToken"][:10]
        print(f"   {mid[:12]}…  {cs}/{ls}  lltv={p['lltv_wad']/1e18:.3f}  "
              f"oracle={p['oracle'][:10]}  borrowers={len(market_borrowers.get(mid, ()))}")

    # Sample borrowers (cap per market) and run the read model.
    sample: list = []
    for mid in markets:
        sample.extend(list(market_borrowers.get(mid, ()))[:per_market])
    sample = list(dict.fromkeys(sample))
    print(f"[SMOKE] running fetcher on {len(sample)} sampled borrowers "
          f"(threshold HF<{config.MORPHO_WATCHLIST_HF_THRESHOLD})…")

    fetcher = mf.MorphoPositionsFetcher(get_protocol_w3())
    t0 = time.time()
    res = fetcher.fetch_multi_user_positions(sample, market_borrowers=market_borrowers)
    dt = time.time() - t0

    at_risk = {b_: r[0] for b_, r in res.items() if r}
    liq = {b_: r for b_, r in at_risk.items() if r["health_factor"] < 1.0}
    print(f"[SMOKE] scanned {len(sample)} in {dt:.1f}s → "
          f"at-risk={len(at_risk)}, liquidatable(HF<1)={len(liq)}")
    for b_, r in sorted(at_risk.items(), key=lambda kv: kv[1]["health_factor"])[:12]:
        print(f"   {b_[:12]}  HF={r['health_factor']:.4f}  {r['collateral_symbol']}/{r['debt_symbol']}"
              f"  debt=${r['debt_usd']:,.0f}  liq_price=${r['liq_price']:,.2f}"
              f"  LIF={r['liq_bonus']*100:.2f}%  oracle_px={r['oracle_price']}")

    # Diagnostic: raw HF of EVERY sampled position (threshold/min-debt lifted) so the smoke
    # shows the read math on live data even when nobody is near liquidation.
    diag = fetcher.fetch_multi_user_positions(
        sample, market_borrowers=market_borrowers, at_risk_hf=1e12, min_debt_usd=0.0)
    rows = sorted((r[0] for r in diag.values() if r), key=lambda x: x["health_factor"])
    print(f"[SMOKE] raw HF of {len(rows)} live positions (any HF):")
    for r in rows[:20]:
        print(f"   HF={r['health_factor']:.4f}  {r['collateral_symbol']}/{r['debt_symbol']}"
              f"  debt=${r['debt_usd']:,.0f}  coll=${r['collateral_usd']:,.0f}"
              f"  liq_price=${r['liq_price']:,.2f}  LIF={r['liq_bonus']*100:.2f}%")
    print("[SMOKE] done — read-only, nothing written or fired.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback-blocks", type=int, default=300_000)
    ap.add_argument("--chunk", type=int, default=10_000)
    ap.add_argument("--max-markets", type=int, default=6)
    ap.add_argument("--per-market", type=int, default=40)
    a = ap.parse_args()
    main(a.lookback_blocks, a.chunk, a.max_markets, a.per_market)
