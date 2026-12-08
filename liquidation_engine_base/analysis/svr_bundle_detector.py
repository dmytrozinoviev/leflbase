"""
SVR Bundle Detector — Stage 18A.

Detects Chainlink SVR (Smart Value Recapture) bundle patterns on-chain:
  AnswerUpdated (oracle price update) + LiquidationCall in the same block.

Detection strategy: post-confirmation block scan for co-occurring oracle
update + liquidation events (no live mempool watching). This is chain-agnostic
— confirmed on Base (le-base Phase 6 research, 2026-08-11,
docs/PUBLIC_MEMPOOL_HYPOTHESIS_2026-08-11.md): OP Stack has no P2P mempool
gossip either (Bedrock 2022 anti-MEV design), so the same post-confirmation
strategy applies unchanged — only the target addresses/feeds are chain-specific.

Key insight: when a searcher wins the SVR auction, they submit a bundle containing:
  1. Chainlink oracle price update (AnswerUpdated event)
  2. Their own liquidation transaction (LiquidationCall event)
These may appear in the same tx (same_tx=True) or consecutive txs in the same block.

Usage:
  detector = SVRBundleDetector(w3)
  bundles = detector.scan_block_range(from_block, to_block, chainlink_feeds)
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from web3 import Web3

import config

logger = logging.getLogger("svr_bundle_detector")

# ── Event signatures ───────────────────────────────────────────────────────────

# AnswerUpdated(int256 current, uint256 roundId, uint256 updatedAt)
ANSWER_UPDATED_SIG = "0x" + Web3.keccak(
    text="AnswerUpdated(int256,uint256,uint256)"
).hex()

# LiquidationCall(address collateralAsset, address debtAsset, address user,
#   uint256 debtToCover, uint256 liquidatedCollateralAmount, address liquidator, bool receiveAToken)
LIQUIDATION_CALL_SIG = "0x" + Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()

# le-base Phase 6 cleanup (2026-08-11): this hardcoded Arbitrum-era address
# didn't match config.AAVE_POOL_ADDRESS (the on-chain-verified Base Aave Pool,
# see Phase 2) — now imports the live value instead of a second copy.
AAVE_POOL_ADDRESS = config.AAVE_POOL_ADDRESS


@dataclass
class SVRBundle:
    """Detected oracle + liquidation bundle in a confirmed block."""
    block_number: int
    tx_hash: str                  # hash of the liquidation tx
    oracle_feed: str              # Chainlink aggregator address that updated
    asset: str                    # Asset symbol (inferred from feed mapping)
    borrower: str                 # Liquidated borrower address
    collateral_asset: str         # Collateral token address
    debt_asset: str               # Debt token address
    new_oracle_price: float       # New oracle price (USD, 8-decimal normalized)
    timestamp: float = field(default_factory=time.time)
    same_tx: bool = False         # True if AnswerUpdated and LiquidationCall share same tx


class SVRBundleDetector:
    """
    Analyzes confirmed blocks for oracle+liquidation bundle patterns.

    Strategy:
      1. Fetch AnswerUpdated events for tracked Chainlink feeds in a block range
      2. Fetch LiquidationCall events from Aave v3 Pool in the same range
      3. Match by block (and optionally by tx hash)
      4. Emit SVRBundle for each matched pair

    Thread-safe via stateless scan design (state held in caller).
    """

    def __init__(self, w3: Web3):
        self._w3 = w3
        self._stats = {
            "blocks_scanned":      0,
            "bundles_detected":    0,
            "missed_liquidations": 0,
            "last_scan_block":     0,
        }
        self._recent_bundles: List[SVRBundle] = []
        self._max_recent = 200
        self._last_rpc_ok: bool = True   # False if last scan had RPC error (BUG-S10)

    # ── Core scan ─────────────────────────────────────────────────────────────

    def scan_block_range(
        self,
        from_block: int,
        to_block: int,
        chainlink_feeds: dict,    # symbol → feed_address (from config.CHAINLINK_FEEDS)
    ) -> List[SVRBundle]:
        """
        Scan blocks [from_block, to_block] for SVR bundle patterns.

        Returns list of detected SVRBundle objects (possibly empty).
        Sets self._last_rpc_ok=False on RPC failure so caller can skip last_block advance.
        """
        if from_block > to_block:
            return []

        # Build reverse mapping: checksummed_address → symbol
        feed_to_symbol: Dict[str, str] = {}
        for sym, addr in chainlink_feeds.items():
            if addr:
                try:
                    feed_to_symbol[Web3.to_checksum_address(addr)] = sym
                except Exception:
                    pass

        if not feed_to_symbol:
            return []

        # BUG-S2 fix: pass tracked feed addresses to oracle log fetch (not all Chainlink feeds)
        oracle_logs = self._fetch_oracle_logs(
            from_block, to_block,
            feed_addresses=list(feed_to_symbol.keys()),
        )
        liq_logs = self._fetch_liquidation_logs(from_block, to_block)

        # BUG-S10 fix: None = RPC error (vs [] = empty result) — don't advance last_block
        if oracle_logs is None or liq_logs is None:
            self._last_rpc_ok = False
            return []

        self._last_rpc_ok = True

        if not oracle_logs or not liq_logs:
            self._stats["blocks_scanned"] += to_block - from_block + 1
            self._stats["last_scan_block"] = to_block
            return []

        # Index liq logs by block and tx
        liq_by_block: Dict[int, list] = {}
        liq_by_tx:    Dict[str, list] = {}
        for log in liq_logs:
            bn = log["blockNumber"]
            tx = log["transactionHash"].hex() if hasattr(log["transactionHash"], "hex") else log["transactionHash"]
            liq_by_block.setdefault(bn, []).append(log)
            liq_by_tx.setdefault(tx, []).append(log)

        bundles: List[SVRBundle] = []

        for oracle_log in oracle_logs:
            bn         = oracle_log["blockNumber"]
            oracle_tx  = oracle_log["transactionHash"].hex() if hasattr(oracle_log["transactionHash"], "hex") else oracle_log["transactionHash"]
            oracle_addr = Web3.to_checksum_address(oracle_log["address"])
            asset_sym  = feed_to_symbol.get(oracle_addr, oracle_addr[:8])

            # BUG-S1 fix: AnswerUpdated(int256 indexed current, ...) —
            # `current` is indexed → stored in topics[1], NOT in data.
            # data contains only updatedAt (uint256 timestamp).
            try:
                topic_bytes = oracle_log["topics"][1]
                if isinstance(topic_bytes, (bytes, bytearray)):
                    answer_raw = int.from_bytes(topic_bytes, "big", signed=True)
                else:
                    answer_raw = int(topic_bytes, 16)
                new_price = answer_raw / config.chainlink_scale(oracle_addr)
            except Exception:
                new_price = 0.0

            if bn not in liq_by_block:
                continue

            for liq_log in liq_by_block[bn]:
                liq_tx  = liq_log["transactionHash"].hex() if hasattr(liq_log["transactionHash"], "hex") else liq_log["transactionHash"]
                same_tx = (liq_tx == oracle_tx)

                # BUG-S6 fix: only same_tx=True is a real SVR bundle (oracle + liq in ONE tx).
                # same_tx=False is just a coincidence (different txs in same block) — not SVR.
                if not same_tx:
                    continue

                # Parse LiquidationCall topics: [sig, collateralAsset, debtAsset, user]
                try:
                    topics           = liq_log["topics"]
                    collateral_asset = "0x" + topics[1].hex()[-40:]
                    debt_asset       = "0x" + topics[2].hex()[-40:]
                    borrower         = "0x" + topics[3].hex()[-40:]
                except Exception:
                    collateral_asset = "unknown"
                    debt_asset       = "unknown"
                    borrower         = "unknown"

                bundle = SVRBundle(
                    block_number=bn,
                    tx_hash=liq_tx,
                    oracle_feed=oracle_log["address"],
                    asset=asset_sym,
                    borrower=borrower,
                    collateral_asset=collateral_asset,
                    debt_asset=debt_asset,
                    new_oracle_price=new_price,
                    same_tx=same_tx,
                )
                bundles.append(bundle)
                logger.info(
                    "[SVR] Bundle detected: block=%d asset=%s borrower=%.10s price=%.4f",
                    bn, asset_sym, borrower, new_price,
                )

        # Update stats
        self._stats["blocks_scanned"]   += to_block - from_block + 1
        self._stats["bundles_detected"] += len(bundles)
        self._stats["last_scan_block"]   = to_block

        # Cache recent bundles (ring buffer)
        if bundles:
            self._recent_bundles.extend(bundles)
            if len(self._recent_bundles) > self._max_recent:
                self._recent_bundles = self._recent_bundles[-self._max_recent:]

        return bundles

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _fetch_oracle_logs(
        self,
        from_block: int,
        to_block: int,
        feed_addresses: Optional[List[str]] = None,
    ) -> Optional[list]:
        # Returns None on RPC error (vs [] for empty result) — BUG-S10 fix
        try:
            params: dict = {
                "fromBlock": hex(from_block),
                "toBlock":   hex(to_block),
                "topics":    [ANSWER_UPDATED_SIG],
            }
            # BUG-S2 fix: filter to only our tracked feeds (not every Chainlink feed on-chain)
            if feed_addresses:
                params["address"] = feed_addresses
            return self._w3.eth.get_logs(params)
        except Exception as e:
            logger.debug("SVR: oracle log fetch failed (%d–%d): %s", from_block, to_block, e)
            return None

    def _fetch_liquidation_logs(self, from_block: int, to_block: int) -> Optional[list]:
        # Returns None on RPC error (vs [] for empty result) — BUG-S10 fix
        try:
            return self._w3.eth.get_logs({
                "fromBlock": hex(from_block),
                "toBlock":   hex(to_block),
                "address":   AAVE_POOL_ADDRESS,
                "topics":    [LIQUIDATION_CALL_SIG],
            })
        except Exception as e:
            logger.debug("SVR: liq log fetch failed (%d–%d): %s", from_block, to_block, e)
            return None

    # ── Public accessors ──────────────────────────────────────────────────────

    def get_recent_bundles(self, limit: int = 20) -> List[SVRBundle]:
        return list(reversed(self._recent_bundles[-limit:]))

    def get_stats(self) -> dict:
        return dict(self._stats)
