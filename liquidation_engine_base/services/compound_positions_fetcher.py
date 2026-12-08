"""
Compound v3 (Comet) positions fetcher — v3 port (Phase B, 2026-06-17).

Read-side of the Compound adapter: given a list of borrower addresses, returns the
best liquidation pair per borrower in the SAME record shape the breakdown/feeder use
for Aave, plus Compound-specific extras (market, comet, per-collateral breakdown) that
the calldata builder needs.

Ported from the battle-tested v2 adapter (liquidation_engine_v2/protocols/compound_adapter.py):
the Comet markets, the HF-equivalent model, the corrected multi-collateral liq_price
formula, the bad-debt / dust / missing-price guards, and the on-chain isLiquidatable()
verification (cold-pool collateral reads can be stale → false HF<1). Constants
(_LIQUIDATE_COLLATERAL_FACTORS, storeFrontPriceFactor) were verified on-chain 2026-04-16.

Compound v3 model (differs from Aave):
  - single base (debt) asset per Comet market; multiple collateral assets
  - no native HF; Comet exposes isLiquidatable(account) → bool (Chainlink-priced)
  - hf_equiv = Σ_i(coll_i × price_i × liquidateCollateralFactor_i) / (borrow × basePrice)

Interface mirrors AavePositionsFetcher so the adapter can expose make_fetcher(w3):
  fetch_user_positions(addr)                 -> list (0 or 1 record)
  fetch_multi_user_positions(addrs, batch)   -> {checksum_addr: [record]}
Both raise on the primary aggregate3 RPC failure so the caller can rotate providers.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from eth_abi import decode
from web3 import Web3

import config
from cache.price_cache import get_price
from cache import comet_price_cache as _cpx
from services.calldata_codec import (
    make_call_encoder, encode_aggregate3, decode_aggregate3,
)

# Precomputed Comet calldata encoders (selector keccak once, not per sub-call) —
# replaces comet.functions.X(args)._encode_transaction_data() in the batch loops.
# Byte-identical output; eliminates the web3 ABI machinery that dominated GIL CPU.
_ENC_BORROW_BALANCE = make_call_encoder("borrowBalanceOf(address)")
_ENC_COLLATERAL_BAL = make_call_encoder("collateralBalanceOf(address,address)")
_ENC_GET_PRICE      = make_call_encoder("getPrice(address)")
_ENC_IS_LIQUIDATABLE = make_call_encoder("isLiquidatable(address)")

# Multicall3 gas cap for read batches (kept from the web3 call path).
_AGG3_CALL_OPTS = {"gas": 50_000_000}
# Variant A: Compound uses an ISOLATED cold pool (separate 3 req/s budget) so its census
# sweeps never starve the Aave cold pool. API-compatible with rpc_cold_pool.
from services.rpc_protocol_pool import (
    acquire_protocol_slot as acquire_cold_slot,
    on_protocol_429 as on_cold_429,
)


# ── Comet market definitions (Base, verified on-chain 2026-08-05) ──────────────────
# comet_address confirmed via deployments/base/{usdc,weth}/roots.json (compound-finance/comet)
# + cross-checked live: Comet.baseToken() matches, numAssets()/getAssetInfo() enumerated below.
# collateral_assets is the FULL live asset list per market (numAssets()==5 for USDC market,
# ==8 for WETH market) — not carried over from Arbitrum, which had a different, smaller set
# (no LRTs). wrsETH (WETH market, asset index 5) has borrowCollateralFactor=0 and supplyCap=0
# on-chain (sunset by governance) — kept in the list since existing holders can still be
# liquidated via isLiquidatable/liquidateCollateralFactor, just can't supply more.
COMPOUND_MARKETS: Dict[str, Dict[str, Any]] = {
    "USDC": {
        "comet_address": "0xb125E6687d4313864e53df431d5425969c15Eb2F",
        "base_asset":    "USDC",
        "base_decimals": 6,
        "collateral_assets": ["cbETH", "WETH", "wstETH", "cbBTC", "tBTC"],
        # conservative market-wide fallback = min per-asset discount, derived from Comet's
        # actual pricing formula (Comet.quoteCollateral / CometWithExtendedAssetList.sol):
        #   discount = storeFrontPriceFactor * (1 - liquidationFactor)
        # storeFrontPriceFactor=0.60 (read live 2026-08-05); per-asset liquidationFactor
        # 0.90-0.95 → discount range 3-6%, min (WETH/cbBTC, liquidationFactor=0.95) = 3%.
        "liquidation_factor": 0.03,
    },
    "WETH": {
        "comet_address": "0x46e6b214b524310239732D51387075E0e70970bf",
        "base_asset":    "WETH",
        "base_decimals": 18,
        "collateral_assets": ["cbETH", "ezETH", "wstETH", "USDC", "weETH", "wrsETH", "cbBTC", "wsuperOETHb"],
        # storeFrontPriceFactor=0.70 (read live 2026-08-05); per-asset liquidationFactor
        # 0.95-0.975 → discount range 1.75-3.5%, min (cbETH/wstETH, liquidationFactor=0.975)
        # = 1.75%.
        "liquidation_factor": 0.0175,
    },
}

# Token addresses on Base (collateral + base), verified via symbol()/decimals() on-chain 2026-08-05.
COLLATERAL_ADDRESSES: Dict[str, str] = {
    "WETH":        "0x4200000000000000000000000000000000000006",
    "USDC":        "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
    "cbETH":       "0x2Ae3F1Ec7F1F5012CFEab0185bfc7aa3cf0DEc22",
    "wstETH":      "0xc1CBa3fCea344f92D9239c08C0568f6F2F0ee452",
    "cbBTC":       "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf",
    "tBTC":        "0x236aa50979D5f3De3Bd1Eeb40E81137F22ab794b",
    "ezETH":       "0x2416092f143378750bb29b79eD961ab195CcEea5",
    "weETH":       "0x04C0599Ae5A44757c0af6F9eC3b93da8976c150A",
    "wrsETH":      "0xEDfa23602D0EC14714057867A78d01e94176BEA0",
    "wsuperOETHb": "0x7FcD174E80f264448ebeE8c88a7C4476AAF58Ea6",
}

# Liquidate collateral factors — IComet.getAssetInfoByAddress(asset).liquidateCollateralFactor/1e18
# Verified on-chain 2026-08-05 (getAssetInfo(uint8) enumerated per market on mainnet.base.org).
# FALLBACK ONLY: the live LCF is read on-chain per market in _ensure_price_feeds
# (info[5]/1e18, same call that discovers the price feed → zero extra RPC) and cached in
# _ONCHAIN_LCF. _batch_compute_hf prefers the on-chain value; this config map is the cold-start
# fallback (used until the first getAssetInfoByAddress succeeds). Governance can retune LCF, so
# the live read keeps HF aligned with Comet.isLiquidatable without a code change.
# NOTE: unlike Arbitrum, several symbols (cbETH, wstETH, cbBTC) are collateral in BOTH Base
# markets with DIFFERENT liquidateCollateralFactor per market (this flat dict is keyed by
# symbol only, not market) — the value below is the more conservative (lower) of the two,
# consistent with this being a cold-start-only fallback:
#   cbETH:  0.85 (USDC mkt) / 0.93 (WETH mkt) → 0.85
#   wstETH: 0.85 (USDC mkt) / 0.93 (WETH mkt) → 0.85
#   cbBTC:  0.85 (USDC mkt) / 0.85 (WETH mkt) → 0.85 (same)
_LIQUIDATE_COLLATERAL_FACTORS: Dict[str, float] = {
    "WETH":        0.900,   # USDC market only
    "cbETH":       0.850,
    "wstETH":      0.850,
    "cbBTC":       0.850,
    "tBTC":        0.850,   # USDC market only
    "USDC":        0.850,   # WETH market only
    "ezETH":       0.930,   # WETH market only
    "weETH":       0.930,   # WETH market only
    "wrsETH":      0.930,   # WETH market only (sunset: borrowCF=0, supplyCap=0)
    "wsuperOETHb": 0.900,   # WETH market only
}

# On-chain liquidateCollateralFactor, discovered with the price feeds (zero extra RPC) and
# shared across fetcher instances. {market_name: {symbol: lcf_float}}.
_ONCHAIN_LCF: Dict[str, Dict[str, float]] = {}

# storeFrontPriceFactor — governance-set; read on-chain per market, 0.5 conservative default.
_DEFAULT_STORE_FRONT_PRICE_FACTOR: float = 0.5

# B9-FIX: Comet price-feed addresses, discovered once and shared across fetcher instances
# (fetchers are recreated on RPC errors). {market_name: {symbol_or_"__base__": feed_addr}}.
_PRICE_FEEDS: Dict[str, Dict[str, str]] = {}
_BASE_FEED_KEY = "__base__"

# Non-18 collateral decimals (verified via decimals() on-chain 2026-08-05).
_COLL_DECIMALS: Dict[str, int] = {"cbBTC": 8, "USDC": 6}

# Borrowers per aggregate3 (50 addr × ~7 sub-calls = ~350 calls/batch — tested OK on Base RPC pool).
_HF_ADDR_PER_BATCH = 50
# isLiquidatable verification batch.
_LIQ_VERIFY_BATCH = 50

# ── ABIs ──────────────────────────────────────────────────────────────────────────
COMET_ABI = [
    {"inputs": [{"name": "account", "type": "address"}], "name": "isLiquidatable",
     "outputs": [{"name": "", "type": "bool"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}], "name": "borrowBalanceOf",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}, {"name": "asset", "type": "address"}],
     "name": "collateralBalanceOf", "outputs": [{"name": "", "type": "uint128"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "storeFrontPriceFactor", "outputs": [{"name": "", "type": "uint64"}],
     "stateMutability": "view", "type": "function"},
    # B9-FIX: Comet's OWN price feeds (what isLiquidatable actually prices against).
    {"inputs": [{"name": "asset", "type": "address"}], "name": "getAssetInfoByAddress",
     "outputs": [{"components": [
        {"name": "offset", "type": "uint8"}, {"name": "asset", "type": "address"},
        {"name": "priceFeed", "type": "address"}, {"name": "scale", "type": "uint64"},
        {"name": "borrowCollateralFactor", "type": "uint64"},
        {"name": "liquidateCollateralFactor", "type": "uint64"},
        {"name": "liquidationFactor", "type": "uint64"},
        {"name": "supplyCap", "type": "uint128"}], "name": "", "type": "tuple"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "baseTokenPriceFeed", "outputs": [{"name": "", "type": "address"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [{"name": "priceFeed", "type": "address"}], "name": "getPrice",
     "outputs": [{"name": "", "type": "uint256"}], "stateMutability": "view", "type": "function"},
]

# Comet.getPrice() returns USD scaled to 1e8 (Chainlink price scale).
_COMET_PRICE_SCALE = 1e8


def _comet_or_engine_price(sym: str) -> float:
    """The USD price Comet.isLiquidatable actually prices `sym` against: Comet's OWN getPrice
    feed, sampled into comet_price_cache at the top of every scan loop (<1s skew). Falls back to
    the engine price only when the Comet sample is missing/stale (cold start) so the scanner is
    never blinded. Shared by _batch_compute_hf (HF) and _build_records (tokens / liq_price)."""
    cp = _cpx.get_comet_price(sym)
    if cp and cp > 0:
        return cp
    return get_price(sym) or 0.0

MULTICALL3_ABI = [
    {"inputs": [{"components": [
        {"name": "target", "type": "address"},
        {"name": "allowFailure", "type": "bool"},
        {"name": "callData", "type": "bytes"}],
        "name": "calls", "type": "tuple[]"}],
     "name": "aggregate3",
     "outputs": [{"components": [
        {"name": "success", "type": "bool"},
        {"name": "returnData", "type": "bytes"}],
        "name": "", "type": "tuple[]"}],
     "stateMutability": "view", "type": "function"}]


def market_for_base(base_symbol: str) -> Optional[str]:
    """Market name ("USDC"/"WETH") whose base asset == base_symbol."""
    for name, m in COMPOUND_MARKETS.items():
        if m["base_asset"] == base_symbol:
            return name
    return None


_STABLE_BASES = {"USDC", "USDT", "DAI"}

# Collateral symbols across all Comet markets — assets whose price moves a Compound HF.
COMPOUND_RELEVANT_ASSETS: set = set(COLLATERAL_ADDRESSES) | {m["base_asset"] for m in COMPOUND_MARKETS.values()}


def compute_live_hf(record: dict, price_fn) -> Optional[float]:
    """Recompute the Comet HF-equivalent IN MEMORY with fresh prices (no RPC):
        hf = Σ_i(coll_tokens_i × price_i × LCF_i) / (base_debt_tokens × base_price)
    `price_fn(symbol) -> float|None` supplies the price (get_oracle_price for the
    authoritative gate, get_price for the fast CEX wake). Returns None if any required
    price is unavailable (cannot judge → caller skips), inf if no debt.

    Mirrors the Aave hot-path HF (price / liq_price) but in Comet's LCF-weighted,
    multi-collateral form so a move in ANY collateral is reflected immediately."""
    base = record.get("debt_symbol", "")
    base_price = price_fn(base)
    if base in _STABLE_BASES and (not base_price or base_price <= 0):
        base_price = 1.0
    if not base_price or base_price <= 0:
        return None
    borrow_usd = float(record.get("base_debt_tokens", 0.0) or 0.0) * base_price
    if borrow_usd <= 0:
        return float("inf")
    coll_lcf = 0.0
    for sym, info in (record.get("colls_breakdown") or {}).items():
        p = price_fn(sym)
        if not p or p <= 0:
            return None
        tokens = info["balance_raw"] / (10 ** info["decimals"])
        coll_lcf += tokens * p * info["lcf"]
    return coll_lcf / borrow_usd


class CompoundPositionsFetcher:
    """Comet read-side bound to a caller-supplied Web3 (breakdown/feeder owns RPC rotation).

    Mirrors AavePositionsFetcher: raises on the primary aggregate3 failure so the caller
    can rotate the provider; isLiquidatable() verification is best-effort (fail-open).
    """

    def __init__(self, w3: Web3, skip_throttle: bool = False):
        self.w3 = w3
        self.skip_throttle = skip_throttle
        self.multicall = w3.eth.contract(
            address=Web3.to_checksum_address(config.MULTICALL_ADDRESS),
            abi=MULTICALL3_ABI,
        )
        self._comets: Dict[str, Any] = {}
        for name, m in COMPOUND_MARKETS.items():
            self._comets[name] = w3.eth.contract(
                address=Web3.to_checksum_address(m["comet_address"]), abi=COMET_ABI,
            )
        # storeFrontPriceFactor is governance-set; read once (best-effort, cached on market dict).
        self._read_store_front_factors()

    # ── setup ─────────────────────────────────────────────────────────────────────
    def _read_store_front_factors(self) -> None:
        for name, m in COMPOUND_MARKETS.items():
            if "store_front_price_factor" in m:
                continue
            try:
                if not self.skip_throttle:
                    acquire_cold_slot()
                sfp = self._comets[name].functions.storeFrontPriceFactor().call()
                m["store_front_price_factor"] = sfp / 1e18
            except Exception:
                m.setdefault("store_front_price_factor", _DEFAULT_STORE_FRONT_PRICE_FACTOR)

    # ── B9-FIX: Comet price-feed discovery + sampling ────────────────────────────────
    def _ensure_price_feeds(self, market_name: str) -> Dict[str, str]:
        """Discover (once, cached) Comet's priceFeed address per collateral + base for a
        market via getAssetInfoByAddress / baseTokenPriceFeed. Best-effort; returns whatever
        resolved (possibly partial). These are the EXACT feeds isLiquidatable prices against."""
        cached = _PRICE_FEEDS.get(market_name)
        if cached is not None:
            return cached
        comet = self._comets.get(market_name)
        market = COMPOUND_MARKETS.get(market_name)
        feeds: Dict[str, str] = {}
        lcfs: Dict[str, float] = {}
        if comet is not None and market is not None:
            try:
                if not self.skip_throttle:
                    acquire_cold_slot()
                feeds[_BASE_FEED_KEY] = comet.functions.baseTokenPriceFeed().call()
            except Exception:
                pass
            for sym in market["collateral_assets"]:
                coll_addr = COLLATERAL_ADDRESSES.get(sym)
                if not coll_addr:
                    continue
                try:
                    if not self.skip_throttle:
                        acquire_cold_slot()
                    info = comet.functions.getAssetInfoByAddress(
                        Web3.to_checksum_address(coll_addr)
                    ).call()
                    feeds[sym] = info[2]  # AssetInfo.priceFeed
                    # AssetInfo.liquidateCollateralFactor (index 5, 1e18-scaled) — the EXACT LCF
                    # Comet.isLiquidatable weights this collateral by. Cached free with the feed.
                    if info[5]:
                        lcfs[sym] = info[5] / 1e18
                except Exception:
                    continue
        # Cache only once we have at least the base feed (avoid pinning an empty result on a
        # transient RPC blip — retried next cycle). LCFs ride along on the same success.
        if _BASE_FEED_KEY in feeds:
            _PRICE_FEEDS[market_name] = feeds
            if lcfs:
                _ONCHAIN_LCF[market_name] = lcfs
        return feeds

    def read_comet_prices(self, market_name: str) -> Dict[str, float]:
        """Sample Comet's OWN feed price (USD) for base + each collateral via one aggregate3
        of Comet.getPrice(priceFeed). {symbol: usd, base_symbol: usd}. Best-effort: {} on
        failure. Cheap (one multicall/cycle) — fed into cache.comet_price_cache by the worker."""
        comet = self._comets.get(market_name)
        market = COMPOUND_MARKETS.get(market_name)
        if comet is None or market is None:
            return {}
        feeds = self._ensure_price_feeds(market_name)
        if not feeds:
            return {}
        sym_by_feed: list = []   # (symbol, feed_addr)
        calls: list = []
        for key, feed in feeds.items():
            sym = market["base_asset"] if key == _BASE_FEED_KEY else key
            calls.append({"target": comet.address, "allowFailure": True,
                          "callData": _ENC_GET_PRICE(feed)})
            sym_by_feed.append(sym)
        if not calls:
            return {}
        try:
            self._slot()
            _raw = self.w3.eth.call({"to": self.multicall.address,
                                     "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
            mc = decode_aggregate3(_raw)
        except Exception as e:
            on_cold_429(e, self.w3)
            return {}
        out: Dict[str, float] = {}
        for sym, (success, returndata) in zip(sym_by_feed, mc):
            if not success or len(returndata) < 32:
                continue
            try:
                (raw,) = decode(["uint256"], returndata)
                if raw > 0:
                    out[sym] = raw / _COMET_PRICE_SCALE
            except Exception:
                pass
        return out

    def is_liquidatable_now(self, borrower: str, market_name: str) -> Optional[bool]:
        """Single authoritative on-chain Comet.isLiquidatable(borrower). True/False, or None
        on RPC error (caller fails closed — skip the fire). Used by the gate as the per-fire
        backstop so a model/feed mismatch can never produce a NotLiquidatable() revert."""
        comet = self._comets.get(market_name)
        if comet is None:
            return None
        try:
            self._slot()
            return bool(comet.functions.isLiquidatable(
                Web3.to_checksum_address(borrower)
            ).call())
        except Exception as e:
            on_cold_429(e, self.w3)
            return None

    def _slot(self) -> None:
        if not self.skip_throttle:
            acquire_cold_slot()

    # ── HF batch ────────────────────────────────────────────────────────────────────
    def _batch_compute_hf(self, addresses: List[str], market_name: str) -> Dict[str, tuple]:
        """One aggregate3 per 50 borrowers: borrowBalanceOf + collateralBalanceOf×M.

        Returns {addr: (hf_equiv, borrow_usd, dominant_coll, colls_breakdown, has_missing_price)}.
        Raises on aggregate3 RPC failure (after on_cold_429 signalling) so the caller rotates.
        """
        comet = self._comets.get(market_name)
        market = COMPOUND_MARKETS.get(market_name)
        if comet is None or market is None:
            return {}

        collateral_assets = market["collateral_assets"]
        base_asset = market["base_asset"]
        base_decimals = market["base_decimals"]
        results: Dict[str, tuple] = {}

        # ── Comet-basis pricing + on-chain LCF (2026-06-22) ──────────────────────────
        # Price/weight exactly like Comet.isLiquidatable: its OWN getPrice feed (sampled into
        # comet_price_cache at the top of each scan loop, <1s skew) and the on-chain
        # liquidateCollateralFactor (cached in _ensure_price_feeds, zero extra RPC). Falls back
        # to the engine price / config LCF only when the Comet sample is missing (cold start) so
        # the scanner never blinds. This aligns the scan/refresh HF (tiering, onchain_hf sweeper
        # trigger, liq_price) with the gate's authoritative confirm → shrinks the ~80bps model
        # gap that caused the 0xddeb79ba NotLiquidatable false fire.
        self._ensure_price_feeds(market_name)   # no-op once cached; loads _ONCHAIN_LCF
        _lcf_oc = _ONCHAIN_LCF.get(market_name, {})
        base_price = _comet_or_engine_price(base_asset) or 1.0

        for i in range(0, len(addresses), _HF_ADDR_PER_BATCH):
            batch = addresses[i:i + _HF_ADDR_PER_BATCH]
            calls: list = []
            call_index: list = []  # (addr, "borrow" | sym)
            for addr in batch:
                try:
                    cs = Web3.to_checksum_address(addr)
                except Exception:
                    continue
                comet_addr = comet.address
                calls.append({"target": comet_addr, "allowFailure": True,
                              "callData": _ENC_BORROW_BALANCE(cs)})
                call_index.append((addr, "borrow"))
                # coll_addr (static config token addresses) passed raw — eth_abi
                # accepts lowercase, no per-call to_checksum_address. cs already checksummed.
                for sym in collateral_assets:
                    coll_addr = COLLATERAL_ADDRESSES.get(sym)
                    if not coll_addr:
                        continue
                    calls.append({"target": comet_addr, "allowFailure": True,
                                  "callData": _ENC_COLLATERAL_BAL(cs, coll_addr)})
                    call_index.append((addr, sym))
            if not calls:
                continue

            try:
                self._slot()
                _raw = self.w3.eth.call({"to": self.multicall.address,
                                         "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
                mc_results = decode_aggregate3(_raw)
            except Exception as e:
                on_cold_429(e, self.w3)
                raise

            borrow_raw: Dict[str, int] = {}
            coll_raw: Dict[str, Dict[str, int]] = {}
            for (addr, kind), (success, returndata) in zip(call_index, mc_results):
                if not success or len(returndata) < 32:
                    continue
                try:
                    if kind == "borrow":
                        (val,) = decode(["uint256"], returndata)
                        borrow_raw[addr] = val
                    else:
                        (val,) = decode(["uint128"], returndata)
                        coll_raw.setdefault(addr, {})[kind] = val
                except Exception:
                    pass

            fallback_coll = collateral_assets[0] if collateral_assets else "WETH"
            for addr in batch:
                borrow = borrow_raw.get(addr, 0)
                if borrow == 0:
                    results[addr] = (999.0, 0.0, fallback_coll, {}, False)
                    continue
                borrow_usd_val = (borrow / (10 ** base_decimals)) * base_price
                coll_map = coll_raw.get(addr, {})
                if not coll_map:
                    results[addr] = (999.0, 0.0, fallback_coll, {}, False)
                    continue
                collateral_usd = 0.0
                has_any_coll = False
                has_missing_price = False
                dominant_coll = fallback_coll
                dominant_coll_usd = 0.0
                colls_breakdown: Dict[str, Dict[str, Any]] = {}
                for sym, raw in coll_map.items():
                    if raw == 0:
                        continue
                    has_any_coll = True
                    coll_price = _comet_or_engine_price(sym)
                    if coll_price == 0:
                        has_missing_price = True
                        continue
                    dec = _COLL_DECIMALS.get(sym, 18)
                    raw_usd = (raw / (10 ** dec)) * coll_price
                    lcf = _lcf_oc.get(sym, _LIQUIDATE_COLLATERAL_FACTORS.get(sym, 0.80))
                    if raw_usd > dominant_coll_usd:
                        dominant_coll_usd = raw_usd
                        dominant_coll = sym
                    collateral_usd += raw_usd * lcf
                    colls_breakdown[sym] = {
                        "balance_raw": raw, "value_usd": raw_usd, "lcf": lcf, "decimals": dec,
                    }
                if not has_any_coll:
                    results[addr] = (999.0, 0.0, fallback_coll, {}, False)
                elif borrow_usd_val <= 0:
                    results[addr] = (999.0, 0.0, fallback_coll, {}, False)
                else:
                    results[addr] = (
                        collateral_usd / borrow_usd_val, borrow_usd_val,
                        dominant_coll, colls_breakdown, has_missing_price,
                    )
        return results

    def _batch_is_liquidatable(self, addresses: List[str], market_name: str) -> Dict[str, bool]:
        """Authoritative on-chain isLiquidatable() (Comet uses Chainlink). Best-effort:
        on RPC failure returns {} → caller fails open. Never raises."""
        comet = self._comets.get(market_name)
        if comet is None:
            return {}
        out: Dict[str, bool] = {}
        for i in range(0, len(addresses), _LIQ_VERIFY_BATCH):
            batch = addresses[i:i + _LIQ_VERIFY_BATCH]
            calls = []
            valid = []
            for addr in batch:
                try:
                    cs = Web3.to_checksum_address(addr)
                except Exception:
                    continue
                calls.append({"target": comet.address, "allowFailure": True,
                              "callData": _ENC_IS_LIQUIDATABLE(cs)})
                valid.append(addr)
            if not calls:
                continue
            try:
                self._slot()
                _raw = self.w3.eth.call({"to": self.multicall.address,
                                         "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
                mc = decode_aggregate3(_raw)
            except Exception as e:
                on_cold_429(e, self.w3)
                continue
            for addr, (success, returndata) in zip(valid, mc):
                if not success or len(returndata) < 32:
                    continue
                try:
                    (is_liq,) = decode(["bool"], returndata)
                    out[addr] = is_liq
                except Exception:
                    out[addr] = False
        return out

    def active_borrowers(self, addresses: List[str]) -> set:
        """Subset of `addresses` with borrowBalanceOf>0 in ANY Comet market. Used by
        discovery to cull suppliers (Withdraw is emitted by both borrowers and lenders).
        Best-effort: on RPC failure that batch is skipped (never raises)."""
        out: set = set()
        for market_name in COMPOUND_MARKETS:
            comet = self._comets.get(market_name)
            if comet is None:
                continue
            for i in range(0, len(addresses), _HF_ADDR_PER_BATCH):
                batch = addresses[i:i + _HF_ADDR_PER_BATCH]
                calls, valid = [], []
                for addr in batch:
                    try:
                        cs = Web3.to_checksum_address(addr)
                    except Exception:
                        continue
                    calls.append({"target": comet.address, "allowFailure": True,
                                  "callData": _ENC_BORROW_BALANCE(cs)})
                    valid.append(addr)
                if not calls:
                    continue
                try:
                    self._slot()
                    _raw = self.w3.eth.call({"to": self.multicall.address,
                                             "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
                    mc = decode_aggregate3(_raw)
                except Exception as e:
                    on_cold_429(e, self.w3)
                    continue
                for addr, (success, returndata) in zip(valid, mc):
                    if not success or len(returndata) < 32:
                        continue
                    try:
                        (raw,) = decode(["uint256"], returndata)
                        if raw > 0:
                            out.add(addr)
                    except Exception:
                        pass
        return out

    # ── record assembly ──────────────────────────────────────────────────────────────
    @staticmethod
    def _liq_price(borrow_usd: float, hf_equiv: float, dominant_coll: str,
                   colls_breakdown: Dict[str, Dict[str, Any]]) -> float:
        """Corrected multi-collateral liq_price: isolate dominant coll's required value
        given the OTHER collaterals stay put (naïve coll_price/hf fires too early)."""
        dom = colls_breakdown.get(dominant_coll)
        liq_price = 0.0
        if dom is not None and dom.get("balance_raw", 0) > 0:
            dom_tokens = dom["balance_raw"] / (10 ** dom["decimals"])
            dom_lcf = dom["lcf"]
            others_lcf_value = sum(
                info["value_usd"] * info["lcf"]
                for sym, info in colls_breakdown.items() if sym != dominant_coll
            )
            if dom_tokens > 0 and dom_lcf > 0:
                required_dom_value = max(0.0, borrow_usd - others_lcf_value) / dom_lcf
                liq_price = required_dom_value / dom_tokens
        if liq_price <= 0:
            cp = _comet_or_engine_price(dominant_coll)
            liq_price = (cp / hf_equiv) if (hf_equiv > 0 and cp > 0) else 0.0
        return liq_price

    def _build_records(self, hf_map: Dict[str, tuple], market_name: str,
                       at_risk_hf: float, min_debt_usd: float,
                       verify_liquidatable: bool) -> Dict[str, list]:
        """Turn an HF map into per-address records, applying the v2 guards:
        bad-debt (no collateral), dust bad-debt, missing-price false-liq, and
        on-chain isLiquidatable() verification for HF<1 candidates."""
        market = COMPOUND_MARKETS[market_name]
        base_asset = market["base_asset"]
        base_addr = COLLATERAL_ADDRESSES.get(base_asset, "")

        # BUG-C33: verify HF<1 candidates on-chain (cold pool colls can be stale).
        verified_liq: set = set()
        if verify_liquidatable:
            cand = [a for a, r in hf_map.items() if r[0] < 1.0]
            if cand:
                onchain = self._batch_is_liquidatable(cand, market_name)
                # FAIL-CLOSED (2026-06-17): publish a liquidatable record ONLY for addresses
                # the on-chain isLiquidatable() positively confirmed. On RPC failure / missing
                # result → NOT published (re-checked next cycle). Was fail-open (set(cand)) —
                # an amplifier of the cold-start false-HF fire burst (a cold get_price made
                # healthy positions look HF≪1, and a cold-pool RPC blip published them blindly).
                verified_liq = {a for a, ok in (onchain or {}).items() if ok}

        out: Dict[str, list] = {}
        for addr, (hf_equiv, borrow_usd, dominant_coll, colls_breakdown, has_missing_price) in hf_map.items():
            is_liq = hf_equiv < 1.0
            # Healthy / no debt → no record (caller evicts).
            if borrow_usd <= 0 or hf_equiv >= at_risk_hf:
                out[addr] = []
                continue
            if borrow_usd < min_debt_usd:
                out[addr] = []
                continue
            # Missing coll price → HF understated, skip false-liq this cycle.
            if has_missing_price and is_liq:
                out[addr] = []
                continue
            # On-chain says healthy → cold-pool stale colls.
            if is_liq and verify_liquidatable and addr not in verified_liq:
                out[addr] = []
                continue
            # Bad debt: borrow>0 but no seizable collateral.
            if is_liq and not colls_breakdown:
                out[addr] = []
                continue

            liq_price = self._liq_price(borrow_usd, hf_equiv, dominant_coll, colls_breakdown)

            # Dust bad-debt: tiny dominant balance → liq_price ~1e12, fires forever.
            if is_liq:
                cp_now = _comet_or_engine_price(dominant_coll)
                if cp_now > 0 and liq_price > cp_now * 100:
                    out[addr] = []
                    continue

            coll_usd = borrow_usd / hf_equiv if hf_equiv > 0 else borrow_usd
            dom_addr = COLLATERAL_ADDRESSES.get(dominant_coll, "")
            dom_dec = colls_breakdown.get(dominant_coll, {}).get("decimals", _COLL_DECIMALS.get(dominant_coll, 18))
            coll_price = _comet_or_engine_price(dominant_coll)
            coll_tokens = (colls_breakdown.get(dominant_coll, {}).get("value_usd", 0.0) / coll_price) if coll_price > 0 else 0.0

            out[addr] = [{
                # v3-shaped (mirrors AavePositionsFetcher record keys)
                "collateral_asset":  dom_addr,
                "collateral_symbol": dominant_coll,
                "collateral_tokens": coll_tokens,
                "collateral_usd":    coll_usd,
                "debt_asset":        base_addr,
                "debt_symbol":       base_asset,
                "debt_usd":          borrow_usd,
                "total_debt_usd":    borrow_usd,
                "base_debt_tokens":  borrow_usd / (_comet_or_engine_price(base_asset) or 1.0),  # for in-memory HF recompute (Comet basis)
                "debt_token_amount": 0.0,
                "debt_price_at_breakdown": _comet_or_engine_price(base_asset) or 1.0,
                "volatile_debts":    (),
                "health_factor":     hf_equiv,
                "liq_bonus":         market["liquidation_factor"],
                "liq_price":         liq_price,
                "debt_liq_price":    0.0,
                # Compound-specific extras (calldata builder + feeder)
                "protocol":          "compound",
                "market_name":       market_name,
                "comet_address":     market["comet_address"],
                "base_decimals":     market["base_decimals"],
                "store_front_price_factor": market.get("store_front_price_factor", _DEFAULT_STORE_FRONT_PRICE_FACTOR),
                "colls_breakdown":   {s: dict(v) for s, v in colls_breakdown.items()},
                "dominant_coll_decimals": dom_dec,
            }]
        return out

    # ── public interface (mirrors AavePositionsFetcher) ───────────────────────────────
    def fetch_multi_user_positions(
        self, addresses: list, batch_size: int = 10,
        at_risk_hf: float = None, min_debt_usd: float = None,
        verify_liquidatable: bool = True,
    ) -> Dict[str, list]:
        """Scan addresses across ALL Comet markets; return the best (largest-debt) at-risk
        record per borrower. {checksum_addr: [record]} — [] when healthy / no debt / filtered.
        Raises on the primary aggregate3 failure (caller rotates RPC)."""
        if not addresses:
            return {}
        if at_risk_hf is None:
            at_risk_hf = float(getattr(config, "COMPOUND_WATCHLIST_HF_THRESHOLD", 1.30))
        if min_debt_usd is None:
            min_debt_usd = float(getattr(config, "COMPOUND_MIN_DEBT_USD", 200.0))

        best: Dict[str, list] = {}
        for market_name in COMPOUND_MARKETS:
            hf_map = self._batch_compute_hf(addresses, market_name)
            if not hf_map:
                continue
            recs = self._build_records(hf_map, market_name, at_risk_hf, min_debt_usd, verify_liquidatable)
            for addr, rec in recs.items():
                cs = Web3.to_checksum_address(addr)
                if not rec:
                    best.setdefault(cs, [])
                    continue
                # Prefer liquidatable; among same status prefer larger debt.
                cur = best.get(cs)
                if not cur:
                    best[cs] = rec
                else:
                    new_r, old_r = rec[0], cur[0]
                    new_liq = new_r["health_factor"] < 1.0
                    old_liq = old_r["health_factor"] < 1.0
                    if (new_liq and not old_liq) or (new_liq == old_liq and new_r["debt_usd"] > old_r["debt_usd"]):
                        best[cs] = rec
        return best

    def fetch_user_positions(self, address: str) -> list:
        """Single-borrower best at-risk record (0 or 1)."""
        try:
            cs = Web3.to_checksum_address(address)
        except Exception:
            return []
        return self.fetch_multi_user_positions([cs], batch_size=1).get(cs, [])
