"""
Price Worker — Stage 3: Chainlink AnswerUpdated event subscription

Priority:
  1. WebSocket eth_subscribe("logs") → AnswerUpdated events from underlying aggregators (~50ms latency)
  2. HTTP latestRoundData polling (guaranteed fallback, every PRICE_POLL_INTERVAL seconds)

Key detail: Chainlink uses proxy contracts. AnswerUpdated is emitted by the *underlying
aggregator*, not the proxy. At startup we resolve proxy → aggregator via proxy.aggregator()
and subscribe to aggregator addresses for true push events (~50ms latency).

WebSocket mode requires WS_ORACLE in .env (same Alchemy key, wss:// prefix).
"""

import asyncio
import re as _re
import time

from web3 import Web3

from services.url_mask import host_of as _host_of, mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config

from core.event_bus import publish
from core.event_types import PRICE_UPDATE
from cache.price_cache import (
    update_price, get_price, notify_update, update_oracle_price,
    set_onchain_round_seen, get_oracle_price,
    register_lst_ratio_getter, confirm_weth_derived_round_seen,
)
from cache.ttl_cache import update_price_history
from core.kill_switch import KILL_EVENT
from config import RPC_WARM, RPC_COLD, RPC_EXEC_PRIMARY, RPC_NATIVE, WS_ORACLE, WS_ORACLE_FALLBACK, WSS_ZAN, WSS_CHAINSTACK, CHAINLINK_FEEDS, PRICE_POLL_INTERVAL, CHAINLINK_LATEST_ANSWER_ONLY, DEX_SPOT_PRICE_FEEDS
from config import chainlink_scale
from config import LST_ASSET_TO_RATIO_FEED as _LST_ASSET_TO_RATIO_FEED  # P2 #22: single source of truth
import db.database as db
import services.worker_health_monitor as _health

try:
    from analysis.sequencer_queue_estimator import record_block as _record_block
except Exception:
    _record_block = None

# Per-symbol last update timestamp — used to compute interval_ms between updates
_last_price_time: dict[str, float] = {}

# Module-level aggregator map — populated by _ws_price_worker() after startup resolution.
# Enables sniper_loop to poll individual aggregator contracts for round-ID changes
# (FIX-PROLIV-2 two-phase fast lane: Phase 2 polls via arb1-sequencer, 2ms RTT).
_module_aggregators: dict[str, str] = {}  # symbol → aggregator checksum address

# BUG-PROLIV-5 (2026-05-22): LST composite assets (wstETH/USD = wstETH_ETH × WETH/USD)
# are not in CHAINLINK_FEEDS under their asset name — they're under the ratio feed name
# (e.g. "wstETH_ETH"). get_aggregator_for_symbol("wstETH") returned None, causing
# Phase 1 to fall back to single-phase fire before oracle confirmed on-chain.
# Fix: map LST asset names to their ratio feed aggregators.
# P2 #22: _LST_ASSET_TO_RATIO_FEED now imported from config (was a local copy here).


def get_aggregator_for_symbol(symbol: str) -> str | None:
    """Return the underlying Chainlink aggregator address for `symbol`, or None if unknown.

    For LST composite assets (wstETH, rETH, weETH), returns the ratio feed aggregator
    (wstETH_ETH, rETH_ETH, weETH_ETH) — the actual on-chain oracle round that Phase 2
    must wait for before firing.
    """
    agg = _module_aggregators.get(symbol)
    if agg:
        return agg
    ratio_feed = _LST_ASSET_TO_RATIO_FEED.get(symbol)
    return _module_aggregators.get(ratio_feed) if ratio_feed else None


def is_lst_composite(symbol: str) -> bool:
    """Return True if symbol is an LST composite (oracle_price_cache derived from ratio × WETH)."""
    return symbol in _LST_ASSET_TO_RATIO_FEED

# FIX-N1: WebSocket health tracking for adaptive HTTP polling.
# When WS delivers events, HTTP polls slow down to 5min (just a heartbeat).
# When WS is silent >90s (likely down), speed back to PRICE_POLL_INTERVAL (30s).
# Saves ~1.5M Alchemy CU/day — 10 latestRoundData() calls every 30s is wasteful
# when WS already delivers the same data at ~50ms latency.
_ws_last_event_ts: float = 0.0
_HTTP_POLL_SLOW: int = 300   # 5 minutes — when WS is healthy
_HTTP_POLL_FAST: int = 30    # normal fallback — when WS appears down
# WARM P1 #9: 90→30s. Compound-failure defense (WS + oracle_tx_worker both dead): a tighter
# alive window flips HTTP to FAST sooner. Single WS failure is already gap-filled by
# oracle_tx_worker getLogs, so this only matters in the rare compound case (see P0 #5).
_WS_ALIVE_WINDOW: float = 30.0  # consider WS alive if event seen within 30s
# WARM P1 #9: chunk the SLOW sleep so a mid-sleep WS-health flip is noticed within one
# chunk instead of up to a full _HTTP_POLL_SLOW (300s) interval.
_SLEEP_CHUNK_SEC: float = 5.0

# Cached ETH ratios from Chainlink ratio feeds.
# USD prices are composite: ratio × WETH/USD — updated on every WETH or *_ETH event.
_wsteth_eth_ratio: float = 0.0
_reth_eth_ratio:   float = 0.0
_weeth_eth_ratio:  float = 0.0


def _lst_eth_ratio(symbol: str) -> float:
    """FIX-WETH-LST-SYNC: текущий LST/ETH ratio для confirm_weth_derived_round_seen
    (confirmed_price = ratio × подтверждённый WETH, без pending-загрязнения 12b)."""
    return (_wsteth_eth_ratio if symbol == "wstETH"
            else _reth_eth_ratio if symbol == "rETH"
            else _weeth_eth_ratio if symbol == "weETH" else 0.0)


register_lst_ratio_getter(_lst_eth_ratio)

# WARM P1 #8: per-source monotonic roundId trackers for LST ratio feeds.
# WS topics[2] is an AGGREGATOR roundId; HTTP/force_fetch data[0] is a PROXY roundId
# (config CHAINLINK_FEEDS are proxies) — DIFFERENT namespaces, so they must NOT share
# one tracker (mixing would cause false reject/accept). The guard sits in the ratio
# branches BEFORE the global _*_eth_ratio is overwritten, so a stale/out-of-order ratio
# can't poison the next WETH-tick recompute. The composite update_oracle_price stays
# round_id=None (its value-dedup is still useful against dup HF-batches on WETH ticks).
_lst_ratio_round_ws:   dict[str, int] = {}   # symbol → last aggregator roundId (WS path)
_lst_ratio_round_http: dict[str, int] = {}   # symbol → last proxy roundId (HTTP/force_fetch)
_lst_ratio_stale_drops: dict[str, int] = {}  # symbol → count of dropped stale ratios (observability)

# ── On-chain ratio polling (Improvement 1) ────────────────────────────────────
# Poll weETH.getRate() and wstETH.stEthPerToken() directly every 15s.
# If on-chain ratio diverges from Chainlink by > 0.3% → Chainlink update is
# imminent → update price_cache immediately (NOT oracle_price_cache) so that
# precompute calldata is ready the moment oracle fires.
# Oracle gate (oracle_price_cache) still blocks TX until Chainlink confirms.

_ONCHAIN_RATIO_POLL_SEC    = 15      # poll interval
_ONCHAIN_RATIO_DIVERGE_PCT = 0.003   # 0.3% divergence triggers price_cache update

# symbol → (contract_address, method_name, decimals)
# FIX-RATIO-SOURCE (2026-06-11, BUG-CORR-REVERSE root cause): старые адреса были
# бридженными токенами Arbitrum (weETH 0x357510.., wstETH 0x5979D7..) — у них НЕТ
# методов getRate()/stEthPerToken() (это mainnet-контракты), каждый вызов ревертил,
# _onchain_ratios оставался пустым НАВСЕГДА → on-chain ratio guard (gate 11) и
# FIX-REVERSE-ONCHAIN/FIX-CORR-RATIO-INVARIANT были инертны.
# Новые адреса — price adapters самого Aave Oracle (AaveOracle.getSourceOfAsset),
# getRatio() возвращает ровно тот LST/ETH ratio (18 dec), который Aave использует
# в расчёте HF (CLSynchronicityPriceAdapter, capped). Верифицировано on-chain
# 2026-06-11: wstETH getRatio=1.236779, weETH getRatio=1.096787, rETH getRatio=1.165124.
_RATIO_CONTRACTS: dict[str, tuple[str, str, float]] = {
    "weETH":  ("0x258a576895DC50c990500775d6591ff2D52059f2", "getRatio", 1e18),
    "wstETH": ("0xb4a28DF1b926646f94e6fE6f15828c491b4def5F", "getRatio", 1e18),
    "rETH":   ("0x0E82D4e66B8C41c532184BCd0d89781c0040d07A", "getRatio", 1e18),
}

_RATIO_ABI = [
    {"inputs": [], "name": "getRatio", "outputs": [{"name": "", "type": "int256"}], "stateMutability": "view", "type": "function"},
]

# Last fetched on-chain ratios: symbol → (ratio, timestamp)
_onchain_ratios: dict[str, tuple[float, float]] = {}
# FIX-RATIO-SOURCE: счётчик неудачных вызовов getRatio (observability)
_ratio_call_fails: dict[str, int] = {}


# ── Chainlink AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)
ANSWER_UPDATED_TOPIC = "0x" + Web3.keccak(text="AnswerUpdated(int256,uint256,uint256)").hex()

_PROXY_ABI = [
    {
        "inputs": [],
        "name": "aggregator",
        "outputs": [{"name": "", "type": "address"}],
        "stateMutability": "view",
        "type": "function",
    }
]

# le-base dry-run finding (2026-08-12): config.CHAINLINK_LATEST_ANSWER_ONLY feeds are Aave
# Price-Cap-Adapters implementing only the legacy AggregatorInterface — latestRoundData()
# reverts unconditionally on them (verified via eth_getCode selector scan, see config.py).
# They have no roundId/updatedAt/round concept at all (the adapter recomputes live on every
# call) — callers pass round_id=None (documented always-overwrite mode, same as composite
# LST updates) and updated_at=int(time.time()) since the read IS the freshness signal.
# latestAnswer()/decimals() are added to the SAME ABI (not a separate one) so every contract
# object built with _CHAINLINK_ABI can serve both read styles without a second Contract().
_CHAINLINK_ABI = [
    {
        "inputs": [],
        "name": "latestRoundData",
        "outputs": [
            {"name": "roundId",         "type": "uint80"},
            {"name": "answer",          "type": "int256"},
            {"name": "startedAt",       "type": "uint256"},
            {"name": "updatedAt",       "type": "uint256"},
            {"name": "answeredInRound", "type": "uint80"},
        ],
        "stateMutability": "view",
        "type": "function",
    },
    {"inputs": [], "name": "latestAnswer",
     "outputs": [{"name": "", "type": "int256"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals",
     "outputs": [{"name": "", "type": "uint8"}],
     "stateMutability": "view", "type": "function"},
]


def _fetch_answer_only_price(contract) -> float | None:
    """latestAnswer()+decimals() read for a config.CHAINLINK_LATEST_ANSWER_ONLY feed.
    Returns None on non-positive/failed reads so callers keep existing skip logic."""
    answer = contract.functions.latestAnswer().call()
    decimals = contract.functions.decimals().call()
    price = answer / (10 ** decimals)
    return price if price > 0 else None

_OCR2_CONFIG_ABI = [
    {
        "inputs": [],
        "name": "latestConfigDetails",
        "outputs": [
            {"name": "configCount",  "type": "uint32"},
            {"name": "blockNumber",  "type": "uint32"},
            {"name": "configDigest", "type": "bytes32"},
        ],
        "stateMutability": "view",
        "type": "function",
    }
]


def _resolve_aggregators() -> dict[str, str]:
    """
    Resolve proxy → underlying aggregator addresses via proxy.aggregator().
    AnswerUpdated events are emitted by aggregators, not proxies.
    Returns {symbol: aggregator_checksum_address}.
    Tries RPC_WARM first, then RPC_COLD, then RPC_EXEC_PRIMARY as last resort.
    """
    _rpc_candidates = [u for u in [RPC_WARM, RPC_COLD, RPC_EXEC_PRIMARY] if u]
    result = {}
    for symbol, proxy_addr in CHAINLINK_FEEDS.items():
        for rpc_url in _rpc_candidates:
            try:
                w3   = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={"timeout": 10}))
                proxy = w3.eth.contract(
                    address=Web3.to_checksum_address(proxy_addr),
                    abi=_PROXY_ABI,
                )
                agg_addr = proxy.functions.aggregator().call()
                result[symbol] = Web3.to_checksum_address(agg_addr)
                print(f"[PRICE] {symbol} aggregator resolved: {agg_addr}")
                break
            except Exception as e:
                print(f"[PRICE] {symbol} aggregator resolve failed ({rpc_url.split('//')[1][:20]}): {e}")
    return result


# ── OCR2 forwarder / config-digest discovery — REMOVED (Base, 2026-08-11) ─────
# `_discover_ocr_forwarders()` and `_discover_config_digests()` lived here (~150
# lines, plus a 30-min refresh thread and a 200k-block chunked scan at startup).
# They existed for one consumer: the Arbitrum sequencer_feed decoder, which had to
# recognise a Chainlink keeper TX *by its destination* and decode OCR2 transmit()
# calldata to guess the incoming price. On Base the preconf feed reads the
# aggregator's own AnswerUpdated log (address + roundId + price, no guessing), so
# the whole discovery apparatus — including the forwarder→symbol map that was wrong
# 72% of the time on shared forwarders (P1-4, SENTINEL_LAG audit) — has no consumer.
# Retired with services/sequencer_feed.py; see services/flashblocks_feed.py.


def _compute_wsteth_usd(source: str, log: bool = False, silent: bool = False):
    """
    Пересчитываем wstETH/USD = wstETH_ETH_ratio × WETH/USD и публикуем PRICE_UPDATE.
    log=True — вызывается при смене ratio (wstETH_ETH feed); False — при смене WETH.
    silent=True — Option B: вызов из WETH-пути; обновляем кэши, но не публикуем
    PRICE_UPDATE и не вызываем notify_update — hf_worker обработает inline.
    """
    if _wsteth_eth_ratio <= 0:
        return
    # WARM P1 #7: split the WETH source. price_cache (fast HF/wake) may use the CEX-able
    # get_price; oracle_price_cache MUST stay Chainlink-only (Plan 14) → get_oracle_price
    # (oracle-first, same pattern as oracle_tx_worker / force_fetch).
    weth_fast = get_price("WETH")
    if not weth_fast or weth_fast <= 0:
        return
    wsteth_usd = _wsteth_eth_ratio * weth_fast
    update_price("wstETH", wsteth_usd)
    # oracle-only composite: None until first Chainlink WETH → skip oracle write
    # (safe-by-default: oracle gate sees not_ready instead of a CEX-contaminated value).
    weth_oracle = get_oracle_price("WETH")
    wsteth_usd_oracle = (_wsteth_eth_ratio * weth_oracle) if (weth_oracle and weth_oracle > 0) else None
    _oracle_changed = update_oracle_price("wstETH", wsteth_usd_oracle) if wsteth_usd_oracle is not None else False
    # 2026-05-26 ARCH FIX: set_onchain_round_seen() must be HTTP-only — Alchemy WS
    # на Arbitrum доставляет AnswerUpdated до финального on-chain inclusion (sentinel
    # confirms 478-1052ms after WS). Marking round_seen on WS hides real inclusion
    # gap → ложные PASS на gate 16 → inclusion<0 reverts (см. кейс 2026-05-26 weETH/WETH $44k).
    # oracle_tx_worker (500ms poll AnswerUpdated getLogs) + Phase 2 sentinel HTTP poll —
    # единственные легитимные источники round_seen.
    update_price_history("wstETH", wsteth_usd)
    # Audit13 Variant A: refresh presign for attack-mode wstETH positions BEFORE
    # notifying sniper_loop. Ensures 0ms sign when Chainlink ratio crosses — even
    # if previous presign expired between WETH ticks (TTL=30s vs WETH heartbeat 60-300s).
    _refresh_corr_presign_inline("wstETH", log=log)
    if not silent:
        if _oracle_changed:
            notify_update("wstETH")
        publish({"type": PRICE_UPDATE, "asset": "wstETH", "price": wsteth_usd, "t": time.time(), "source": source})
    _record_price_update("wstETH", wsteth_usd, source)
    if log:
        print(f"[PRICE] wstETH ratio updated: {_wsteth_eth_ratio:.6f} ETH → ${wsteth_usd:.2f} [{source}]")
    # WARM P1 #6/#7: confirmed_price MUST be the Chainlink-clean composite (or None →
    # the F6 caller-guard skips set_onchain_round_seen, keeping Gate 12b uncontaminated).
    return wsteth_usd_oracle


def _refresh_corr_presign_inline(symbol: str, log: bool = False) -> None:
    """
    Audit13 Variant A: refresh presign for attack-mode corr-pair positions inline
    in price_worker, BEFORE notify_update(). Guarantees 0ms sign latency when
    sniper_loop wakes and fires — even if previous presign expired.

    Fast path: _try_presign() no-ops if cache hit (fresh presign exists).
    Typical overhead: <0.2ms (cache lookup). On presign miss: ~8ms (ECDSA×2).
    Called only for LST ratio updates (log=True path = actual Chainlink ratio change).
    """
    if not log:
        return  # only on actual ratio updates, not every WETH tick
    try:
        from cache.watchlist_cache import get_positions as _wl_get
        from analysis.debt_side_utils import is_correlated_debt_pair
        from workers.decision_worker import _try_presign
        from config import HF_ATTACK_WINDOW, GAS_MULTIPLIER_ATTACK

        positions = _wl_get(symbol)
        if not positions:
            return

        # Audit20 Bug-C3: use ratio-based hf for attack window check (WETH-invariant).
        # Previous: cur_price/liq_price — biased when WETH spikes: WETH+5% makes USD hf
        # appear 5% higher → attack window check fails → presign skipped → on-chain HF
        # unchanged (ratio-based) but presign expires → 8ms live sign on next ratio update.
        cur_ratio = (
            _wsteth_eth_ratio if symbol == "wstETH" else
            _weeth_eth_ratio  if symbol == "weETH"  else
            _reth_eth_ratio   if symbol == "rETH"   else 0.0
        )
        refreshed = 0
        for borrower, pos in list(positions.items()):
            debt_sym = getattr(pos, "debt_symbol", "")
            if not is_correlated_debt_pair(symbol, debt_sym):
                continue
            corr_ratio_liq = getattr(pos, "corr_ratio_liq", 0.0)
            calldata = getattr(pos, "pre_calldata", None)
            if not calldata or corr_ratio_liq <= 0 or cur_ratio <= 0:
                continue
            if cur_ratio / corr_ratio_liq > HF_ATTACK_WINDOW:
                continue  # outside attack window by ratio — WETH-invariant check
            _try_presign(borrower, calldata, GAS_MULTIPLIER_ATTACK)
            refreshed += 1
        if refreshed and log:
            print(f"[PRICE] {symbol} inline presign refresh: {refreshed} attack positions")
    except Exception:
        pass


def _update_corr_ratio_liq_watchlist(anchor_sym: str) -> None:
    """FIX-3 (2026-05-22): Refresh corr_ratio_liq for all watchlist LST/WETH positions.

    Called on every WETH oracle round (including heartbeats < 0.5% deviation threshold).
    Prevents false-positive fires caused by corr_ratio_liq drift when WETH ticks between
    breakdown and fire (root cause of 2026-05-21 18:53 wstETH/WETH revert incident).

    FIX-3-A (2026-06-04): age guard — skip update when liq_price is stale (>15s).
    Writing corr_ratio_liq = stale_liq_price / live_anchor produces ratio drift that
    gate 11 USD safety guard has to absorb, wasting getUserAccountData calls.

    FIX-3-B (2026-06-04): per-collateral anchor — tBTC debt = WBTC, not WETH.
    Old code always used WETH as anchor → for tBTC/WBTC positions:
    corr_ratio_liq = liq_price_tBTC / WETH_price ≈ 70000/3500 = 20 (should be ≈1.06)
    → corr_ratio_hf ≈ 0.05 on every WETH tick, corrupting gate 11 for all tBTC positions.
    """
    # Per-collateral anchor: debt symbol price to use as denominator.
    # tBTC debt is WBTC (not WETH) — must use WBTC oracle as anchor.
    _ANCHOR_FOR_COLL: dict[str, str] = {
        "wstETH": "WETH",
        "weETH":  "WETH",
        "rETH":   "WETH",
        "tBTC":   "WBTC",
    }
    try:
        from cache.price_cache import get_oracle_price as _get_op
        from cache.watchlist_cache import get_positions as _wl_get
        from analysis.debt_side_utils import is_correlated_debt_pair
        from cache.position_cache import safe_age as _safe_age_corr
        _now = time.time()
        updated = 0
        for coll_sym, anchor_debt in _ANCHOR_FOR_COLL.items():
            anchor_p = _get_op(anchor_debt)
            if not anchor_p or anchor_p <= 0:
                continue
            positions = _wl_get(coll_sym)
            if not positions:
                continue
            for pos in positions.values():
                debt_sym = getattr(pos, "debt_symbol", "")
                if not is_correlated_debt_pair(coll_sym, debt_sym):
                    continue
                if pos.liq_price <= 0:
                    continue
                # BUG-CROSS-LST (2026-06-09): skip update for cross-LST pairs (weETH/wstETH,
                # rETH/wstETH). For these pairs debt_sym ≠ anchor_debt (e.g. debt="wstETH"
                # but anchor_debt="WETH"). Using stale liq_price/WETH instead of
                # liq_price/wstETH inflates corr_ratio_liq by the WETH drop factor →
                # _corr_ratio_hf deflated → Gate 11 passes on false positives → revert.
                # corr_ratio_liq for cross-LST pairs is correctly set by breakdown_worker
                # (formula: liq_price × debt_tokens / total_debt_usd, Aave prices cancel)
                # and is WETH-independent — no WETH-tick refresh needed.
                # NB: ratio-invariant формула ниже тоже только для debt==anchor пар —
                # для cross-LST нужен ratio coll_LST/debt_LST, а не coll_LST/ETH.
                if debt_sym != anchor_debt:
                    continue
                # FIX-CORR-RATIO-INVARIANT (2026-06-11, BUG-WETH-LIQPRICE-STALE):
                # For LST collaterals (weETH, wstETH, rETH) with known on-chain staking
                # ratio, compute corr_ratio_liq directly from the ratio rather than mixing
                # stale USD liq_price with live anchor price.
                # When WETH drops, liq_price (set at old WETH) / new_WETH = inflated ratio →
                # _ratio_hf = HF_real × (WETH_new/WETH_old) → false fire when WETH drops > HF-1.
                # Using on-chain ratio: corr_ratio_liq = LST_ETH_onchain / HF_onchain is
                # WETH-invariant. Этот путь НЕ зависит от liq_price — age-guard FIX-3-A
                # к нему не применяется (2026-06-11: раньше стоял до этой ветки и глушил
                # её полностью — у боевых позиций liq_age 33s+ на момент файра).
                _on_r = _onchain_ratios.get(coll_sym)   # (LST_ETH_ratio, timestamp)
                _hf_oc = getattr(pos, "onchain_hf", 0.0) or 0.0
                _hf_age = _now - getattr(pos, "onchain_hf_at", 0.0)
                if _on_r and _on_r[0] > 0 and _hf_oc > 0 and _hf_age < 30.0:
                    from cache.position_cache import apply_update as _pos_apply_pw
                    _pos_apply_pw(pos, _stream="pos_corr", corr_ratio_liq=_on_r[0] / _hf_oc)
                    updated += 1
                    continue
                # FIX-3-A: fallback only when liq_price is fresh (<15s).
                # Stale liq_price mixed with live anchor produces systematic ratio error.
                # FIX-DESIGN5: use safe_age() instead of raw subtraction — raw subtraction
                # gives negative age on NTP backward step → always < 15 threshold →
                # corr_ratio_liq updated with mismatched oracle-lag / stale liq_price.
                _liq_age = _safe_age_corr(
                    getattr(pos, "liq_price_updated_at", 0.0), now=_now, never=float("inf")
                )
                if _liq_age >= 15.0:
                    continue
                # fallback if onchain_hf stale
                from cache.position_cache import apply_update as _pos_apply_pw2
                _pos_apply_pw2(pos, _stream="pos_corr", corr_ratio_liq=pos.liq_price / anchor_p)
                updated += 1
        if updated:
            print(f"[PRICE] corr_ratio_liq refresh: {anchor_sym} → {updated} watchlist positions")
    except Exception:
        pass


def _compute_reth_usd(source: str, log: bool = False, silent: bool = False):
    """rETH/USD = rETH_ETH ratio × WETH/USD. silent=True: Option B WETH-path, кэши обновляем но hf_worker inline."""
    if _reth_eth_ratio <= 0:
        return
    # WARM P1 #7: split WETH source — fast (CEX-able) for price_cache, oracle-only for oracle_price_cache.
    weth_fast = get_price("WETH")
    if not weth_fast or weth_fast <= 0:
        return
    reth_usd = _reth_eth_ratio * weth_fast
    update_price("rETH", reth_usd)
    weth_oracle = get_oracle_price("WETH")
    reth_usd_oracle = (_reth_eth_ratio * weth_oracle) if (weth_oracle and weth_oracle > 0) else None
    _oracle_changed = update_oracle_price("rETH", reth_usd_oracle) if reth_usd_oracle is not None else False
    # 2026-05-26 ARCH FIX: set_onchain_round_seen — HTTP-only (см. _compute_wsteth_usd).
    update_price_history("rETH", reth_usd)
    # Audit20 Bug-C4: inline presign refresh for rETH — same as wstETH/weETH.
    _refresh_corr_presign_inline("rETH", log=log)
    if not silent:
        if _oracle_changed:
            notify_update("rETH")
        publish({"type": PRICE_UPDATE, "asset": "rETH", "price": reth_usd, "t": time.time(), "source": source})
    _record_price_update("rETH", reth_usd, source)
    if log:
        print(f"[PRICE] rETH ratio updated: {_reth_eth_ratio:.6f} ETH → ${reth_usd:.2f} [{source}]")
    # WARM P1 #6/#7: confirmed_price = Chainlink-clean composite (or None → F6 guard skips).
    return reth_usd_oracle


def _compute_weeth_usd(source: str, log: bool = False, silent: bool = False):
    """weETH/USD = weETH_ETH ratio × WETH/USD. silent=True: Option B WETH-path, кэши обновляем но hf_worker inline."""
    if _weeth_eth_ratio <= 0:
        return
    # WARM P1 #7: split WETH source — fast (CEX-able) for price_cache, oracle-only for oracle_price_cache.
    weth_fast = get_price("WETH")
    if not weth_fast or weth_fast <= 0:
        return
    weeth_usd = _weeth_eth_ratio * weth_fast
    update_price("weETH", weeth_usd)
    weth_oracle = get_oracle_price("WETH")
    weeth_usd_oracle = (_weeth_eth_ratio * weth_oracle) if (weth_oracle and weth_oracle > 0) else None
    _oracle_changed = update_oracle_price("weETH", weeth_usd_oracle) if weeth_usd_oracle is not None else False
    # 2026-05-26 ARCH FIX: set_onchain_round_seen — HTTP-only (см. _compute_wsteth_usd).
    update_price_history("weETH", weeth_usd)
    # Audit13 Variant A: same as wstETH — refresh presign before notifying sniper_loop.
    _refresh_corr_presign_inline("weETH", log=log)
    if not silent:
        if _oracle_changed:
            notify_update("weETH")
        publish({"type": PRICE_UPDATE, "asset": "weETH", "price": weeth_usd, "t": time.time(), "source": source})
    _record_price_update("weETH", weeth_usd, source)
    if log:
        print(f"[PRICE] weETH ratio updated: {_weeth_eth_ratio:.6f} ETH → ${weeth_usd:.2f} [{source}]")
    # WARM P1 #6/#7: confirmed_price = Chainlink-clean composite (or None → F6 guard skips).
    return weeth_usd_oracle


def _record_price_update(symbol: str, price: float, source: str):
    """Track interval between price updates and persist to DB."""
    now = time.time()
    interval_ms = (now - _last_price_time[symbol]) * 1000 if symbol in _last_price_time else None
    _last_price_time[symbol] = now
    try:
        db.insert_price_update(symbol, price, interval_ms, source)
    except Exception:
        pass  # never block price pipeline on DB error


# ── BUG-83-A force-fetch (2026-05-16) ─────────────────────────────────────────
# After a PRE_EVENT revert with inclusion<0, the keeper TX has landed on-chain
# but our WS subscription or HTTP poll may not have picked up the new round yet
# (observed 7–12s lag from on-chain include to oracle_price_cache update). That
# creates a "blind window": cooldown ends, but oracle_price_cache still shows
# the old value → gate blocks → competitor wins.
#
# force_fetch synchronously calls latestRoundData on a one-shot HTTP w3 and
# pushes the value into oracle_price_cache. Throttled per-asset to avoid
# burning Alchemy CUs if the same revert pattern repeats. Best-effort —
# failures are logged but never propagate.
import threading as _ff_threading
from concurrent.futures import ThreadPoolExecutor

_force_fetch_lock = _ff_threading.Lock()
_force_fetch_last: dict[str, float] = {}
_FORCE_FETCH_THROTTLE_SEC = 2.0  # at most once per 2s per asset

# FIX-STALE-RPC (2026-07-19): latestRoundData со stale-реплики RPC. Инцидент 2026-07-18
# 17:27 — Alchemy warm вернула round 17-дневной давности (WETH $1581.85 от 07-01),
# движок увидел фантомный краш −14% и дважды выстрелил в здоровые позиции (2 реверта).
# Отсечка по on-chain updatedAt: 26ч > максимального heartbeat Chainlink-фидов (24ч),
# ложных дропов на живом фиде не бывает; мелкое отставание реплики ловит round-guard.
_MAX_ROUND_AGE_SEC = 26 * 3600


def _round_data_is_stale(symbol: str, data, source: str) -> bool:
    """True (и лог) если updatedAt раунда старше _MAX_ROUND_AGE_SEC."""
    updated_at = int(data[3])
    age = time.time() - updated_at
    if updated_at and age > _MAX_ROUND_AGE_SEC:
        print(
            f"[PRICE] {source} {symbol}: STALE round age={age / 3600:.1f}h "
            f"round={int(data[0])} answer={data[1]} — dropped (stale RPC replica?)"
        )
        return True
    return False
# FIX-OOM-P0-1 (2026-05-24): reuse thread pool instead of raw Thread() to prevent
# glibc arena fragmentation. Raw Thread.start() creates a new OS thread → new arena.
# During volatile markets (many STALE_BLOCK events), this leaks RSS +1-2 MB per wave.
_force_fetch_pool = ThreadPoolExecutor(max_workers=10, thread_name_prefix="ff_worker")


# P2 #22: was a 2nd local copy of the asset→ratio-feed map; now the config-backed alias.
_LST_RATIO_FEED_NAME = _LST_ASSET_TO_RATIO_FEED


_ff_w3_cache: dict = {}
_ff_w3_lock = _ff_threading.Lock()


def _ff_w3(url: str):
    """V5E (20.11): один Web3 на URL. Новый HTTPProvider на каждый вызов = новый HTTPSessionManager = новый
    TCP+TLS (web3 7 кэширует Session внутри провайдера по потоку+URL); проба 20.11: 85% CPU _force_fetch_worker —
    рукопожатие TLS. Потоки пула ff_worker постоянны → сессии живут."""
    w3 = _ff_w3_cache.get(url)
    if w3 is None:
        with _ff_w3_lock:
            w3 = _ff_w3_cache.get(url)
            if w3 is None:
                w3 = _ff_w3_cache[url] = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 3}))
    return w3


def _force_fetch_worker(asset: str) -> None:
    global _wsteth_eth_ratio, _reth_eth_ratio, _weeth_eth_ratio
    try:
        from config import CHAINLINK_FEEDS as _CL
        rpc_url = RPC_WARM or RPC_COLD
        if not rpc_url:
            return
        w3 = _ff_w3(rpc_url)

        # B-2 (2026-05-23): LST composite assets (wstETH/rETH/weETH) — fetch the ratio
        # feed (1e18 decimals) and multiply by current WETH/USD to derive USD price.
        # Previously silently skipped → blind window after PRE_EVENT revert until WS
        # delivered new AnswerUpdated (7-12s historically, shorter with calldata-decode
        # but still a gap that costs us competitor races).
        # le-base dry-run finding (2026-08-12): on Base, CHAINLINK_FEEDS has no "_ETH"
        # ratio-key entries at all (rebuilt Phase 5.6 as direct USD Aave Price-Cap-Adapter
        # feeds) — _CL.get(lst_feed) is always None here now, so this branch is dead for
        # every asset currently in _LST_RATIO_FEED_NAME. Guarded (not removed) rather than
        # deleted so a real ratio feed added later still routes correctly; falls through to
        # the direct Non-LST path below, same as it does for every other Base LST/LRT symbol.
        lst_feed = _LST_RATIO_FEED_NAME.get(asset)
        if lst_feed and _CL.get(lst_feed):
            ratio_proxy = _CL.get(lst_feed)
            weth_p = get_oracle_price("WETH") or get_price("WETH") or 0.0
            if weth_p <= 0:
                return
            contract = w3.eth.contract(
                address=Web3.to_checksum_address(ratio_proxy),
                abi=_CHAINLINK_ABI,
            )
            data = contract.functions.latestRoundData().call()
            # FIX-STALE-RPC: не принимать древний ratio-раунд со stale-реплики.
            if _round_data_is_stale(asset, data, "force_fetch"):
                return
            ratio = data[1] / 1e18
            if ratio <= 0:
                return
            # WARM P1 #8: monotonic guard on the PROXY roundId (same namespace as HTTP poll),
            # checked BEFORE overwriting the global ratio. Composite update_oracle_price stays
            # round_id=None (value-dedup) — the proxy-vs-aggregator namespaces are kept in
            # separate trackers (_lst_ratio_round_http vs _lst_ratio_round_ws) to avoid the
            # cross-namespace collision a single _oracle_round_id key would create.
            _ff_round = int(data[0])
            _last = _lst_ratio_round_http.get(asset, 0)
            if _last and _ff_round <= _last:
                _lst_ratio_stale_drops[asset] = _lst_ratio_stale_drops.get(asset, 0) + 1
                return
            if _ff_round:
                _lst_ratio_round_http[asset] = _ff_round
            usd_price = ratio * weth_p
            prev = get_price(asset) or 0.0
            updated = update_oracle_price(asset, usd_price)
            if not updated:
                return
            # Also keep cached ratio in sync so subsequent WETH update recomputes consistently.
            if asset == "wstETH":
                _wsteth_eth_ratio = ratio
            elif asset == "rETH":
                _reth_eth_ratio = ratio
            elif asset == "weETH":
                _weeth_eth_ratio = ratio
            update_price(asset, usd_price)
            # 2026-05-26 ARCH FIX: HTTP-confirmed. BUG-GATE12B-POISON: pass on-chain price.
            set_onchain_round_seen(asset, confirmed_price=usd_price)
            notify_update(asset)
            _record_price_update(asset, usd_price, "force_fetch")
            print(
                f"[PRICE] force_fetch {asset} (LST): ratio={ratio:.6f} × WETH=${weth_p:.2f} "
                f"= ${usd_price:.4f} (prev=${prev:.4f}) — post-PRE_EVENT recovery"
            )
            return

        # Non-LST: existing USD-feed path.
        proxy_addr = _CL.get(asset)
        if not proxy_addr:
            return
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(proxy_addr),
            abi=_CHAINLINK_ABI,
        )
        if asset in CHAINLINK_LATEST_ANSWER_ONLY:
            price = _fetch_answer_only_price(contract)
            if price is None:
                return
            round_id = None
            updated_at = int(time.time())
        else:
            data = contract.functions.latestRoundData().call()
            # FIX-STALE-RPC: инцидент 2026-07-18 — именно этот путь 07-17 20:03 записал
            # 17-дневный round 175835 ($1581.85) в кэш.
            if _round_data_is_stale(asset, data, "force_fetch"):
                return
            round_id = int(data[0])  # uint80 roundId
            price = data[1] / chainlink_scale(asset)  # USD feed (1e8; ZEC/USD 1e18 — BR6)
            if price <= 0:
                return
            updated_at = int(data[3])
        # Only update if newer than current cache (monotonic guard, BUG-83-FOLLOWUP-1).
        prev = get_price(asset) or 0.0
        updated = update_oracle_price(asset, price, round_id=round_id, updated_at=updated_at)
        # 2026-05-26 ARCH FIX: HTTP-confirmed. BUG-GATE12B-POISON: pass on-chain price.
        # FIX-ROUND-NS (2026-06-11): round_seen ставим ДО accept-гейта — после фикса
        # namespace reject означает «этот раунд уже в кэше от WS», но latestRoundData
        # всё равно подтверждает его on-chain (ws_lead обязан обнулиться).
        set_onchain_round_seen(asset, confirmed_price=price)
        # FIX-WETH-LST-SYNC: WETH-подтверждение обязано синкать composite LST.
        if asset == "WETH":
            confirm_weth_derived_round_seen(price)
        if not updated:
            # Round already in cache — skip downstream notify to avoid spurious wakeups.
            return
        # Also nudge price_cache so any consumer that checks get_price sees fresh value
        update_price(asset, price)
        notify_update(asset)
        _record_price_update(asset, price, "force_fetch")
        print(
            f"[PRICE] force_fetch {asset}: ${price:.4f} round={round_id} "
            f"(prev=${prev:.4f}) — post-PRE_EVENT recovery"
        )
    except Exception as e:
        print(f"[PRICE] force_fetch {asset} error: {e}")


def force_fetch(asset: str) -> None:
    """Async one-shot latestRoundData fetch → oracle_price_cache update.

    Called by receipt_collector after a PRE_EVENT revert with inclusion<0 to
    close the oracle-lag blind window (BUG-83-A). Runs in a daemon thread so
    it never blocks the caller. Per-asset throttle prevents storm fetches.
    """
    now = time.time()
    with _force_fetch_lock:
        last = _force_fetch_last.get(asset, 0.0)
        if now - last < _FORCE_FETCH_THROTTLE_SEC:
            return
        _force_fetch_last[asset] = now
    _force_fetch_pool.submit(_force_fetch_worker, asset)


def _handle_log(log: dict, addr_to_symbol: dict):
    """Decode one AnswerUpdated log and publish PRICE_UPDATE."""
    # FIX-N1: global declaration must be at top of function (before any assignment)
    global _wsteth_eth_ratio, _reth_eth_ratio, _weeth_eth_ratio, _ws_last_event_ts
    try:
        topics = log.get("topics", [])
        if len(topics) < 2:
            return

        addr   = log.get("address", "").lower()
        symbol = addr_to_symbol.get(addr)
        if not symbol:
            return

        # topics[1] = current price (int256 indexed, big-endian 32 bytes)
        raw = topics[1]
        price_raw = int.from_bytes(raw if isinstance(raw, bytes) else bytes.fromhex(raw[2:]), "big")

        # Two's complement for int256 (prices are always positive but be safe)
        if price_raw >= 2 ** 255:
            price_raw -= 2 ** 256

        # BUG-83-FOLLOWUP-1: extract roundId (topics[2] = uint256 indexed) so
        # update_oracle_price() can reject stale writes from HTTP poll.
        round_id = 0
        if len(topics) >= 3:
            r = topics[2]
            try:
                round_id = int.from_bytes(r if isinstance(r, bytes) else bytes.fromhex(r[2:]), "big")
            except Exception:
                round_id = 0

        # Chainlink USD feeds: 8 decimals. ETH ratio feeds (*_ETH): 18 decimals.
        _ratio_symbols = ("wstETH_ETH", "rETH_ETH", "weETH_ETH")
        decimals = 1e18 if symbol in _ratio_symbols else chainlink_scale(symbol)
        price = price_raw / decimals
        if price <= 0:
            return

        if symbol == "wstETH_ETH":
            # WARM P1 #8: drop stale/out-of-order WS ratio (aggregator roundId) BEFORE
            # overwriting the global — else the poison survives into the next WETH tick.
            _last = _lst_ratio_round_ws.get("wstETH", 0)
            if round_id and _last and round_id <= _last:
                _lst_ratio_stale_drops["wstETH"] = _lst_ratio_stale_drops.get("wstETH", 0) + 1
                _ws_last_event_ts = time.time()
                return
            if round_id:
                _lst_ratio_round_ws["wstETH"] = round_id
            _ratio_changed = abs(price - _wsteth_eth_ratio) > 1e-9  # B3: align с HTTP path
            _wsteth_eth_ratio = price
            _compute_wsteth_usd("ws", log=_ratio_changed)
            _ws_last_event_ts = time.time()
            return

        if symbol == "rETH_ETH":
            _last = _lst_ratio_round_ws.get("rETH", 0)
            if round_id and _last and round_id <= _last:
                _lst_ratio_stale_drops["rETH"] = _lst_ratio_stale_drops.get("rETH", 0) + 1
                _ws_last_event_ts = time.time()
                return
            if round_id:
                _lst_ratio_round_ws["rETH"] = round_id
            _ratio_changed = abs(price - _reth_eth_ratio) > 1e-9
            _reth_eth_ratio = price
            _compute_reth_usd("ws", log=_ratio_changed)
            _ws_last_event_ts = time.time()
            return

        if symbol == "weETH_ETH":
            _last = _lst_ratio_round_ws.get("weETH", 0)
            if round_id and _last and round_id <= _last:
                _lst_ratio_stale_drops["weETH"] = _lst_ratio_stale_drops.get("weETH", 0) + 1
                _ws_last_event_ts = time.time()
                return
            if round_id:
                _lst_ratio_round_ws["weETH"] = round_id
            _ratio_changed = abs(price - _weeth_eth_ratio) > 1e-9
            _weeth_eth_ratio = price
            _compute_weeth_usd("ws", log=_ratio_changed)
            _ws_last_event_ts = time.time()
            return

        update_price(symbol, price)
        # BUG-83-FOLLOWUP-1: pass round_id so HTTP poll cannot roll back this WS update.
        _accepted = update_oracle_price(symbol, price, round_id=round_id if round_id else None)
        if not _accepted:
            return  # stale round — drop silently, do not notify sniper
        # 2026-05-26 ARCH FIX: set_onchain_round_seen() здесь УБРАН.
        # Эмпирически Alchemy WS на Arbitrum доставляет AnswerUpdated до финального on-chain
        # inclusion (Phase 2 sentinel HTTP confirm lag = 478-1052ms после WS). Маркировка
        # round_seen на WS hides реальный inclusion-gap → gate 16 ws_lead=0 → ложные PASS →
        # inclusion<0 reverts (см. 2026-05-26 weETH/WETH $44k loss).
        # Authoritative round_seen ставится только oracle_tx_worker (500ms poll getLogs)
        # и Phase 2 sentinel/poll после HTTP latestRoundData confirm.
        update_price_history(symbol, price)
        notify_update(symbol)
        publish({"type": PRICE_UPDATE, "asset": symbol, "price": price, "t": time.time(), "source": "chainlink_ws"})
        _record_price_update(symbol, price, "ws")

        # FIX-N1: mark WS as alive so HTTP polling can back off
        _ws_last_event_ts = time.time()

        # BUG-56-14: feed consecutive block numbers to sequencer_queue_estimator
        if _record_block is not None:
            raw_blk = log.get("blockNumber")
            if raw_blk is not None:
                try:
                    _record_block(int(raw_blk, 16) if isinstance(raw_blk, str) else int(raw_blk))
                except Exception:
                    pass

        _health.heartbeat("price_worker")

        # При обновлении WETH — пересчитываем все composite цены и corr_ratio_liq.
        # silent=True: Option B — hf_worker обработает LST позиции inline при WETH событии.
        if symbol == "WETH":
            _compute_wsteth_usd("chainlink_ws", silent=True)
            _compute_reth_usd("chainlink_ws", silent=True)
            _compute_weeth_usd("chainlink_ws", silent=True)
            _update_corr_ratio_liq_watchlist("WETH")  # FIX-3: refresh corr_ratio_liq on heartbeat

    except Exception as e:
        print(f"[PRICE] log decode error: {e}")


# ── WebSocket subscription (true push) ───────────────────────────────────────

async def _ws_price_worker():
    from web3 import AsyncWeb3
    from web3.providers.persistent import WebSocketProvider

    # Resolve real aggregator addresses before opening WS connection.
    # Proxy addresses don't emit AnswerUpdated — aggregators do.
    aggregators = _resolve_aggregators()
    if not aggregators:
        print("[PRICE] WebSocket: no aggregators resolved — WS disabled")
        return

    # Expose aggregator addresses so sniper_loop Phase 2 can poll round IDs directly.
    _module_aggregators.update(aggregators)

    addr_to_symbol = {addr.lower(): symbol for symbol, addr in aggregators.items()}
    agg_addresses  = list(aggregators.values())

    # Share the resolution with the other AnswerUpdated consumers (oracle_logs_loop,
    # flashblocks_feed) — they must never fall back to proxy addresses, which emit
    # nothing (see services/chainlink_aggregators.py).
    try:
        from services.chainlink_aggregators import register_aggregators as _reg_agg
        _reg_agg({addr: sym for sym, addr in aggregators.items()})
    except Exception as _e:
        print(f"[PRICE] register_aggregators failed: {_e}")

    print(f"[PRICE] WebSocket connecting...")

    # BUG-E3 FIX: exponential backoff starting at 0.5s (was fixed 3s).
    # Fixed 3s + ~2s handshake = ~5s detection gap vs NYC during WS disconnect.
    # 0.5s → 1s → 2s → 4s → 8s → cap 15s. Resets to 0.5s after stable connection.
    _reconnect_delay = 0.5
    _MIN_STABLE_SEC   = 5.0   # connection considered stable after 5s of events

    # 2026-09-04: ТРЕТИЙ потребитель WSS (после sniper_oracle.price_feed_loop и
    # morpho_ws_discovery) — и с теми же двумя дефектами: свой локальный список,
    # состояние которого никому не видно, и `_ws_url_idx = 0` при стабильном
    # соединении, то есть возврат на primary при каждом реконнекте. Когда у Alchemy
    # кончилась месячная квота, этот воркер продолжал долбить его в одиночку
    # (`[PRICE] WebSocket error … Retries exceeded` в логе уже ПОСЛЕ того, как
    # два других воркера переехали на Chainstack). Общий пул с кулдауном.
    import services.ws_endpoint_pool as _wsp
    _ws_candidates = _wsp.candidates()
    if not _ws_candidates:
        print("[PRICE] нет ни одного WSS-эндпоинта — WS-путь выключен")
        return

    # WARM P1 #9: assets to refetch on RE-connect (feed names → asset names; LST ratio
    # feeds map to the LST asset, e.g. "wstETH_ETH" → "wstETH"). force_fetch handles both.
    _feed_to_asset = {v: k for k, v in _LST_RATIO_FEED_NAME.items()}
    _reconnect_force_fetch_assets = sorted({
        _feed_to_asset.get(_s, _s) for _s in addr_to_symbol.values()
    })
    _connected_before = False  # only gap-fill on reconnect, not the first connect

    while not KILL_EVENT.is_set():
        _t_connected = None
        _ws_url = _wsp.pick(_ws_candidates)
        try:
            async with AsyncWeb3(WebSocketProvider(_ws_url)) as w3:

                await w3.eth.subscribe("logs", {
                    "address": agg_addresses,
                    "topics":  [ANSWER_UPDATED_TOPIC],
                })

                _wsp.mark_ok(_ws_url)
                print(f"[PRICE] WebSocket subscribed via {_wsp.label(_ws_url)} — "
                      f"{len(agg_addresses)} Chainlink aggregators (~50ms)")
                # WARM P1 #9: on RE-connect, fire a one-shot force_fetch over tracked assets to
                # close the WS-gap latency hole immediately. Events mined during the gap already
                # arrived via oracle_tx_worker (getLogs, both caches) — this just snaps the
                # freshest price without waiting for the next 500ms scan / HTTP cycle. Skipped on
                # first connect (caches warm via HTTP/oracle_tx). force_fetch runs in a daemon
                # thread (non-blocking) and is per-asset throttled, so reconnect loops don't storm.
                # NOTE: deliberately NOT a getLogs backfill in the WS loop — that would duplicate
                # oracle_tx_worker's existing gap-free scan (see deep-dive #9 §8).
                if _connected_before:
                    for _a in _reconnect_force_fetch_assets:
                        force_fetch(_a)
                _connected_before = True
                _t_connected = asyncio.get_running_loop().time()

                async for message in w3.socket.process_subscriptions():

                    if KILL_EVENT.is_set():
                        break

                    # Reset backoff if connection was stable for at least _MIN_STABLE_SEC
                    if _t_connected and (asyncio.get_running_loop().time() - _t_connected) >= _MIN_STABLE_SEC:
                        _reconnect_delay = 0.5

                    result = message.get("result", {}) if isinstance(message, dict) else {}
                    _handle_log(result, addr_to_symbol)

        except Exception as e:
            # Переключение больше не ждёт, пока бэкофф доползёт до 15 с (шесть отказов):
            # отказ рукопожатия сразу уводит эндпоинт в общий кулдаун, и `pick()` на
            # следующей итерации отдаёт следующий.
            _cd = _wsp.mark_fail(_ws_url, e)
            _next = _wsp.pick(_ws_candidates)
            if _next != _ws_url:
                print(f"[PRICE] {_wsp.label(_ws_url)} → кулдаун {_cd:.0f}s "
                      f"({_mask_urls(e)[:60]}) — переключаюсь на {_wsp.label(_next)}")
                _reconnect_delay = 0.5
            else:
                print(f"[PRICE] WebSocket error: {_mask_urls(e)[:90]} — "
                      f"reconnecting in {_reconnect_delay:.1f}s")
            await asyncio.sleep(_reconnect_delay)
            _reconnect_delay = min(_reconnect_delay * 2, 15.0)


# ── HTTP polling fallback ─────────────────────────────────────────────────────

# ── HTTP-поллер: список эндпоинтов + перманентный бан (P2, разбор пролива 2026-08-28) ──
# Было: `[RPC_WARM, RPC_COLD]` — РОВНО ДВА URL, один из которых (Lava) отвечал 410 Gone, а
# ротация `(_http_idx + 1) % len(...)` через один шаг возвращала ровно в него. В логе это
# читалось буквально: «poll error: 410 … Gone» → «HTTP 3× fail — switching to
# https://base.lava.build». 3 024 таких строки за 3 часа, bootstrap 5/12 фидов, и как
# следствие — `price_unseeded` в MORPHO_FLOOR (возраст выборки > MORPHO_PRICE_MAX_AGE_SEC),
# то есть рабочий блокиратор любого реального шанса.
#
# Стало: (1) полноценный список в том же порядке, что у `rpc_protocol_pool.get_spot_w3`;
# (2) счётчик 3 фейлов ротирует НА СЛЕДУЮЩИЙ ЖИВОЙ; (3) 410/402/401/403 — это не «икота»,
# а «этого эндпоинта больше нет / квота кончилась»: URL банится до конца процесса и в
# ротацию не возвращается. Бан снимается только рестартом — намеренно: провайдер,
# вернувший 402, чинится деньгами, а не ретраями.
_HTTP_BAN_STATUSES = (401, 402, 403, 410)


def _http_status_of(exc: Exception) -> int | None:
    """HTTP-статус из исключения web3/requests (объект ответа или текст сообщения)."""
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int):
        return code
    m = _re.search(r"\b(\d{3})\s+(?:Client|Server)\s+Error", str(exc))
    return int(m.group(1)) if m else None


def _http_poll_urls() -> list[str]:
    """Кандидаты для ценового HTTP-поллинга, в порядке приоритета, без дублей и пустых."""
    import config as _cfg
    ordered = [
        RPC_WARM,                                  # роль «warm» (после 28.08 — Tenderly)
        getattr(_cfg, "RPC_PUBLICNODE", ""),
        getattr(_cfg, "RPC_TENDERLY", ""),
        getattr(_cfg, "RPC_BLASTAPI", ""),
        getattr(_cfg, "RPC_DRPC", ""),
        RPC_NATIVE,                                # base.org — последним: он PRIMARY у cold-пула
        RPC_COLD,
        getattr(_cfg, "RPC_1RPC", ""),
    ]
    out: list[str] = []
    for u in ordered:
        if isinstance(u, str) and u and u not in out:
            out.append(u)
    return out


def _http_price_worker():
    # FIX-R1: HTTP polling — warm path (backup для WS).
    # FIX-N1: Adaptive interval — 5 min when WS healthy, 30s when WS down.
    # Runtime fallback: при 3 последовательных ошибках — ротация на следующий ЖИВОЙ URL.
    _http_urls   = _http_poll_urls()
    _http_banned: set[str] = set()
    _http_idx    = 0
    _http_fails  = 0

    if not _http_urls:
        print("[PRICE] HTTP polling disabled — ни одного живого RPC-эндпоинта в конфиге")
        return

    def _make_w3(url: str):
        _w3 = Web3(Web3.HTTPProvider(url))
        return _w3, {
            sym: _w3.eth.contract(
                address=Web3.to_checksum_address(addr),
                abi=_CHAINLINK_ABI,
            )
            for sym, addr in CHAINLINK_FEEDS.items()
        }

    def _next_url(cur_idx: int) -> int:
        """Следующий индекс, пропуская забаненные. Все забанены → снимаем баны (иначе
        поллер замолкает навсегда) и логируем это явно."""
        nonlocal _http_banned
        n = len(_http_urls)
        for step in range(1, n + 1):
            cand = (cur_idx + step) % n
            if _http_urls[cand] not in _http_banned:
                return cand
        print(f"[PRICE] ⚠️  ВСЕ {n} ценовых эндпоинтов забанены — сбрасываю баны "
              f"({', '.join(u[:40] for u in sorted(_http_banned))})")
        _http_banned = set()
        return (cur_idx + 1) % n

    w3, feeds = _make_w3(_http_urls[_http_idx % len(_http_urls)])

    print(f"[PRICE] HTTP polling — {list(feeds.keys())} via {_http_urls[_http_idx][:48]} "
          f"({len(_http_urls)} endpoints: {', '.join(u.split('//')[-1].split('/')[0] for u in _http_urls)}) "
          f"(adaptive: {_HTTP_POLL_FAST}s WS-down / {_HTTP_POLL_SLOW}s WS-alive)")

    while not KILL_EVENT.is_set():
        # FIX-N1: determine poll interval based on WS health
        ws_alive = (time.time() - _ws_last_event_ts) < _WS_ALIVE_WINDOW
        poll_interval = _HTTP_POLL_SLOW if ws_alive else _HTTP_POLL_FAST

        for symbol, contract in feeds.items():
            try:
                if symbol in CHAINLINK_LATEST_ANSWER_ONLY:
                    price = _fetch_answer_only_price(contract)
                    if price is None:
                        continue
                    round_id = None
                    updated_at = int(time.time())
                else:
                    data  = contract.functions.latestRoundData().call()
                    # FIX-STALE-RPC: инцидент 2026-07-18 17:27 — этот путь записал WETH
                    # $1581.85 (round от 07-01) → фантомный краш −14% → 2 реверта.
                    if _round_data_is_stale(symbol, data, "http_poll"):
                        continue
                    # BUG-83-FOLLOWUP-1: extract roundId for monotonic guard.
                    round_id = int(data[0])
                    # USD feeds: 8 decimals. ETH ratio feeds (*_ETH): 18 decimals.
                    _ratio_symbols = ("wstETH_ETH", "rETH_ETH", "weETH_ETH")
                    decimals = 1e18 if symbol in _ratio_symbols else chainlink_scale(symbol)
                    price = data[1] / decimals
                    if price <= 0:
                        continue
                    updated_at = int(data[3])

                if symbol == "wstETH_ETH":
                    global _wsteth_eth_ratio
                    # WARM P1 #8: drop stale HTTP ratio (proxy roundId) BEFORE overwriting global.
                    _last = _lst_ratio_round_http.get("wstETH", 0)
                    if _last and round_id <= _last:
                        _lst_ratio_stale_drops["wstETH"] = _lst_ratio_stale_drops.get("wstETH", 0) + 1
                        continue
                    _lst_ratio_round_http["wstETH"] = round_id
                    ratio_changed = abs(price - _wsteth_eth_ratio) > 1e-9
                    _wsteth_eth_ratio = price
                    _wsteth_usd = _compute_wsteth_usd("http", log=ratio_changed)
                    # 2026-05-26 ARCH FIX: HTTP path подтверждает round on-chain.
                    # BUG-GATE12B-POISON: pass computed USD as confirmed_price.
                    # WARM P1 #6: skip round_seen when compute returned None (WETH not in
                    # price_cache yet) — confirmed_price=None would trip the legacy fallback
                    # that snapshots the pending price → Gate 12b silently disabled.
                    if _wsteth_usd:
                        set_onchain_round_seen("wstETH", confirmed_price=_wsteth_usd)
                    continue

                if symbol == "rETH_ETH":
                    global _reth_eth_ratio
                    # WARM P1 #8: drop stale HTTP ratio (proxy roundId) BEFORE overwriting global.
                    _last = _lst_ratio_round_http.get("rETH", 0)
                    if _last and round_id <= _last:
                        _lst_ratio_stale_drops["rETH"] = _lst_ratio_stale_drops.get("rETH", 0) + 1
                        continue
                    _lst_ratio_round_http["rETH"] = round_id
                    ratio_changed = abs(price - _reth_eth_ratio) > 1e-9
                    _reth_eth_ratio = price
                    _reth_usd = _compute_reth_usd("http", log=ratio_changed)
                    # 2026-05-26 ARCH FIX. BUG-GATE12B-POISON: pass computed USD.
                    # WARM P1 #6: skip round_seen on None compute (see wstETH branch).
                    if _reth_usd:
                        set_onchain_round_seen("rETH", confirmed_price=_reth_usd)
                    continue

                if symbol == "weETH_ETH":
                    global _weeth_eth_ratio
                    # WARM P1 #8: drop stale HTTP ratio (proxy roundId) BEFORE overwriting global.
                    _last = _lst_ratio_round_http.get("weETH", 0)
                    if _last and round_id <= _last:
                        _lst_ratio_stale_drops["weETH"] = _lst_ratio_stale_drops.get("weETH", 0) + 1
                        continue
                    _lst_ratio_round_http["weETH"] = round_id
                    ratio_changed = abs(price - _weeth_eth_ratio) > 1e-9
                    _weeth_eth_ratio = price
                    _weeth_usd = _compute_weeth_usd("http", log=ratio_changed)
                    # 2026-05-26 ARCH FIX. BUG-GATE12B-POISON: pass computed USD.
                    # WARM P1 #6: skip round_seen on None compute (see wstETH branch).
                    if _weeth_usd:
                        set_onchain_round_seen("weETH", confirmed_price=_weeth_usd)
                    continue

                update_price(symbol, price)
                # BUG-83-FOLLOWUP-1: monotonic guard — reject if WS already pushed a newer round.
                # FIX-STALE-RPC: updated_at нужен reset-эскейпу (иначе откат ≥ gap отвергается).
                _accepted = update_oracle_price(symbol, price, round_id=round_id, updated_at=updated_at)
                # BOTTLENECK-POST-4: HTTP latestRoundData is also on-chain.
                # BUG-GATE12B-POISON: pass on-chain price explicitly.
                # FIX-ROUND-NS (2026-06-11): round_seen ДО accept-гейта — после фикса
                # namespace reject = «раунд уже в кэше от WS» (рутинный случай), но
                # latestRoundData всё равно подтверждает его on-chain.
                set_onchain_round_seen(symbol, confirmed_price=price)
                if symbol == "WETH":
                    confirm_weth_derived_round_seen(price)
                if not _accepted:
                    continue
                update_price_history(symbol, price)
                notify_update(symbol)
                publish({"type": PRICE_UPDATE, "asset": symbol, "price": price, "t": time.time(), "source": "chainlink_http"})
                _record_price_update(symbol, price, "http")

                # При обновлении WETH — пересчитываем все composite цены.
                # silent=True: Option B — hf_worker обработает LST inline при WETH событии.
                if symbol == "WETH":
                    _compute_wsteth_usd("chainlink_http", silent=True)
                    _compute_reth_usd("chainlink_http", silent=True)
                    _compute_weeth_usd("chainlink_http", silent=True)
                    # FIX-WETH-LST-SYNC: пересчёт выше бампает _oracle_updated_ts LST;
                    # без синка round_seen этот путь САМ создавал ложный ws_lead
                    # (инцидент 16:07:30 2026-06-11: lead=38.6s, gate 16 блокировал
                    # LST-fires до следующего WETH-раунда). price — on-chain
                    # latestRoundData, легитимный confirmed-источник.
                    confirm_weth_derived_round_seen(price)

            except Exception as e:
                _status = _http_status_of(e)
                _cur_url = _http_urls[_http_idx]
                if _status in _HTTP_BAN_STATUSES and _cur_url not in _http_banned:
                    # 410 Gone / 402 Payment Required / 401 / 403 — эндпоинт не «икает»,
                    # его нет. Возвращаться в него ротацией = сжигать поллы впустую.
                    _http_banned.add(_cur_url)
                    print(f"[PRICE] ⛔️ HTTP {_status} от {_host_of(_cur_url)} — эндпоинт "
                          f"ЗАБАНЕН до рестарта ({len(_http_urls) - len(_http_banned)} осталось)")
                    _http_fails = 3   # ротация ниже сработает немедленно
                else:
                    print(f"[PRICE] {symbol} poll error: {e}")
                    _http_fails += 1
                if _http_fails >= 3 and len(_http_urls) > 1:
                    _http_idx = _next_url(_http_idx)
                    _http_fails = 0
                    w3, feeds = _make_w3(_http_urls[_http_idx])
                    print(f"[PRICE] HTTP switch → {_http_urls[_http_idx][:60]}")
                continue
            _http_fails = 0

        _health.heartbeat("price_worker")

        # FIX-N1: log when mode changes (WS-alive vs fallback)
        _ws_alive_now = (time.time() - _ws_last_event_ts) < _WS_ALIVE_WINDOW
        if ws_alive != _ws_alive_now:
            new_interval = _HTTP_POLL_SLOW if _ws_alive_now else _HTTP_POLL_FAST
            print(f"[PRICE] HTTP poll mode: {'WS-alive (slow)' if _ws_alive_now else 'WS-down (fast)'} → {new_interval}s")
            poll_interval = new_interval  # B1: react immediately — don't sleep 300s after WS failure
        # WARM P1 #9: chunked interruptible sleep. A flat KILL_EVENT.wait(300) would not react
        # to WS dying mid-sleep (worst-case ~300s before flipping to FAST). Sleep in short
        # chunks and break early when WS health flips, so the FAST switch happens within one
        # chunk. Still kill-responsive (KILL_EVENT.wait per chunk).
        _slept = 0.0
        while _slept < poll_interval and not KILL_EVENT.is_set():
            KILL_EVENT.wait(min(_SLEEP_CHUNK_SEC, poll_interval - _slept))
            _slept += _SLEEP_CHUNK_SEC
            if ((time.time() - _ws_last_event_ts) < _WS_ALIVE_WINDOW) != _ws_alive_now:
                break  # WS health changed → re-enter loop, recompute poll_interval


# ── On-chain ratio polling ────────────────────────────────────────────────────

def get_onchain_ratio(symbol: str) -> tuple[float, float] | None:
    """Return (ratio, timestamp) of last on-chain fetch, or None if not available."""
    return _onchain_ratios.get(symbol)


def _onchain_ratio_worker():
    """Background thread: fetch weETH/wstETH ratios directly from contracts.

    Compares with current Chainlink ratio. If diverged > 0.3% → Chainlink update
    is imminent → update price_cache (not oracle_price_cache) with on-chain value
    so that position_breakdown_worker precomputes calldata before oracle fires.

    Uses RPC_NATIVE (base.org, free, no quota) — avoids burning Alchemy CUs for background polling.
    """
    # B4: was RPC_COLD (Alchemy LAST RESORT in production = ~300k CU/day for 2 calls/15s).
    # R6 (27.09): был прибит к RPC_NATIVE (base.org) без ротации — `ONCHAIN_RATIO_FAIL … 429`
    # weETH/wstETH на каждом старте. Теперь ротирующийся spot-клиент (publicnode → Tenderly →
    # blastapi → …, services.rpc_protocol_pool.get_spot_w3); на отказе — следующий узел.
    from services.rpc_protocol_pool import get_spot_w3 as _get_spot_w3

    def _build_contracts(_w3) -> dict:
        out: dict[str, object] = {}
        for sym, (addr, _method, _dec) in _RATIO_CONTRACTS.items():
            try:
                out[sym] = _w3.eth.contract(
                    address=Web3.to_checksum_address(addr),
                    abi=_RATIO_ABI,
                )
            except Exception as e:
                print(f"[PRICE] onchain_ratio {sym} contract init error: {e}")
        return out

    contracts = _build_contracts(_get_spot_w3())

    if not contracts:
        return

    print(f"[PRICE] on-chain ratio polling started: {list(contracts.keys())} every {_ONCHAIN_RATIO_POLL_SEC}s")

    while not KILL_EVENT.is_set():
        try:
            weth_price = get_price("WETH")
            if weth_price and weth_price > 0:
                for sym, contract in contracts.items():
                    method_name = _RATIO_CONTRACTS[sym][1]
                    decimals    = _RATIO_CONTRACTS[sym][2]
                    try:
                        raw          = getattr(contract.functions, method_name)().call()
                        onchain_ratio = raw / decimals
                        if onchain_ratio <= 0:
                            continue

                        _onchain_ratios[sym] = (onchain_ratio, time.time())

                        # Compare with current Chainlink-derived ratio.
                        # P2 #20 (2026-05-30): explicit per-symbol mapping. The old binary
                        # `wstETH else weETH` silently mis-mapped any 3rd LST (e.g. adding rETH
                        # to _RATIO_CONTRACTS would have compared rETH's on-chain ratio against
                        # weETH's Chainlink ratio → bogus divergence → wrong price_cache write).
                        if sym == "wstETH":
                            cl_ratio = _wsteth_eth_ratio
                        elif sym == "weETH":
                            cl_ratio = _weeth_eth_ratio
                        elif sym == "rETH":
                            cl_ratio = _reth_eth_ratio
                        else:
                            continue  # unknown LST — never compare against a wrong ratio
                        if cl_ratio <= 0:
                            continue

                        diverge = abs(onchain_ratio - cl_ratio) / cl_ratio
                        if diverge >= _ONCHAIN_RATIO_DIVERGE_PCT:
                            # On-chain ratio has drifted from Chainlink — use on-chain value
                            # for price_cache so HF estimates are more accurate before oracle update.
                            composite_usd = onchain_ratio * weth_price
                            update_price(sym, composite_usd)
                            update_price_history(sym, composite_usd)
                            notify_update(sym)
                            publish({"type": PRICE_UPDATE, "asset": sym, "price": composite_usd, "t": time.time(), "source": "onchain_ratio"})
                            print(
                                f"[PRICE] {sym} on-chain ratio diverged {diverge*100:.3f}% from Chainlink "
                                f"(onchain={onchain_ratio:.6f} cl={cl_ratio:.6f}) "
                                f"→ price_cache=${composite_usd:,.2f} [oracle gate still holds]"
                            )
                    except Exception as _rx:
                        # FIX-RATIO-SOURCE (2026-06-11): silent pass прятал то, что вызовы
                        # ревертили ВСЕГДА (неверные адреса контрактов) — _onchain_ratios
                        # был пуст месяц, все on-chain guard'ы инертны. Логируем первый
                        # fail и каждый 40-й (раз в ~10 мин на цикле 15s).
                        _fc = _ratio_call_fails.get(sym, 0) + 1
                        _ratio_call_fails[sym] = _fc
                        if _fc == 1 or _fc % 40 == 0:
                            print(f"[PRICE] ONCHAIN_RATIO_FAIL {sym} #{_fc}: {type(_rx).__name__}: {_mask_urls(_rx)[:160]}")
                        # R6: транспортный отказ/лимит — на следующий узел. Ревёрт контракта
                        # (BadFunctionCallOutput, rETH — неверный адрес) ротацией не лечится.
                        if type(_rx).__name__ not in ("BadFunctionCallOutput", "ContractLogicError"):
                            contracts = _build_contracts(_get_spot_w3(rotate=True))
                            break
        except Exception:
            pass

        KILL_EVENT.wait(_ONCHAIN_RATIO_POLL_SEC)


# ── DEX-spot price polling (le-base, 2026-08-12) ───────────────────────────────
# USDe/cbXRP/SOL have no Chainlink feed on Base at all (Morpho-only collateral, not Aave
# reserves — see config.DEX_SPOT_PRICE_FEEDS comment for the risk tradeoff: single-block
# spot, not TWAP). This is their ONLY price source, so — unlike _onchain_ratio_worker above,
# which only nudges price_cache while Chainlink stays oracle-authoritative — this must also
# write oracle_price_cache + set_onchain_round_seen, or Gate 10-13 stays permanently blind
# for these 3 symbols even after this fix (same failure mode as the CHAINLINK_LATEST_ANSWER_ONLY
# bug this session already found: a price source that never arms the oracle gate).
_DEX_SPOT_POLL_SEC = 30

# Только liquidity(): slot0 читается сырым вызовом (_slot0_sqrt_price_x96 ниже) — его форма
# отличается у Uniswap V3 (7 значений) и Aerodrome SlipStream (6), а ABI-биндинг на одну из
# них молча ломает вторую. Держать здесь описание slot0 значит приглашать это повторить.
_UNIV3_SLOT0_ABI = [
    {"inputs": [], "name": "liquidity", "outputs": [{"name": "", "type": "uint128"}],
     "stateMutability": "view", "type": "function"},
]


_SLOT0_SELECTOR = Web3.keccak(text="slot0()")[:4]


def _slot0_sqrt_price_x96(w3, pool_addr: str) -> int:
    """sqrtPriceX96 of a concentrated-liquidity pool, WITHOUT binding to a slot0() ABI shape.

    P2 (2026-08-21): Uniswap V3's slot0 returns 7 values, Aerodrome SlipStream's returns 6
    (no feeProtocol) — decoding a SlipStream pool with the Uniswap ABI raises
    BadFunctionCallOutput on every single poll, i.e. the price for that symbol never
    arrives and the only trace is a fail counter. sqrtPriceX96 is the FIRST return word in
    both, so read the word and skip the tuple entirely."""
    raw = w3.eth.call({"to": Web3.to_checksum_address(pool_addr), "data": _SLOT0_SELECTOR})
    return int.from_bytes(bytes(raw)[:32], "big") if raw and len(raw) >= 32 else 0


def _dex_spot_price_in_quote(sqrt_price_x96: int, asset_is_token0: bool,
                             asset_decimals: int, quote_decimals: int) -> float:
    """Price of the pool's asset side expressed in QUOTE-token units (human-scaled).
    Verified 2026-08-12 against CoinGecko for the 3 USDC-quoted pools, and 2026-08-21 for the
    3 non-USDC-quoted ones added with cbADA/cbDOGE/KTA (see config.DEX_SPOT_PRICE_FEEDS)."""
    if sqrt_price_x96 <= 0:
        return 0.0
    raw = (sqrt_price_x96 / (2 ** 96)) ** 2  # token1_raw / token0_raw
    if asset_is_token0:
        # raw scaled to human units = token1(quote) per token0(asset) — already what we want.
        return raw * (10 ** (asset_decimals - quote_decimals))
    # raw scaled to human units = token1(asset) per token0(quote) = asset-per-quote; invert.
    asset_per_quote = raw * (10 ** (quote_decimals - asset_decimals))
    return (1.0 / asset_per_quote) if asset_per_quote > 0 else 0.0


def _dex_spot_price_usd(sqrt_price_x96: int, asset_is_token0: bool, asset_decimals: int,
                        quote_decimals: int, quote_symbol: str = "USDC") -> float:
    """USD price of the pool's asset side. A stablecoin quote is $1 (matches
    config.STABLECOINS); any other quote is converted through the engine's own USD price for
    it — 0.0 when that price isn't warm yet, so a half-known price never reaches the cache.

    P2 (2026-08-21): the quote used to be assumed USDC. That restricted the DEX-spot source
    to USDC-quoted pools, and for the collateral added with this change the deep pools are
    quoted in cbBTC/WETH (cbADA's USDC pool holds $950 against $163k in cbADA/cbBTC) — i.e.
    the assumption would have forced the price onto the most manipulable pool available."""
    ratio = _dex_spot_price_in_quote(sqrt_price_x96, asset_is_token0, asset_decimals, quote_decimals)
    if ratio <= 0:
        return 0.0
    if quote_symbol in config.STABLECOINS:
        return ratio
    p_quote = get_price(quote_symbol) or 0.0
    return ratio * p_quote if p_quote > 0 else 0.0


# P1 (2026-08-28): «Chainlink основной, DEX-спот фолбэк» — критерий перехода на фолбэк.
# Порог = окно свежести самого движка (MORPHO_PRICE_MAX_AGE_SEC): пока Chainlink-выборка
# младше него, гейты считают цену живой и подменять её спотом незачем; как только фид
# замолчал — спот снова единственный источник и пишет как раньше.
def _chainlink_sample_stale(sym: str) -> bool:
    max_age = float(getattr(config, "MORPHO_PRICE_MAX_AGE_SEC", 900.0) or 0.0)
    if max_age <= 0:
        return False
    try:
        from cache.price_cache import get_price_sample_age_sec, get_oracle_update_age_ms
        age = get_price_sample_age_sec(sym)
        if age is None:
            ms = get_oracle_update_age_ms(sym)
            age = (ms / 1000.0) if ms is not None else None
    except Exception:
        return True
    return age is None or age > max_age


def _dex_spot_price_worker():
    """Background thread: live Uniswap V3 spot price for symbols with no Chainlink feed.

    P1-2 (2026-08-21): RPC-эндпоинт больше не хардкодный. Раньше воркер держал один
    `RPC_NATIVE` (mainnet.base.org) без ротации и фолбэка — тот самый, что демотирован в
    rpc_protocol_pool за 429, — и это ЕДИНСТВЕННЫЙ источник цены для USDe/cbXRP/SOL: 48%
    успешных чтений по cbXRP за 9 суток. Теперь пул кандидатов с ротацией на ошибке
    (services.rpc_protocol_pool.get_spot_w3), контракты пересоздаются под новый провайдер."""
    if not DEX_SPOT_PRICE_FEEDS:
        return
    from services.rpc_protocol_pool import get_spot_w3, spot_endpoint_name

    def _bind(rotate: bool = False) -> tuple:
        w3 = get_spot_w3(rotate=rotate)
        out: dict[str, object] = {}
        for sym, cfg in DEX_SPOT_PRICE_FEEDS.items():
            try:
                out[sym] = w3.eth.contract(
                    address=Web3.to_checksum_address(cfg["pool"]), abi=_UNIV3_SLOT0_ABI,
                )
            except Exception as e:
                print(f"[PRICE] dex_spot {sym} contract init error: {e}")
        return w3, out

    w3, contracts = _bind()
    if not contracts:
        return

    print(f"[PRICE] DEX-spot polling started: {list(contracts.keys())} every "
          f"{_DEX_SPOT_POLL_SEC}s via {spot_endpoint_name()}")

    _fail_count: dict[str, int] = {}
    _cycle_fails = 0
    _demoted_logged: set = set()
    while not KILL_EVENT.is_set():
        _cycle_fails = 0
        for sym, contract in contracts.items():
            cfg = DEX_SPOT_PRICE_FEEDS[sym]
            try:
                liq = contract.functions.liquidity().call()
                if liq <= 0:
                    continue  # pool drained — don't trust a spot price with no depth behind it
                sqrt_price = _slot0_sqrt_price_x96(w3, cfg["pool"])
                price = _dex_spot_price_usd(
                    sqrt_price, cfg["asset_is_token0"], cfg["asset_decimals"],
                    cfg["quote_decimals"], cfg.get("quote_symbol", "USDC"),
                )
                if price <= 0:
                    continue
                # P1 (2026-08-28): у cbADA/cbDOGE/cbXRP/SOL появился НАСТОЯЩИЙ Chainlink-фид
                # (тот, которым оценивает рынок Morpho). Приоритет теперь у него: DEX-спот
                # для таких символов — ФОЛБЭК, а не второй писатель. Иначе поллер раз в 30с
                # затирал бы оракульную цену своей (update_oracle_price с round_id=None
                # перезаписывает всегда) и preconf-фора превращалась бы в ничто.
                # Пишем только когда Chainlink-выборка протухла (или её никогда не было).
                if sym in CHAINLINK_FEEDS and not _chainlink_sample_stale(sym):
                    if sym not in _demoted_logged:
                        _demoted_logged.add(sym)
                        print(f"[PRICE] dex_spot {sym} → фолбэк (есть Chainlink-фид, "
                              f"пишем только при протухшей выборке)")
                    _fail_count[sym] = 0
                    continue
                update_price(sym, price)
                update_oracle_price(sym, price)  # round_id=None: always-overwrite, same as composite LST
                set_onchain_round_seen(sym, confirmed_price=price)
                notify_update(sym)
                _record_price_update(sym, price, "dex_spot")
                publish({"type": PRICE_UPDATE, "asset": sym, "price": price, "t": time.time(), "source": "dex_spot"})
                _fail_count[sym] = 0
            except Exception as e:
                _cycle_fails += 1
                _fc = _fail_count.get(sym, 0) + 1
                _fail_count[sym] = _fc
                if _fc == 1 or _fc % 20 == 0:
                    print(f"[PRICE] DEX_SPOT_FAIL {sym} #{_fc} on {spot_endpoint_name()}: "
                          f"{type(e).__name__}: {e}")

        # Провайдер молчит по ВСЕМ символам — это он, а не пулы: ротируем и перепривязываем.
        if _cycle_fails >= len(contracts):
            _w3_new, _c_new = _bind(rotate=True)
            if _c_new:
                w3, contracts = _w3_new, _c_new
            print(f"[PRICE] DEX-spot → rotated endpoint, now {spot_endpoint_name()}")

        KILL_EVENT.wait(_DEX_SPOT_POLL_SEC)


# ── Entry point ───────────────────────────────────────────────────────────────

def price_worker():
    import threading

    # HTTP polling always runs in a background thread — guaranteed price delivery
    # every PRICE_POLL_INTERVAL seconds regardless of WebSocket health.
    http_thread = threading.Thread(
        target=_http_price_worker, daemon=True, name="price-http"
    )
    http_thread.start()

    # On-chain ratio polling (Improvement 1): detect weETH/wstETH ratio drift
    # before Chainlink updates, so precompute calldata is ready when oracle fires.
    threading.Thread(target=_onchain_ratio_worker, daemon=True, name="price-onchain-ratio").start()

    # DEX-spot polling (le-base, 2026-08-12): only price source for USDe/cbXRP/SOL
    # (no Chainlink feed exists for them — see config.DEX_SPOT_PRICE_FEEDS).
    threading.Thread(target=_dex_spot_price_worker, daemon=True, name="price-dex-spot").start()

    # Гейт по всему пулу, а не по одному WS_ORACLE: WS-путь работает и на резерве
    # (2026-09-04 — у Alchemy кончилась квота, стрим держит Chainstack).
    import services.ws_endpoint_pool as _wsp_gate
    if _wsp_gate.candidates():
        try:
            asyncio.run(_ws_price_worker())
        except ImportError:
            print("[PRICE] AsyncWeb3 not available — WebSocket disabled")
        except Exception as e:
            print(f"[PRICE] WebSocket failed: {e}")
    else:
        print("[PRICE] нет ни одного WSS-эндпоинта — HTTP polling only")

    http_thread.join()
