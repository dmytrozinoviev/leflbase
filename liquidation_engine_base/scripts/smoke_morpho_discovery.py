#!/usr/bin/env python3
"""
Morpho discovery SMOKE (Phase C, sprint S2 / C5, 2026-07-20).

STRICTLY READ-ONLY: no gate, no fire, NO DB writes. Exercises the REAL S2 discovery
primitives on live data (not the DB-writing wrappers _filter_and_upsert / _evict_closed):

  1. Scan recent Borrow logs (authoritative layer) → candidate {market → borrowers}.
  2. services.morpho_discovery._resolve_and_register_markets — real idToMarketParams +
     the COLLATERAL_WHITELIST filter (§3.5) → fetcher registry.
  3. MorphoPositionsFetcher.active_borrowers — real borrowShares>0 liveness on those pairs.
  4. Scan recent Repay/Liquidate logs → eviction CANDIDATES; re-check via active_borrowers →
     the "borrowShares==0 → evict" set (what _evict_closed would mark inactive).
  5. Ping blue-api census (_fetch_borrowers) once — proves the seed source AND its graceful
     path (never writes here).

Usage (server or local with .env):
    python3 scripts/smoke_morpho_discovery.py --lookback-blocks 300000 --max-markets 6
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web3 import Web3  # noqa: E402


def main(lookback: int, chunk: int, max_markets: int, per_market: int, skip_api: bool) -> None:
    import config
    import main as _m  # bootstrap_prices (no engine start on import)
    from services.rpc_protocol_pool import get_protocol_w3
    from services.rpc_logs_pool import get_logs_w3
    from services import morpho_positions_fetcher as mf
    from services import morpho_discovery as disc

    logs_w3 = get_logs_w3()
    proto_w3 = get_protocol_w3()
    _m.bootstrap_prices(proto_w3)

    morpho = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    code = proto_w3.eth.get_code(morpho)
    print(f"[SMOKE] Morpho core {morpho} code_len={len(code)} "
          f"({'OK' if len(code) > 2 else 'DEAD — wrong address!'})")

    head = logs_w3.eth.block_number
    start = max(0, head - lookback)
    print(f"[SMOKE] scanning Borrow logs blocks {start}–{head} (chunk {chunk})…")

    borrow_cands: dict[str, set] = {}
    evict_cands: dict[str, set] = {}
    b = start
    while b <= head:
        to = min(b + chunk, head)
        try:
            logs = logs_w3.eth.get_logs({"fromBlock": b, "toBlock": to,
                                         "address": morpho, "topics": [disc._BORROW_TOPIC]})
            for lg in logs:
                t = lg.get("topics", [])
                if len(t) >= 3:
                    borrow_cands.setdefault(disc._market_id_hex(t[1]), set()).add(disc._topic_addr(t[2]))
        except Exception as e:
            print(f"[SMOKE] Borrow getLogs {b}-{to}: {e}")
        for topic, tag in ((disc._REPAY_TOPIC, "repay"), (disc._LIQUIDATE_TOPIC, "liq")):
            try:
                logs = logs_w3.eth.get_logs({"fromBlock": b, "toBlock": to,
                                             "address": morpho, "topics": [topic]})
                for lg in logs:
                    t = lg.get("topics", [])
                    if len(t) >= 4:
                        evict_cands.setdefault(disc._market_id_hex(t[1]), set()).add(disc._topic_addr(t[3]))
            except Exception as e:
                print(f"[SMOKE] {tag} getLogs {b}-{to}: {e}")
        b = to + 1

    print(f"[SMOKE] raw candidates: {len(borrow_cands)} Borrow markets, "
          f"{sum(len(v) for v in borrow_cands.values())} borrower-pairs; "
          f"{len(evict_cands)} evict markets")

    # ── (2) resolve + whitelist filter → fetcher registry ────────────────────────
    all_mids = set(borrow_cands) | set(evict_cands)
    tracked = disc._resolve_and_register_markets(all_mids, proto_w3)
    print(f"[SMOKE] {len(tracked)}/{len(all_mids)} markets whitelisted & registered:")
    for mid in list(tracked)[:max_markets]:
        p = mf.get_market_params().get(mid, {})
        cs = mf._get_symbol(p.get("collateralToken", "")) or "?"
        ls = mf._get_symbol(p.get("loanToken", "")) or "?"
        print(f"   {mid[:12]}…  {cs}/{ls}  lltv={p.get('lltv_wad', 0)/1e18:.3f}  "
              f"borrowers={len(borrow_cands.get(mid, ()))}")

    # ── (3) active borrowShares>0 liveness on Borrow candidates ──────────────────
    borrow_scoped = {mid: set(list(bs)[:per_market]) for mid, bs in borrow_cands.items() if mid in tracked}
    fetcher = mf.MorphoPositionsFetcher(proto_w3)
    active = fetcher.active_borrowers(borrow_scoped)
    checked = sum(len(v) for v in borrow_scoped.values())
    print(f"[SMOKE] active (borrowShares>0): {len(active)}/{checked} sampled borrowers still have debt")

    # ── (4) eviction: candidates with borrowShares==0 (what _evict_closed marks) ──
    evict_scoped = {mid: bs for mid, bs in evict_cands.items() if mid in tracked}
    if evict_scoped:
        still = fetcher.active_borrowers(evict_scoped)
        checked_e = set().union(*evict_scoped.values())
        closed = checked_e - still
        print(f"[SMOKE] eviction: {len(checked_e)} Repay/Liquidate borrowers → "
              f"{len(closed)} now borrowShares==0 (would evict), {len(still)} still active")
    else:
        print("[SMOKE] eviction: no Repay/Liquidate on tracked markets in window")

    # ── (5) blue-api census reachability (read-only, no DB) ──────────────────────
    if not skip_api:
        from services import morpho_census_api as capi
        try:
            addrs = capi._gql({"chainId": capi._CHAIN_ID, "first": 5, "skip": 0})
            items = (addrs or {}).get("data", {}).get("marketPositions", {}).get("items", []) if addrs else []
            total = (addrs or {}).get("data", {}).get("marketPositions", {}).get("pageInfo", {}).get("countTotal", "?")
            print(f"[SMOKE] blue-api census: reachable, sample page={len(items)} items, total positions={total}")
        except Exception as e:
            print(f"[SMOKE] blue-api census: unreachable ({e}) — engine still lives on event-scan (§3.8)")

    print("[SMOKE] done — read-only, nothing written or fired.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback-blocks", type=int, default=300_000)
    ap.add_argument("--chunk", type=int, default=10_000)
    ap.add_argument("--max-markets", type=int, default=6)
    ap.add_argument("--per-market", type=int, default=40)
    ap.add_argument("--skip-api", action="store_true")
    a = ap.parse_args()
    main(a.lookback_blocks, a.chunk, a.max_markets, a.per_market, a.skip_api)
