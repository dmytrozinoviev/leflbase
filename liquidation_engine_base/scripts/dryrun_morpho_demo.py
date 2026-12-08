#!/usr/bin/env python3
"""
Morpho end-to-end DRY_RUN demo (Phase C, sprint S4 / C8, 2026-07-20).

Proves the full isolated Morpho pipeline wiring — discovery → feeder scan → gate → [DRY_RUN]
FIRE — WITHOUT any real broadcast, and without touching the Aave/Compound pipelines. NEVER sends
a transaction (config.SNIPER_DRY_RUN is forced True); the on-chain confirm on the FIRE leg is
faked so we don't depend on a live underwater ticket existing at run time.

Two legs:
  A. REAL leg (read-only, live data): scan recent Borrow logs → resolve+register markets
     (idToMarketParams + COLLATERAL_WHITELIST filter) → seed the discovery scoping map with the
     ACTIVE (borrowShares>0) borrowers → run ONE feeder scan pass. Shows the isolated
     morpho_watchlist / record cache / oracle cache populate from real chain state, correctly
     market-scoped. No DB writes (upsert is stubbed), no fire (live positions are healthy).
  B. FIRE leg (synthetic): inject one underwater record into the isolated caches + watchlist and
     drive MorphoAdapter.try_execute through the REAL gate (workers.morpho_gate) in DRY_RUN with
     the shared hot-path primitives stubbed and a fake HF<1 confirm → observe the
     "[DRY_RUN] FIRE morpho … [protocol_morpho]" line. This is the scan→sniper→gate→DRY_RUN path.

Usage (server or local with .env):
    python3 scripts/dryrun_morpho_demo.py --lookback-blocks 300000 --per-market 40
"""

import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from web3 import Web3  # noqa: E402
from eth_account import Account  # noqa: E402


# ── FIRE-leg helpers ──────────────────────────────────────────────────────────────
class _FakeConfirm:
    """Stands in for the confirm fetcher — fixed (verdict, oracle_price, fresh_state).
    fresh_state=None → the gate falls back to the record snapshot for the calldata (B2)."""
    def __init__(self, verdict, price, state=None):
        self._v, self._p, self._s = verdict, price, state

    def confirm_liquidatable(self, borrower, record):
        return (self._v, self._p, self._s)


def _real_leg(lookback: int, chunk: int, per_market: int) -> None:
    import config
    import main as _m
    from services.rpc_protocol_pool import get_protocol_w3
    from services.rpc_logs_pool import get_logs_w3
    from services import morpho_positions_fetcher as mf
    from services import morpho_discovery as disc
    import workers.morpho_scan_worker as feeder
    import db.database as db

    proto_w3 = get_protocol_w3()
    logs_w3 = get_logs_w3()
    _m.bootstrap_prices(proto_w3)

    morpho = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    code = proto_w3.eth.get_code(morpho)
    print(f"[DEMO-A] Morpho core {morpho} code_len={len(code)} "
          f"({'OK' if len(code) > 2 else 'DEAD — wrong address!'})")

    head = logs_w3.eth.block_number
    start = max(0, head - lookback)
    print(f"[DEMO-A] scanning Borrow logs blocks {start}–{head}…")
    cands: dict[str, set] = {}
    b = start
    while b <= head:
        to = min(b + chunk, head)
        try:
            for lg in logs_w3.eth.get_logs({"fromBlock": b, "toBlock": to, "address": morpho,
                                            "topics": [disc._BORROW_TOPIC]}):
                t = lg.get("topics", [])
                if len(t) >= 3:
                    cands.setdefault(disc._market_id_hex(t[1]), set()).add(disc._topic_addr(t[2]))
        except Exception as e:
            print(f"[DEMO-A] getLogs {b}-{to}: {e}")
        b = to + 1

    tracked = disc._resolve_and_register_markets(set(cands), proto_w3)
    print(f"[DEMO-A] {len(tracked)}/{len(cands)} markets whitelisted & registered")

    # Seed the discovery scoping map with ACTIVE borrowers (what the feeder scans), no DB writes.
    scoped = {mid: set(list(bs)[:per_market]) for mid, bs in cands.items() if mid in tracked}
    fetcher = mf.MorphoPositionsFetcher(proto_w3)
    active = fetcher.active_borrowers(scoped)
    active_map = {mid: {a for a in bs if a in active} for mid, bs in scoped.items()}
    active_map = {mid: bs for mid, bs in active_map.items() if bs}
    disc._map_borrowers(active_map)
    universe = set().union(*active_map.values()) if active_map else set()
    print(f"[DEMO-A] scoping map: {len(active_map)} markets, {len(universe)} active borrowers")

    # One feeder scan pass — stub the DB upsert (read-only demo) but exercise real publish/scope.
    import db.database as _db
    _orig_upsert = _db.upsert_protocol_borrower
    _db.upsert_protocol_borrower = lambda *a, **k: None
    try:
        feeder._scan(fetcher, list(universe))
    finally:
        _db.upsert_protocol_borrower = _orig_upsert

    from cache import morpho_watchlist as _mwl
    from cache import morpho_record_cache as _mrec
    from cache import morpho_oracle_cache as _moc
    print(f"[DEMO-A] feeder result: watchlist={_mwl.count()} positions across {len(_mwl.all_assets())} "
          f"assets | records={_mrec.count()} | oracle_cache_markets={len(_moc.snapshot())}")
    for asset in _mwl.all_assets():
        for borrower, pos in list(_mwl.get_positions(asset).items())[:3]:
            print(f"           {asset:8s} {borrower[:10]}… hf={pos.onchain_hf:.4f} liq_price=${pos.liq_price:,.2f}")


def _fire_leg() -> None:
    import config
    from core.adapters.morpho_adapter import MorphoAdapter
    from cache import morpho_record_cache as _mrec
    from cache import morpho_watchlist as _mwl
    from cache.price_cache import update_price
    from cache.position_cache import Position, record_onchain_hf
    import workers.morpho_gate as mg

    # Base addresses (2026-08-12 fix — these were still Arbitrum WETH/USDC + a deprecated
    # Arbitrum Morpho-contract fallback, leftover from before the le-base fork; never
    # ported to Base despite the rest of the demo using config.MORPHO_BLUE_ADDRESS
    # correctly). WETH/USDC come from config.py, already on-chain-verified by
    # tests/test_pool_address_guard.py.
    WETH = config.WETH_ADDRESS
    USDC = config.USDC_ADDRESS
    CONTRACT = config.PROTOCOL_CONTRACTS.get("morpho")
    if not CONTRACT:
        # No real Base FlashLiquidatorProtocol deploy yet (deploy_protocol_morpho.js not
        # run — see docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md §7-R-B). DRY_RUN
        # never broadcasts to this address, so a placeholder is safe here — but it must be
        # an obviously-fake one, not a real (if deprecated/wrong-chain) contract address
        # that could be mistaken for a live deploy.
        CONTRACT = Web3.to_checksum_address("0x" + "de" * 20)
        print(f"[DEMO-B] MORPHO_CONTRACT_ADDRESS not set — using placeholder {CONTRACT} "
              f"(no real Base FlashLiquidatorProtocol deployed yet)")
    ORACLE_PRICE = 3 * 10 ** 27
    borrower = "0x" + "f1" * 20
    operator = Account.from_key("0x" + "11" * 32)

    # Warm sane feed + DRY_RUN + stub the shared hot-path primitives (no nonce/gas/broadcast).
    update_price("WETH", 3000.0)
    config.SNIPER_DRY_RUN = True
    mg.is_executing = lambda b: False
    mg.try_claim = lambda b: True
    mg.clear_execution = lambda b: None
    mg._get_cooldowns = lambda: {}
    mg._op_pool.allocate_nonce_for = lambda op: 0
    mg._op_pool.reset_nonce_for = lambda op, n: None
    import cache.gas_cache as _gc
    _gc.get_fire_gas_price_wei = lambda m: 100_000_000
    mg._get_confirm_fetcher = lambda: _FakeConfirm(True, ORACLE_PRICE)   # fake HF<1 confirm

    # Underwater record (hf≈0.992) — mirrors the gate-test fixture.
    rec = {
        "collateral_symbol": "WETH", "debt_symbol": "USDC",
        "collateral_decimals": 18, "loan_decimals": 6,
        "collateral_tokens": 1.0, "base_debt_tokens": 2600.0,
        "lltv": 0.86, "debt_usd": 2600.0, "liq_bonus": 0.13,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": "0x0000000000000000000000000000000000000A11",
                          "irm": "0x0000000000000000000000000000000000000B00",
                          "lltv_wad": 860000000000000000},
        "oracle_price": ORACLE_PRICE, "collateral_raw": 10 ** 18,
        "borrow_raw": 2600 * 10 ** 6, "collateral_usd": 3000.0, "collateral_asset": WETH,
        "debt_asset": USDC,
    }
    _mrec.put(borrower, rec)
    pos = Position(collateral_amount=1.0, debt_amount=2600.0, liq_price=3020.0,
                   collateral_asset=WETH, collateral_symbol="WETH", debt_asset=USDC,
                   debt_symbol="USDC", liq_bonus=0.13, protocol="morpho")
    pos.liq_price_updated_at = time.time()
    _mwl.add_position("WETH", borrower, pos)

    adapter = MorphoAdapter(contract_address=CONTRACT)

    # §3.7 validation (observable in DRY_RUN): decode the calldata the gate would fire and prove
    # the seized/flash sizing honours the repaidAssets ≤ borrow_raw invariant on THIS ticket.
    from eth_abi import decode as _abi_decode
    from analysis import calldata_encoder as _ce
    from services.morpho_positions_fetcher import ORACLE_PRICE_SCALE as _OPS
    _cd = adapter.build_liquidation(rec, borrower)
    _seized, _flash = _abi_decode(_ce._MORPHO_TYPES, _cd[4:])[2], _abi_decode(_ce._MORPHO_TYPES, _cd[4:])[4]
    _repaid = (_seized * rec["oracle_price"] * rec["market_params"]["lltv_wad"]) // (_OPS * 10 ** 18)
    _ok = _repaid <= rec["borrow_raw"]
    print(f"[DEMO-B] §3.7 seized={_seized} flash={_flash} repaid={_repaid} borrow={rec['borrow_raw']} "
          f"(repaid≤borrow: {'OK' if _ok else 'VIOLATION!'})")
    assert _ok, "§3.7 guard violated: repaidAssets > borrow_raw would revert on-chain"

    print(f"[DEMO-B] driving MorphoAdapter.try_execute (DRY_RUN) on synthetic underwater ticket "
          f"{borrower[:10]}… → contract {CONTRACT[:10]}…")
    fired = asyncio.run(adapter.try_execute(
        borrower, pos, "WETH", "USDC", 3000.0, 0.99,
        time.time(), None, CONTRACT, 0.0, 0.0, operator=operator,
    ))
    print(f"[DEMO-B] try_execute returned {fired} "
          f"({'FIRE reached (DRY_RUN, no broadcast)' if fired else 'NO fire — check gate log above'})")


def main(lookback: int, chunk: int, per_market: int, skip_real: bool) -> None:
    if not skip_real:
        try:
            _real_leg(lookback, chunk, per_market)
        except Exception as e:
            print(f"[DEMO-A] real leg unavailable ({e}) — continuing to the synthetic FIRE leg")
    else:
        print("[DEMO-A] skipped (--skip-real)")
    print("-" * 78)
    _fire_leg()
    print("[DEMO] done — DRY_RUN only, nothing broadcast; Aave/Compound pipelines untouched.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--lookback-blocks", type=int, default=300_000)
    ap.add_argument("--chunk", type=int, default=10_000)
    ap.add_argument("--per-market", type=int, default=40)
    ap.add_argument("--skip-real", action="store_true", help="only run the synthetic FIRE leg")
    a = ap.parse_args()
    main(a.lookback_blocks, a.chunk, a.per_market, a.skip_real)
