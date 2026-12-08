"""
Morpho Blue positions fetcher — v3 port (Phase C, sprint S1 / step C4, 2026-07-20).

Read-side of the Morpho adapter: given a list of borrower addresses, returns the best
liquidation pair per borrower in the SAME record shape the Compound feeder/breakdown use,
plus Morpho-specific extras (market_id, market_params, oracle, collateral_raw, borrow_shares)
that the calldata builder (C6) and the per-market oracle gate (C7) need.

Ported from the battle-tested v2 adapter (liquidation_engine_v2/protocols/morpho_adapter.py)
+ its scanner (liquidation_engine_v2/services/morpho_borrower_scanner.py): the per-market HF
model (oracle.price() × 1e36, market() shares→assets exchange rate, position() via Multicall3),
the liq_price formula, the LIF-from-lltv approximation, and the zero-collateral / zero-borrow /
missing-oracle guards. As CODE only — there is NO runtime link to v2.

What is PRINCIPALLY different from Aave/Compound (plan §3):
  • Oracle is PER-MARKET: marketParams.oracle.price() returns the collateral price denominated
    in the loan token, scaled ×1e36 (ORACLE_PRICE_SCALE). There is NO shared Chainlink read.
  • Markets are open-ended tuples keyed by marketId = keccak(MarketParams); one collateral can
    live in several markets (WETH/USDC and WETH/USDT) → a record is intrinsically per-market,
    and market_for_pair() matches BOTH collateral AND loan token (a wrong market reverts).
  • No isLiquidatable() view → HF is recomputed from position()/market()/oracle.price().

Interface mirrors CompoundPositionsFetcher / AavePositionsFetcher so the adapter can expose
make_fetcher(w3):
  fetch_user_positions(addr)                 -> list (0 or 1 record)
  fetch_multi_user_positions(addrs, batch)   -> {checksum_addr: [record]}
Both raise on the primary aggregate3 RPC failure so the caller can rotate providers.

Market registry: the fetcher (the read model that owns market interpretation) holds the
{market_id → MarketParams} registry here. Discovery (S2, services/morpho_discovery.py) resolves
markets via idToMarketParams and calls register_markets() to populate it; the fetcher consumes
it. Unit tests / the read-only smoke register markets directly. blue-api / event-scan are the
population sources (plan §3.8/§3.9) — this module is agnostic to how the registry got filled.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from eth_abi import decode, encode as _abi_encode
from eth_utils import function_signature_to_4byte_selector
from web3 import Web3

import config
from cache.price_cache import get_price
from services.calldata_codec import (
    make_call_encoder, encode_aggregate3, decode_aggregate3,
)

# Variant A: Morpho uses the ISOLATED protocol cold pool (same 3 req/s budget mirror as
# Compound) so its census sweeps never starve the Aave cold pool. API-compatible.
from services.rpc_protocol_pool import (
    acquire_protocol_slot as acquire_cold_slot,
    on_protocol_429 as on_cold_429,
)

# ── Constants ───────────────────────────────────────────────────────────────────
# Morpho Blue oracle price scale: coll_value_loan_raw = collateral × price / SCALE.
ORACLE_PRICE_SCALE = 10 ** 36

# Multicall3 gas cap for read batches (kept from the Compound / web3 call path).
_AGG3_CALL_OPTS = {"gas": 50_000_000}

# Borrowers per aggregate3 position() batch (mirrors v2 _MORPHO_BATCH_SIZE).
_POS_ADDR_PER_BATCH = 50

# B7a: позиционные aggregate3 ТРОТТЛИНГОВОГО пути (протокольный пул) — вызовы и подвызовы.
# Считаются в обоих режимах (флаг off / on), чтобы heartbeat показывал «позиций на запрос»
# до и после упаковки (правило 7 плана сессий).
_pos_stats = {"calls": 0, "subcalls": 0}
_pos_stats_lock = threading.Lock()


def _count_pos(subcalls: int) -> None:
    with _pos_stats_lock:
        _pos_stats["calls"] += 1
        _pos_stats["subcalls"] += subcalls


def pos_rpc_stats(reset: bool = False) -> dict:
    """{"calls", "subcalls"} позиционных aggregate3 протокольного пула с прошлого reset."""
    with _pos_stats_lock:
        out = dict(_pos_stats)
        if reset:
            _pos_stats["calls"] = 0
            _pos_stats["subcalls"] = 0
    return out


def _pos_pack_enabled() -> bool:
    return bool(getattr(config, "MORPHO_POS_PACK", False))


def _pos_pack_calls() -> int:
    return max(1, int(getattr(config, "MORPHO_POS_PACK_CALLS", 400) or 400))

# Morpho liquidation-incentive cap (LIF); β for the Morpho LIF curve.
_MAX_LIF = 1.15
_LIF_BETA = 0.30

# P1-2 (2026-08-21): двигать модельный HF по КУРСУ коллатераль/лоан от ончейн-якоря вместо
# деления двух независимых USD-фидов. Флаг — чтобы можно было вернуть старую форму без
# деплоя (env), не потому что старая форма где-то лучше.
_HF_RATIO_ANCHOR = bool(getattr(config, "MORPHO_HF_RATIO_ANCHOR", True))

# ── Cached calldata encoders (selector keccak once, not per sub-call) ────────────
# position(Id,address) → (supplyShares:uint256, borrowShares:uint128, collateral:uint128)
_ENC_POSITION = make_call_encoder("position(bytes32,address)")
# market(Id) → (totalSupplyAssets, totalSupplyShares, totalBorrowAssets, totalBorrowShares,
#               lastUpdate, fee) — all uint128
_ENC_MARKET = make_call_encoder("market(bytes32)")
# IOracle.price() → uint256 (collateral price in loan token × 1e36)
_ENC_ORACLE_PRICE = make_call_encoder("price()")
_ENC_LATEST_ROUND = make_call_encoder("latestRoundData()")   # OAK3: ответ фида — как его читает оракул Morpho
_ENC_DECIMALS = make_call_encoder("decimals()")
_feed_decimals: Dict[str, int] = {}

_POSITION_OUT = ["uint256", "uint128", "uint128"]
_MARKET_OUT = ["uint128", "uint128", "uint128", "uint128", "uint128", "uint128"]

# ── Начисление процентов (readiness №9, 2026-08-14) ─────────────────────────────
# Morpho.liquidate ПЕРВЫМ делом делает _accrueInterest, а market(id) отдаёт СОХРАНЁННЫЕ
# totalBorrowAssets — то есть наш долг занижен, а HF завышен, и на границе мы скорее не
# выстрелим, чем выстрелим (направление безопасное, но конкурент, начисляющий проценты
# сам, увидит пограничную позицию ликвидируемой РАНЬШЕ нас).
#
# IRM.borrowRateView(marketParams, market) — view, поэтому уезжает в тот же Multicall3
# confirm'а: дополнительного round-trip нет. make_call_encoder здесь не годится (он режет
# сигнатуру по запятым и разваливает вложенные кортежи).
_WAD_MATH = 10 ** 18
_MARKET_PARAMS_TYPE = "(address,address,address,address,uint256)"
_MARKET_STRUCT_TYPE = "(uint128,uint128,uint128,uint128,uint128,uint128)"
_BORROW_RATE_VIEW_SELECTOR = function_signature_to_4byte_selector(
    f"borrowRateView({_MARKET_PARAMS_TYPE},{_MARKET_STRUCT_TYPE})")
_ENC_BLOCK_TIMESTAMP = make_call_encoder("getCurrentBlockTimestamp()")
# BR3 (F4): номер блока, на котором узел исполнил confirm — для проверки свежести ответа.
_ENC_BLOCK_NUMBER = make_call_encoder("getBlockNumber()")
# Верхняя граница elapsed: рынок, не тронутый дольше, — почти наверняка битый lastUpdate
# или сбой декода, а не реальная история. Начислять «за год» на таком нельзя.
_MAX_ACCRUAL_ELAPSED_SEC = 90 * 24 * 3600


def _enc_borrow_rate_view(params: dict, market: tuple) -> bytes:
    return _BORROW_RATE_VIEW_SELECTOR + _abi_encode(
        [_MARKET_PARAMS_TYPE, _MARKET_STRUCT_TYPE],
        [(Web3.to_checksum_address(params["loanToken"]),
          Web3.to_checksum_address(params["collateralToken"]),
          Web3.to_checksum_address(params["oracle"]),
          Web3.to_checksum_address(params["irm"]),
          int(params["lltv_wad"])),
         tuple(int(x) for x in market)],
    )


def accrue_borrow_assets(total_borrow_assets: int, borrow_rate_wad: int,
                         elapsed_sec: int) -> int:
    """totalBorrowAssets после _accrueInterest — целочисленная копия Morpho.

    Morpho.sol::_accrueInterest → interest = totalBorrowAssets.wMulDown(
        borrowRate.wTaylorCompounded(elapsed)), где MathLib.wTaylorCompounded =
        rate·t + (rate·t)²/2 + (rate·t)³/6 (три члена, ровно как on-chain — не exp()).
    totalBorrowShares при этом НЕ меняются, поэтому долг позиции растёт ровно на свою
    долю от interest. Комиссия протокола (market.fee) трогает только supply-сторону.
    """
    if total_borrow_assets <= 0 or borrow_rate_wad <= 0 or elapsed_sec <= 0:
        return total_borrow_assets
    elapsed_sec = min(int(elapsed_sec), _MAX_ACCRUAL_ELAPSED_SEC)
    first = int(borrow_rate_wad) * elapsed_sec
    second = first * first // (2 * _WAD_MATH)
    third = second * first // (3 * _WAD_MATH)
    interest = total_borrow_assets * (first + second + third) // _WAD_MATH
    return total_borrow_assets + interest


# ── Token address → symbol / decimals (from config whitelists) ────────────────────
_ADDR_TO_SYMBOL: Dict[str, str] = {}
_ADDR_TO_DECIMALS: Dict[str, int] = {}
_addr_lookup_lock = threading.Lock()


def _build_addr_maps() -> None:
    global _ADDR_TO_SYMBOL, _ADDR_TO_DECIMALS
    sym: Dict[str, str] = {}
    dec: Dict[str, int] = {}
    for addr, info in config.COLLATERAL_WHITELIST.items():
        cs = Web3.to_checksum_address(addr)
        sym[cs] = info["symbol"]
        dec[cs] = info.get("decimals", 18)
    for addr, info in config.DEBT_TOKENS.items():
        cs = Web3.to_checksum_address(addr)
        sym.setdefault(cs, info["symbol"])
        dec.setdefault(cs, info.get("decimals", 18))
    _ADDR_TO_SYMBOL, _ADDR_TO_DECIMALS = sym, dec


def _get_symbol(addr: str) -> Optional[str]:
    with _addr_lookup_lock:
        if not _ADDR_TO_SYMBOL:
            _build_addr_maps()
    return _ADDR_TO_SYMBOL.get(Web3.to_checksum_address(addr))


def _get_decimals(addr: str) -> int:
    with _addr_lookup_lock:
        if not _ADDR_TO_DECIMALS:
            _build_addr_maps()
    return _ADDR_TO_DECIMALS.get(Web3.to_checksum_address(addr), 18)


def anchor_price_usd(sym: str) -> float:
    """USD price in the SAME basis the live model reads (oracle cache → plain price → $1 for
    stables). The ratio-anchor cancels the bias between our USD feeds and the market oracle
    only if both ends of the ratio are sampled from the same cache — anchoring on `get_price`
    while the gate reads `get_oracle_price` would re-introduce a spread and call it movement.
    Mirrors workers.morpho_gate._engine_price_fn / workers.morpho_hf_worker._engine_price_fn."""
    if sym in config.STABLECOINS:
        return 1.0
    from cache.price_cache import get_oracle_price
    return float(get_oracle_price(sym) or get_price(sym) or 0.0)


# ── BR12 (BR0 §5.10, F13): якорь по цене, которую видит оракул рынка ─────────────
# anchor_price_usd читает oracle_price_cache, а для Dual-актива он пишется по квитанции
# transmit — на cutoff (10 с) раньше, чем цена применится в оракуле Morpho. hf_anchor же —
# HF по oracle.price() рынка, то есть по СТАРОЙ цене. Скан в этом окне сохранял пару
# (HF старого раунда, цена нового), и модель «уже учитывала» движение, которого в цепи нет:
# 07.10 02:01 0xB2D08067 под раундом cbDOGE 1664 — hf_round 1.0019 вместо 0.9938 → мимо
# выстрела ($5 711). Пока раунд актива не применён (price_cache.svr_ahead), якорь — цена из
# applied-store (пишет scheduler по фиду: baseline раунда и APPLIED). Альтернативный якорь
# кладётся в запись — выстрел печатает, что изменил бы другой выбор, в обоих состояниях флага.
_anchor_lock = threading.Lock()
_anchor_stats: Dict[str, Any] = {}


def _anchor_bump(key: str, skew: float = 0.0) -> None:
    with _anchor_lock:
        _anchor_stats[key] = _anchor_stats.get(key, 0) + 1
        if skew and abs(skew) > abs(_anchor_stats.get("max_skew", 0.0)):
            _anchor_stats["max_skew"] = skew


def anchor_prices(sym: str) -> Tuple[float, float]:
    """(якорь, альтернативный якорь); альтернатива 0.0 — выбора не было (кэш = оракулу)."""
    p_cache = anchor_price_usd(sym)
    if not sym or sym in config.STABLECOINS:
        return p_cache, 0.0
    from cache.price_cache import svr_ahead, get_applied_oracle_price
    if svr_ahead(sym, max_age_s=float(getattr(config, "MORPHO_ANCHOR_AHEAD_MAX_SEC", 120.0))) is None:
        return p_cache, 0.0
    p_app = get_applied_oracle_price(
        sym, max_age_s=float(getattr(config, "MORPHO_ANCHOR_APPLIED_MAX_AGE_SEC", 172800.0)))
    if not p_app or p_app <= 0 or p_cache <= 0:
        _anchor_bump("unknown")          # после рестарта store пуст до первого раунда актива
        return p_cache, 0.0
    _anchor_bump("ahead", p_cache / p_app - 1.0)
    if getattr(config, "MORPHO_ANCHOR_APPLIED", False):
        return p_app, p_cache
    return p_cache, p_app


def anchor_drain_line() -> Optional[str]:
    """`[MORPHO_ANCHOR]` за интервал: сколько записей заякорено в окне transmit→apply."""
    with _anchor_lock:
        s = dict(_anchor_stats)
        _anchor_stats.clear()
    if not s:
        return None
    flag = "on" if getattr(config, "MORPHO_ANCHOR_APPLIED", False) else "off"
    return (f"[MORPHO_ANCHOR] 60s ahead={s.get('ahead', 0)} unknown={s.get('unknown', 0)} "
            f"max_skew={s.get('max_skew', 0.0) * 100:+.2f}% "
            f"src={'applied' if flag == 'on' else 'cache'} flag={flag}")


def _loan_price_usd(loan_sym: str) -> float:
    """USD price of the loan token. Stables = $1.0; else engine price (0.0 if unknown)."""
    if loan_sym in config.STABLECOINS:
        return 1.0
    return get_price(loan_sym) or 0.0


def _bonus_from_lltv(lltv: float) -> float:
    """Morpho liquidation incentive factor (LIF) from lltv (plan §3.6):
        LIF = min(MAX_LIF, 1 / (β·lltv + (1−β))) ,  β=0.3, MAX_LIF=1.15
    Returned as a BONUS fraction (LIF − 1), matching Aave/Compound liq_bonus semantics.
    For lltv=0.86 → LIF≈1.0438 → bonus≈0.0438; for lltv=0.945 → LIF≈1.0168 → bonus≈0.0168.
    (The examples said 0.131/0.058 until 2026-08-14 — the FORMULA was always right, the
    numbers were not, and the whole slippage/gas budget was reasoned on the inflated ones.
    core.adapters.morpho_adapter.inv_lif_wad is the integer twin of this function.)"""
    if lltv <= 0 or lltv >= 1:
        return 0.05  # fallback
    lif = min(_MAX_LIF, 1.0 / (_LIF_BETA * lltv + (1.0 - _LIF_BETA)))
    return max(0.0, lif - 1.0)


# ── Market registry ({market_id_hex → MarketParams}) ──────────────────────────────
# market_id_hex: 64-char lowercase hex, NO 0x prefix (matches keccak(abi.encode(params))).
# params: {loanToken, collateralToken, oracle, irm, lltv_wad}  (checksum addresses, int wad).
_MARKET_PARAMS: Dict[str, dict] = {}
_market_lock = threading.Lock()


def _norm_mid(market_id) -> str:
    """Normalise a marketId (bytes / 0x-hex / hex) to 64-char lowercase hex, no prefix."""
    if isinstance(market_id, (bytes, bytearray)):
        return bytes(market_id).hex()
    s = str(market_id).lower()
    if s.startswith("0x"):
        s = s[2:]
    return s


def register_markets(markets: Dict[str, dict]) -> int:
    """Merge {market_id → params} into the shared registry (called by discovery, S2).
    Returns the count of newly-added markets. Params are normalised to checksum addrs."""
    added = 0
    with _market_lock:
        for mid, p in markets.items():
            key = _norm_mid(mid)
            if key in _MARKET_PARAMS:
                continue
            _MARKET_PARAMS[key] = {
                "loanToken":       Web3.to_checksum_address(p["loanToken"]),
                "collateralToken": Web3.to_checksum_address(p["collateralToken"]),
                "oracle":          Web3.to_checksum_address(p["oracle"]),
                "irm":             Web3.to_checksum_address(p["irm"]),
                "lltv_wad":        int(p["lltv_wad"]),
            }
            added += 1
    return added


def get_market_params() -> Dict[str, dict]:
    """Copy of the current market_id → params registry."""
    with _market_lock:
        return {mid: dict(p) for mid, p in _MARKET_PARAMS.items()}


def clear_markets() -> None:
    """Drop the registry (tests / cold restart)."""
    with _market_lock:
        _MARKET_PARAMS.clear()


def market_for_pair(collateral_symbol: str, loan_symbol: str) -> Optional[tuple]:
    """Return (market_id_hex, params) for the market matching BOTH collateral AND loan
    token symbols (plan §3.2 — a wrong market reverts), or None. When several markets share
    the same (coll, loan) pair (different oracle/irm/lltv), the highest-lltv market wins
    (most capital-efficient / most likely to be the liquidatable one). Used by the calldata
    builder (C6) and unit-tested here (market-match)."""
    best: Optional[tuple] = None
    for mid, p in get_market_params().items():
        cs = _get_symbol(p["collateralToken"])
        ls = _get_symbol(p["loanToken"])
        if cs != collateral_symbol or ls != loan_symbol:
            continue
        if best is None or p["lltv_wad"] > best[1]["lltv_wad"]:
            best = (mid, p)
    return best


# ── Pure HF / liq_price math (integer-precise, ported from v2 — unit-tested) ───────
def compute_position_metrics(
    *,
    collateral_raw: int,
    borrow_shares: int,
    total_borrow_assets: int,
    total_borrow_shares: int,
    oracle_price: int,
    lltv_wad: int,
    collateral_decimals: int,
    loan_decimals: int,
    collateral_price_usd: float,
    loan_price_usd: float,
) -> Optional[dict]:
    """Compute Morpho HF + USD sizing exactly as v2 (all integer where v2 was integer):
        borrow_raw     = borrowShares × totalBorrowAssets // totalBorrowShares   (shares→assets)
        coll_value_raw = collateral   × oracle_price       // 1e36                (in loan units)
        HF             = (coll_value_raw × lltv) / borrow_raw
        liq_price      = collateral_price_usd / HF          (same form as Aave)
    Returns None when the position is not evaluable (zero collateral, zero borrow shares,
    zero market shares, missing/zero oracle price) — the caller skips it."""
    if collateral_raw <= 0 or borrow_shares <= 0:
        return None
    if total_borrow_shares <= 0 or oracle_price <= 0:
        return None

    borrow_raw = (borrow_shares * total_borrow_assets) // total_borrow_shares
    if borrow_raw <= 0:
        return None

    coll_value_raw = (collateral_raw * oracle_price) // ORACLE_PRICE_SCALE
    lltv = lltv_wad / 1e18
    hf = (coll_value_raw * lltv) / borrow_raw

    borrow_tokens = borrow_raw / (10 ** loan_decimals)
    coll_tokens = collateral_raw / (10 ** collateral_decimals)
    debt_usd = borrow_tokens * loan_price_usd
    coll_usd = coll_tokens * collateral_price_usd
    liq_price = (collateral_price_usd / hf) if hf > 0 else collateral_price_usd

    return {
        "hf": hf,
        "liq_price": liq_price,
        "lltv": lltv,
        "borrow_raw": borrow_raw,
        "coll_value_raw": coll_value_raw,
        "borrow_tokens": borrow_tokens,
        "coll_tokens": coll_tokens,
        "debt_usd": debt_usd,
        "coll_usd": coll_usd,
    }


def compute_live_hf_morpho(record: dict, price_fn) -> Optional[float]:
    """Recompute the Morpho HF IN MEMORY with fresh USD prices (no RPC), mirroring the
    Compound compute_live_hf so the WARM hf-worker (S4) / gate (S3) can wake on a price tick.

    Two forms, in order of preference:

    (1) RATIO-ANCHORED (P1-2, 2026-08-21 — default when the record carries an anchor):
            hf ≈ hf_onchain_at_scan × (p_coll/p_loan)_now ÷ (p_coll/p_loan)_at_scan
        The market's HF is a function of ITS oracle's collateral/loan EXCHANGE RATE, not of
        two independent USD feeds. Anchoring on the on-chain HF and moving it by the RATIO
        cancels the constant bias between the two bases, whatever its size or sign.

    (2) USD-BASIS (legacy fallback, no anchor in the record):
            hf ≈ (coll_tokens × p_coll × lltv) / (borrow_tokens × p_loan)
        Exact only when the market oracle tracks the Chainlink USD prices the engine streams.
        Prod showed it isn't: on wstETH/WETH and weETH/WETH the market oracle quotes an
        exchange rate (1.2422 / 1.1019 WETH) while we divide two USD feeds — for wstETH/weETH
        on Base those are Aave price-cap adapters — so the model sat 1–3% BELOW the chain
        (0x9558B339: on-chain 1.0052 vs model 0.9766). That one-sided bias produced all 1524
        `[MORPHO_GATE]` lines of 12–21.08: every one a paid Alchemy confirm on a healthy
        position. The same bias with the opposite sign is DEAFNESS, and nothing would have
        shown it.

    Both forms use the same snapshot amounts, so an old anchor is never worse than the legacy
    form — the amounts it prices are equally old, and both are corrected by the next scan.
    The authority remains the on-chain oracle.price() confirm (plan §3.4).
    `price_fn(symbol) -> float|None` supplies the price; stables resolve to $1.
    Returns None if any required price is unavailable (cannot judge → caller skips),
    inf if there is no borrow."""
    coll_sym = record.get("collateral_symbol", "")
    loan_sym = record.get("debt_symbol", "")
    lltv = float(record.get("lltv", 0.0) or 0.0)
    coll_tokens = float(record.get("collateral_tokens", 0.0) or 0.0)
    borrow_tokens = float(record.get("base_debt_tokens", 0.0) or 0.0)
    if lltv <= 0 or coll_tokens <= 0:
        return None

    p_loan = price_fn(loan_sym)
    if loan_sym in config.STABLECOINS and (not p_loan or p_loan <= 0):
        p_loan = 1.0
    if not p_loan or p_loan <= 0:
        return None
    borrow_usd = borrow_tokens * p_loan
    if borrow_usd <= 0:
        return float("inf")

    p_coll = price_fn(coll_sym)
    if not p_coll or p_coll <= 0:
        return None

    if _HF_RATIO_ANCHOR:
        hf_anchor = float(record.get("hf_anchor", 0.0) or 0.0)
        a_coll = float(record.get("anchor_p_coll", 0.0) or 0.0)
        a_loan = float(record.get("anchor_p_loan", 0.0) or 0.0)
        if hf_anchor > 0.0 and a_coll > 0.0 and a_loan > 0.0:
            hf_usd = hf_anchor * (p_coll / p_loan) * (a_loan / a_coll)
            mult = _oracle_basis_mult(record, coll_sym, loan_sym,
                                      p_coll / a_coll, p_loan / a_loan,
                                      p_coll=p_coll, p_loan=p_loan, a_coll=a_coll, a_loan=a_loan,
                                      price_fn=price_fn)
            if mult is None:
                return hf_usd
            hf_basis = hf_anchor * mult
            _basis_shadow(hf_usd, hf_basis, record)
            return hf_basis if getattr(config, "MORPHO_HF_ORACLE_BASIS", False) else hf_usd

    return (coll_tokens * p_coll * lltv) / borrow_usd


# ── BR8 (BR0 §5.8, F8): якорный HF двигают только фиды, которые читает оракул рынка ──
# Оракул wstETH/WETH (0xaE10cbdA) и weETH/WETH (0xcE629400) читает один фид «Exchange Rate»
# (раз в ~20 ч), ETH/USD в нём нет; а отношение USD-цен движка wstETH/WETH гуляет на 0.1%
# (композит LST = ratio × oracle(WETH) отстаёт от WETH) → фантом 0x10c53e75 (HF 1.0002 →
# «0.9990», 974 отказа confirm). Фиды оракула — кэш svr_shot (173782b7, неизменяемы).
_basis_lock = threading.Lock()
_basis_stats: Dict[str, Any] = {}
_feed_syms_cache: Dict[str, Any] = {"src": None, "map": {}}
_warm_last: Dict[str, float] = {}       # оракул → когда последний раз ставили дочитку фидов


def _feed_to_syms() -> Dict[str, set]:
    """адрес фида (lower) → символы движка, чью USD-цену он даёт (CHAINLINK_FEEDS)."""
    feeds = getattr(config, "CHAINLINK_FEEDS", {}) or {}
    key = (id(feeds), len(feeds))
    if _feed_syms_cache["src"] != key:
        m: Dict[str, set] = {}
        for sym, addr in feeds.items():
            if addr:
                m.setdefault(str(addr).lower(), set()).add(sym)
        _feed_syms_cache["src"], _feed_syms_cache["map"] = key, m
    return _feed_syms_cache["map"]


_stable_feeds_cache: Dict[str, Any] = {"src": None, "map": {}}


def _stable_usd_feeds() -> Dict[str, set]:
    """OAK2 (10.11): USD-фиды стейблов, которых нет в CHAINLINK_FEEDS (движок считает стейбл = $1) — адрес → {символ}.
    USDC/USD 0x7e860098 стоит в 9 оракулах (WETH/USDC, AERO/USDC, USDC/WETH, …) → без него рынки шли legacy-якорем."""
    raw = str(getattr(config, "MORPHO_STABLE_USD_FEEDS", "") or "")
    if _stable_feeds_cache["src"] != raw:
        m: Dict[str, set] = {}
        for item in raw.split(","):
            if ":" in item:
                a, s = item.split(":", 1)
                if a.strip() and s.strip():
                    m.setdefault(a.strip().lower(), set()).add(s.strip())
        _stable_feeds_cache["src"], _stable_feeds_cache["map"] = raw, m
    return _stable_feeds_cache["map"]


def _is_rate_pair(coll_sym: str, loan_sym: str) -> bool:
    """LST против своей базы — оракул на курсе обмена, USD-цены его не двигают."""
    lst = set(getattr(config, "LST_ASSET_TO_RATIO_FEED", {}) or {}) | set(
        getattr(config, "LST_COLLATERAL_SYMBOLS", ()) or ())
    return coll_sym in lst and loan_sym == "WETH"


def _oracle_basis_mult(record: dict, coll_sym: str, loan_sym: str,
                       r_coll: float, r_loan: float, *, p_coll: float = 0.0, p_loan: float = 0.0,
                       a_coll: float = 0.0, a_loan: float = 0.0, price_fn=None) -> Optional[float]:
    """Множитель якорного HF по фидам оракула рынка или None («как было»).
    r_coll/r_loan — p_сейчас / p_якоря по ногам. Фиды неизвестны → None (и дочитать фоном,
    только при включённом флаге: off не добавляет RPC)."""
    oracle = record.get("oracle") or (record.get("market_params") or {}).get("oracle")
    if not oracle:
        return None
    try:
        from workers import svr_shot as _ss
        feeds = _ss.oracle_feeds(oracle, fetch=False)
        if feeds is None and getattr(config, "MORPHO_HF_ORACLE_BASIS", False):
            k, now = str(oracle).lower(), time.time()
            if now - _warm_last.get(k, 0.0) >= 60.0:
                _warm_last[k] = now
                _ss._warm_oracles([oracle])
    except Exception:
        return None
    if not feeds:                                   # None — не прочитаны; () — не V2
        _basis_count("unknown")
        return None
    if price_fn is not None and getattr(config, "MORPHO_ANCHOR_FEEDS", False):
        m3 = _feed_anchor_mult(record, feeds, price_fn, coll_sym, loan_sym, a_coll)
        if m3 is not None:
            return m3
    fmap = _feed_to_syms()
    smap = _stable_usd_feeds()
    e_coll = e_loan = unmapped = 0
    for f, sign in feeds:
        syms = fmap.get(f, ()) or smap.get(str(f).lower(), ())
        if coll_sym in syms:
            e_coll += sign
        elif loan_sym in syms:
            e_loan += sign
        else:
            unmapped += 1
    if unmapped == 0:
        _basis_count("feeds")
        m_oa = _oracle_anchor_mult(record, loan_sym, e_coll, e_loan, p_coll, p_loan, a_coll, a_loan)
        if m_oa is not None:
            return m_oa
        return (r_coll ** e_coll) * (r_loan ** e_loan)
    if e_coll == 0 and e_loan == 0 and _is_rate_pair(coll_sym, loan_sym):
        _basis_count("rate")
        return 1.0
    _basis_count("legacy")
    return None


# OAK (10.11): якорь по oracle.price() рынка ИЗ ТОГО ЖЕ чтения, что и hf_anchor. anchor_p_coll бралась из
# кэша/applied-store отдельно от скана (latest) — в окне transmit→apply пара разъезжалась на раунд:
# cbBTC 15024 0x749b14B3 книга 1.0000 при 1.0010 на цепи (×73,695.75/73,770.38 — цена раунда 15022) →
# пачка V6 легла пустой, $18.56. Для рынка с известными фидами (coll +1, loan −1 или стейбл без фида)
# цена оракула = p_coll/p_loan в базисе движка, поэтому HF = hf_anchor × (p_coll/p_loan)_сейчас / оракул_скана.
# Якорь движка дальше допуска от оракула (хранилище ERC4626, чужой базис) → как было.
def _oracle_anchor_mult(record: dict, loan_sym: str, e_coll: int, e_loan: int,
                        p_coll: float, p_loan: float, a_coll: float, a_loan: float) -> Optional[float]:
    ox = float(record.get("anchor_oracle_px", 0.0) or 0.0)
    if ox <= 0.0 or p_coll <= 0.0 or a_coll <= 0.0 or e_coll != 1:
        return None
    if e_loan == -1 and p_loan > 0.0 and a_loan > 0.0:
        implied_now, implied_anchor = p_coll / p_loan, a_coll / a_loan
    elif e_loan == 0 and loan_sym in config.STABLECOINS:
        implied_now, implied_anchor = p_coll, a_coll
    else:
        return None
    dev = implied_anchor / ox - 1.0
    if abs(dev) > float(getattr(config, "MORPHO_ANCHOR_ORACLE_MAX_DEV", 0.01)):
        _basis_count("oak_far")
        return None
    with _basis_lock:
        _basis_stats["oak"] = _basis_stats.get("oak", 0) + 1
        if abs(dev) >= 0.0005:
            _basis_stats["oak_skew"] = _basis_stats.get("oak_skew", 0) + 1
        if abs(dev) > abs(_basis_stats.get("oak_max", 0.0)):
            _basis_stats["oak_max"] = dev
    if not getattr(config, "MORPHO_ANCHOR_ORACLE", False):
        return None
    return implied_now / ox


# OAK3 (10.11): якорь по КАЖДОМУ фиду оракула — его ответ в том же блоке, что hf_anchor (aggregate3 скана).
# HF = hf_anchor × Π (p_движка(фид)_сейчас / ответ_фида_скана)^знак. Фид движка (CHAINLINK_FEEDS) или тот же
# агрегатор (MORPHO_FEED_ALIASES: ZEC/USD → cbZEC, HYPE/USD → cbHYPE) двигает HF; курсы LST / LBTC / EUR/USD
# (MORPHO_CONST_FEEDS) и USD-фиды стейблов (MORPHO_STABLE_USD_FEEDS) между сканами — константа. Фид без
# цены движка и не константа (XRP/USD 0xf35059fb, безымянные адаптеры) → None, дальше как было.
# Покрывает и составные оракулы (cbETH-курс × ETH/USD ÷ USDC/USD, LBTC × cbBTC), которые OAK1/2 не брали.
_alias_cache: Dict[str, Any] = {"src": None, "map": {}}
_const_cache: Dict[str, Any] = {"src": None, "set": frozenset()}


def _feed_aliases() -> Dict[str, set]:
    raw = str(getattr(config, "MORPHO_FEED_ALIASES", "") or "")
    if _alias_cache["src"] != raw:
        m: Dict[str, set] = {}
        for item in raw.split(","):
            if ":" in item:
                a, s = item.split(":", 1)
                if a.strip() and s.strip():
                    m.setdefault(a.strip().lower(), set()).add(s.strip())
        _alias_cache["src"], _alias_cache["map"] = raw, m
    return _alias_cache["map"]


def _const_feeds() -> frozenset:
    raw = str(getattr(config, "MORPHO_CONST_FEEDS", "") or "")
    if _const_cache["src"] != raw:
        _const_cache["src"] = raw
        _const_cache["set"] = frozenset(x.strip().lower() for x in raw.split(",") if x.strip())
    return _const_cache["set"]


def _feed_anchor_mult(record: dict, feeds, price_fn, coll_sym: str, loan_sym: str,
                      a_coll: float) -> Optional[float]:
    apx = record.get("anchor_feed_px") or {}
    if not apx:
        return None
    fmap, amap, smap, consts = _feed_to_syms(), _feed_aliases(), _stable_usd_feeds(), _const_feeds()
    mult, coll_dev = 1.0, None
    for f, sign in feeds:
        f = str(f).lower()
        a = float(apx.get(f, 0.0) or 0.0)
        if a <= 0.0:
            return None
        syms = fmap.get(f) or amap.get(f)
        if syms:
            sym = coll_sym if coll_sym in syms else (loan_sym if loan_sym in syms else sorted(syms)[0])
            p = price_fn(sym)
            if (not p or p <= 0) and sym in config.STABLECOINS:
                p = 1.0
            if not p or p <= 0:
                return None
            mult *= (float(p) / a) ** sign
            if sym == coll_sym and a_coll > 0.0:
                coll_dev = a_coll / a - 1.0
        elif f in smap or f in consts:
            continue
        else:
            _basis_count("oak3_unmapped")
            return None
    with _basis_lock:
        _basis_stats["oak3"] = _basis_stats.get("oak3", 0) + 1
        if coll_dev is not None:
            if abs(coll_dev) >= 0.0005:
                _basis_stats["oak3_skew"] = _basis_stats.get("oak3_skew", 0) + 1
            if abs(coll_dev) > abs(_basis_stats.get("oak3_max", 0.0)):
                _basis_stats["oak3_max"] = coll_dev
    if coll_dev is not None and abs(coll_dev) > float(getattr(config, "MORPHO_ANCHOR_FEEDS_MAX_DEV", 0.02)):
        _basis_count("oak3_far")          # цена движка не та, что у фида (композит/другой базис) → как было
        return None
    return mult


def _oracle_px_norm(oracle_price: int, coll_dec: int, loan_dec: int) -> float:
    """oracle.price() Morpho (×1e36, raw→raw) → loan-токенов за 1 токен залога."""
    if not oracle_price or oracle_price <= 0:
        return 0.0
    return oracle_price / ORACLE_PRICE_SCALE * (10 ** (coll_dec - loan_dec))


def _basis_count(k: str) -> None:
    with _basis_lock:
        _basis_stats[k] = _basis_stats.get(k, 0) + 1


def _basis_shadow(hf_usd: float, hf_basis: float, record: dict) -> None:
    """Где старая модель и модель по оракулу расходятся через 1.0 — в обоих состояниях флага."""
    if (hf_usd < 1.0) == (hf_basis < 1.0):
        return
    k = "usd_only" if hf_usd < 1.0 else "basis_only"
    mid = str(record.get("market_id", ""))[:10]
    with _basis_lock:
        _basis_stats[k] = _basis_stats.get(k, 0) + 1
        ex = _basis_stats.setdefault(k + "_mid", {})
        ex[mid] = ex.get(mid, 0) + 1


def basis_drain_line() -> Optional[str]:
    """`[MORPHO_HF_BASIS]` за прошедший интервал; None — если вызовов модели не было.
    usd_only — старая модель < 1, по оракулу ≥ 1 (фантомы, которые флаг снимет);
    basis_only — наоборот (то, что флаг добавит)."""
    with _basis_lock:
        s = dict(_basis_stats)
        _basis_stats.clear()
    if not s:
        return None
    def _top(d):
        return ",".join(f"{m}:{n}" for m, n in sorted((d or {}).items(), key=lambda x: -x[1])[:3]) or "-"
    flag = "on" if getattr(config, "MORPHO_HF_ORACLE_BASIS", False) else "off"
    return (f"[MORPHO_HF_BASIS] 60s feeds={s.get('feeds', 0)} rate={s.get('rate', 0)} "
            f"legacy={s.get('legacy', 0)} unknown={s.get('unknown', 0)} "
            f"usd_only={s.get('usd_only', 0)} [{_top(s.get('usd_only_mid'))}] "
            f"basis_only={s.get('basis_only', 0)} [{_top(s.get('basis_only_mid'))}] flag={flag} "
            f"| oak={s.get('oak', 0)} skew≥5bps={s.get('oak_skew', 0)} max={s.get('oak_max', 0.0) * 100:+.3f}% "
            f"far={s.get('oak_far', 0)} oak_flag={'on' if getattr(config, 'MORPHO_ANCHOR_ORACLE', False) else 'off'} "
            f"| oak3={s.get('oak3', 0)} skew≥5bps={s.get('oak3_skew', 0)} max={s.get('oak3_max', 0.0) * 100:+.3f}% "
            f"far={s.get('oak3_far', 0)} unmapped={s.get('oak3_unmapped', 0)} "
            f"oak3_flag={'on' if getattr(config, 'MORPHO_ANCHOR_FEEDS', False) else 'off'}")


def _market_state_readable(mstate: Optional[dict]) -> bool:
    """Прочитано ли состояние рынка настолько, чтобы судить о его позициях (P0-1).

    `_read_market_states` — best-effort: подвызов с `success=false` (реверт оракула, обрезка
    ответа по газу/размеру на публичной ноде) молча пропускается, и рынок либо отсутствует в
    state, либо присутствует наполовину. Раньше это было неотличимо от «в рынке нет долгов» —
    и заёмщики такого рынка получали `[]`, то есть эвикшен."""
    if not mstate:
        return False
    if "total_borrow_shares" not in mstate or "total_borrow_assets" not in mstate:
        return False           # market(id) не декодировался
    return int(mstate.get("oracle_price", 0) or 0) > 0   # оракул молчит → HF не посчитать


class MorphoPositionsFetcher:
    """Morpho Blue read-side bound to a caller-supplied Web3 (breakdown/feeder owns RPC
    rotation). Mirrors CompoundPositionsFetcher: raises on the primary aggregate3 failure so
    the caller can rotate the provider.

    Flow per fetch:
      1. read market state — one aggregate3 of [market(mid), oracle.price()] over the whole
         registry → {mid: (totalBorrowAssets, totalBorrowShares, oracle_price)} (best-effort
         per market; a market that fails to decode is skipped).
      2. per market — batch position(mid, borrower) via Multicall3 (50/batch), recompute HF,
         keep at-risk records. RAISES on the aggregate3 RPC failure (caller rotates).
      3. per borrower — keep the most dangerous (lowest-HF, then largest-debt) record.
    """

    def __init__(self, w3: Web3, skip_throttle: bool = False):
        self.w3 = w3
        self.skip_throttle = skip_throttle
        self.morpho_address = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
        self.multicall_address = Web3.to_checksum_address(config.MULTICALL_ADDRESS)

    def _slot(self) -> None:
        if not self.skip_throttle:
            acquire_cold_slot()

    # ── market state (best-effort, one aggregate3 for the whole registry) ────────────
    def _read_market_states(self, markets: Dict[str, dict]) -> Dict[str, dict]:
        """One aggregate3 of market(mid) + oracle.price() per market. Returns
        {mid: {"total_borrow_assets", "total_borrow_shares", "oracle_price"}} for markets
        that decoded. Best-effort: signals on_cold_429 and RAISES on the aggregate3 RPC
        failure so the caller rotates (the market state is a primary read for HF)."""
        if not markets:
            return {}
        calls: list = []
        index: list = []  # (mid, "market" | "oracle")
        for mid, p in markets.items():
            try:
                market_bytes = bytes.fromhex(mid)
            except ValueError:
                continue
            calls.append({"target": self.morpho_address, "allowFailure": True,
                          "callData": _ENC_MARKET(market_bytes)})
            index.append((mid, "market"))
            calls.append({"target": p["oracle"], "allowFailure": True,
                          "callData": _ENC_ORACLE_PRICE()})
            index.append((mid, "oracle"))
        # OAK3 (10.11): ответы фидов оракулов — в том же aggregate3, что oracle.price() (один блок → якорь HF
        # по каждому фиду без расхождения во времени). Фиды — кэш svr_shot (без RPC); неизвестен — не читаем.
        market_feeds: Dict[str, tuple] = {}
        if getattr(config, "MORPHO_ANCHOR_FEEDS", False):
            try:
                from workers import svr_shot as _ss
                uniq: Dict[str, None] = {}
                for mid, p in markets.items():
                    fs = _ss.oracle_feeds(p.get("oracle"), fetch=False)
                    if fs:
                        market_feeds[mid] = tuple(str(f).lower() for f, _ in fs)
                        for f in market_feeds[mid]:
                            uniq[f] = None
                for f in uniq:
                    calls.append({"target": Web3.to_checksum_address(f), "allowFailure": True,
                                  "callData": _ENC_LATEST_ROUND()})
                    index.append((f, "feed"))
                    if f not in _feed_decimals:
                        calls.append({"target": Web3.to_checksum_address(f), "allowFailure": True,
                                      "callData": _ENC_DECIMALS()})
                        index.append((f, "feed_dec"))
            except Exception:
                market_feeds = {}
        if not calls:
            return {}

        try:
            self._slot()
            raw = self.w3.eth.call({"to": self.multicall_address,
                                    "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
            mc = decode_aggregate3(raw)
        except Exception as e:
            on_cold_429(e, self.w3)
            raise

        state: Dict[str, dict] = {}
        feed_raw: Dict[str, int] = {}
        for (mid, kind), (success, returndata) in zip(index, mc):
            if not success or not returndata:
                continue
            try:
                if kind == "feed":
                    feed_raw[mid] = int(decode(["uint80", "int256", "uint256", "uint256", "uint80"], returndata)[1])
                    continue
                if kind == "feed_dec":
                    _feed_decimals[mid] = int(decode(["uint8"], returndata)[0])
                    continue
                if kind == "market":
                    dec = decode(_MARKET_OUT, returndata)
                    state.setdefault(mid, {})["total_borrow_assets"] = int(dec[2])
                    state.setdefault(mid, {})["total_borrow_shares"] = int(dec[3])
                    # Полный снимок Market — аргумент для IRM.borrowRateView в pre-fire
                    # confirm'е (readiness №9). Сам по себе на HF скана не влияет.
                    state.setdefault(mid, {})["market_struct"] = tuple(int(x) for x in dec)
                else:
                    (price,) = decode(["uint256"], returndata)
                    state.setdefault(mid, {})["oracle_price"] = int(price)
            except Exception:
                continue
        for mid, fs in market_feeds.items():
            if mid not in state:
                continue
            px = {}
            for f in fs:
                a, dcm = feed_raw.get(f), _feed_decimals.get(f)
                if a is None or dcm is None or a <= 0:
                    px = {}
                    break
                px[f] = a / (10 ** dcm)
            if px:
                state[mid]["feed_px"] = px
        return state

    # ── position batch (RAISES on aggregate3 failure → caller rotates) ───────────────
    def _batch_positions(self, market_id_hex: str, addresses: List[str]) -> tuple:
        """Batch position(mid, borrower) via Multicall3, 50 addr/aggregate3.
        Returns ({checksum_addr: {supplyShares, borrowShares, collateral}}, unread_set), где
        unread_set — адреса, чей подвызов вернул success=false / не декодировался, то есть
        состояние которых мы НЕ прочитали (P0-1: это не «позиция пуста»).
        RAISES on the aggregate3 RPC failure (after on_cold_429 signalling)."""
        try:
            market_bytes = bytes.fromhex(market_id_hex)
        except ValueError:
            return {}, set(_safe_checksums(addresses))
        results: Dict[str, dict] = {}
        unread: set = set()

        for i in range(0, len(addresses), _POS_ADDR_PER_BATCH):
            batch = addresses[i:i + _POS_ADDR_PER_BATCH]
            calls, valid = [], []
            for addr in batch:
                try:
                    cs = Web3.to_checksum_address(addr)
                except Exception:
                    continue
                calls.append({"target": self.morpho_address, "allowFailure": True,
                              "callData": _ENC_POSITION(market_bytes, cs)})
                valid.append(cs)
            if not calls:
                continue

            try:
                self._slot()
                if not self.skip_throttle:
                    _count_pos(len(calls))
                raw = self.w3.eth.call({"to": self.multicall_address,
                                        "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
                mc = decode_aggregate3(raw)
            except Exception as e:
                on_cold_429(e, self.w3)
                raise

            for cs, (success, returndata) in zip(valid, mc):
                pos = _decode_position(success, returndata)
                if pos is None:
                    unread.add(cs)
                else:
                    results[cs] = pos
        return results, unread

    def _packed_positions(self, pairs: list, best_effort: bool = False) -> tuple:
        """B7a: position(mid, borrower) по парам ИЗ РАЗНЫХ рынков — aggregate3 по
        MORPHO_POS_PACK_CALLS подвызовов, а не по одному на рынок.
        pairs = [(mid_hex, checksum_addr)]. Возвращает ({mid: {cs: pos}}, {mid: set(unread)}).

        Сбой RPC: RAISE (как _batch_positions — вызывающий ротирует узел) или, при
        `best_effort`, все пары упавшего пакета → unread (дискавери живёт на флапающем узле).
        Ответ с числом результатов ≠ числу подвызовов — сбой пакета, а не «позиции пусты»:
        zip молча отрезал бы хвост, и хвост ушёл бы в эвикшен (P0-1; обрезка ответов RPC)."""
        out: Dict[str, dict] = {}
        unread: Dict[str, set] = {}
        prepared: list = []
        for mid, cs in pairs:
            try:
                prepared.append((mid, cs, bytes.fromhex(mid)))
            except ValueError:
                unread.setdefault(mid, set()).add(cs)
        cap = _pos_pack_calls()
        for i in range(0, len(prepared), cap):
            chunk = prepared[i:i + cap]
            calls = [{"target": self.morpho_address, "allowFailure": True,
                      "callData": _ENC_POSITION(mb, cs)} for _mid, cs, mb in chunk]
            try:
                self._slot()
                if not self.skip_throttle:
                    _count_pos(len(calls))
                raw = self.w3.eth.call({"to": self.multicall_address,
                                        "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS})
                mc = decode_aggregate3(raw)
                if len(mc) != len(calls):
                    raise ValueError(f"aggregate3 returned {len(mc)} results "
                                     f"for {len(calls)} position() calls")
            except Exception as e:
                on_cold_429(e, self.w3)
                if not best_effort:
                    raise
                for mid, cs, _mb in chunk:
                    unread.setdefault(mid, set()).add(cs)
                continue
            for (mid, cs, _mb), (success, returndata) in zip(chunk, mc):
                pos = _decode_position(success, returndata)
                if pos is None:
                    unread.setdefault(mid, set()).add(cs)
                else:
                    out.setdefault(mid, {})[cs] = pos
        return out, unread

    # ── record assembly ──────────────────────────────────────────────────────────────
    def _build_record(self, borrower: str, market_id: str, params: dict,
                      pos: dict, mstate: dict) -> Optional[dict]:
        """Turn one (borrower, market) position into a v3-shaped record (mirrors the
        Compound/Aave record keys) + Morpho extras. Returns None if not evaluable / unknown
        tokens. Applies the zero-collateral / zero-borrow / missing-oracle guards (plan §3)."""
        coll_addr = params["collateralToken"]
        loan_addr = params["loanToken"]
        coll_sym = _get_symbol(coll_addr)
        loan_sym = _get_symbol(loan_addr)
        if not coll_sym or not loan_sym:
            return None  # market-match guard: unknown collateral/loan token → skip

        coll_dec = _get_decimals(coll_addr)
        loan_dec = _get_decimals(loan_addr)
        # Collateral USD price: prefer the engine Chainlink price; fall back to the loan-token
        # USD price only for a same-token/stable collateral so USD sizing is never zero-blind.
        coll_price_usd = get_price(coll_sym) or _loan_price_usd(coll_sym)
        loan_price_usd = _loan_price_usd(loan_sym)

        m = compute_position_metrics(
            collateral_raw=pos["collateral"],
            borrow_shares=pos["borrowShares"],
            total_borrow_assets=mstate.get("total_borrow_assets", 0),
            total_borrow_shares=mstate.get("total_borrow_shares", 0),
            oracle_price=mstate.get("oracle_price", 0),
            lltv_wad=params["lltv_wad"],
            collateral_decimals=coll_dec,
            loan_decimals=loan_dec,
            collateral_price_usd=coll_price_usd,
            loan_price_usd=loan_price_usd,
        )
        if m is None:
            return None

        bonus = _bonus_from_lltv(m["lltv"])
        now = time.time()
        _a_coll, _a_loan = anchor_prices(coll_sym), anchor_prices(loan_sym)   # BR12
        return {
            # v3-shaped (mirrors AavePositionsFetcher / CompoundPositionsFetcher record keys)
            "collateral_asset":  coll_addr,
            "collateral_symbol": coll_sym,
            "collateral_tokens": m["coll_tokens"],
            "collateral_usd":    m["coll_usd"],
            "debt_asset":        loan_addr,
            "debt_symbol":       loan_sym,
            "debt_usd":          m["debt_usd"],
            "total_debt_usd":    m["debt_usd"],
            "base_debt_tokens":  m["borrow_tokens"],   # loan-token amount → compute_live_hf_morpho
            "health_factor":     m["hf"],
            "liq_bonus":         bonus,                # LIF − 1
            "liq_price":         m["liq_price"],
            "debt_liq_price":    0.0,
            "liq_price_updated_at": now,
            # Morpho-specific extras (calldata builder C6 + per-market oracle gate C7)
            "protocol":          "morpho",
            "market_id":         market_id,
            "market_params":     dict(params),
            "oracle":            params["oracle"],
            "oracle_price":      mstate.get("oracle_price", 0),
            # Снимок Market для IRM.borrowRateView в confirm'е (readiness №9). Устаревает
            # вместе с записью, но ставка — функция утилизации и меняется на порядки
            # медленнее, чем сам долг; начисление всё равно применяется к СВЕЖИМ
            # totalBorrowAssets, прочитанным в том же confirm'е.
            "market_struct":     mstate.get("market_struct"),
            "collateral_raw":    pos["collateral"],    # uint128 raw → seizedAssets (C6)
            "borrow_shares":     pos["borrowShares"],  # uint128 raw
            "borrow_raw":        m["borrow_raw"],      # loan-token raw
            "lltv":              m["lltv"],
            "lltv_wad":          params["lltv_wad"],
            "collateral_decimals": coll_dec,
            "loan_decimals":     loan_dec,
            # ── ratio-anchor for compute_live_hf_morpho (P1-2, 2026-08-21) ──────────
            # HF по оракулу РЫНКА в момент чтения + курс наших USD-фидов на тот же момент.
            # Между сканами модельный HF двигается ОТНОСИТЕЛЬНО этой точки, по изменению
            # курса — систематическое смещение USD-базиса против оракула рынка сокращается.
            # Нули (нет цены символа) → якоря нет, модель падает на legacy USD-форму.
            "hf_anchor":         m["hf"],
            # BR12: цены якоря — в базисе оракула рынка на момент скана (см. anchor_prices);
            # *_alt — другой выбор (0.0 — выбора не было), для тени выстрела.
            "anchor_p_coll":     _a_coll[0],
            "anchor_p_loan":     _a_loan[0],
            "anchor_alt_p_coll": _a_coll[1],
            "anchor_alt_p_loan": _a_loan[1],
            "anchor_at":         now,
            # OAK (10.11): цена оракула рынка того же чтения, что hf_anchor (см. _oracle_anchor_mult).
            "anchor_oracle_px":  _oracle_px_norm(int(mstate.get("oracle_price", 0) or 0), coll_dec, loan_dec),
            # OAK3 (10.11): ответы фидов оракула в том же блоке (см. _feed_anchor_mult).
            "anchor_feed_px":    dict(mstate.get("feed_px") or {}),
        }

    # ── public interface (mirrors CompoundPositionsFetcher) ───────────────────────────
    def fetch_multi_user_positions(
        self, addresses: list, batch_size: int = 10,
        at_risk_hf: float = None, min_debt_usd: float = None,
        market_borrowers: Optional[Dict[str, set]] = None,
    ) -> Dict[str, list]:
        """Как fetch_multi_user_positions_ex, но без множества «не прочитано» — совместимость
        с интерфейсом Aave/Compound-фетчеров (adapters.morpho_adapter.fetch_positions)."""
        best, _unread = self.fetch_multi_user_positions_ex(
            addresses, batch_size=batch_size, at_risk_hf=at_risk_hf,
            min_debt_usd=min_debt_usd, market_borrowers=market_borrowers)
        return best

    def fetch_multi_user_positions_ex(
        self, addresses: list, batch_size: int = 10,
        at_risk_hf: float = None, min_debt_usd: float = None,
        market_borrowers: Optional[Dict[str, set]] = None,
    ) -> tuple:
        """Scan addresses across ALL known Morpho markets; return the best (lowest-HF, then
        largest-debt) at-risk record per borrower + the set of borrowers whose state we could
        NOT establish this pass:  ({checksum_addr: [record]}, unreadable_set).

        `[]` в первом словаре означает «прочитали, ликвидировать нечего» ТОЛЬКО для адресов
        вне `unreadable_set`. Разделение введено 2026-08-21 (P0-1 ревью исполнений): раньше
        «не смогли прочитать» было неотличимо от «позиция закрылась», и вызывающий выкидывал
        near-liq позицию из вотчлиста ровно тогда, когда RPC под нагрузкой (11 966 эвикшенов
        за 142ч против 121 реальной ликвидации на всём Base). Эвиктить можно только тех, кого
        в `unreadable_set` нет — fail-closed.

        Заёмщик попадает в `unreadable_set`, если хотя бы один его рынок:
          • не отдал состояние (`market()`/`oracle.price()` — success=false, реверт, обрезка
            ответа) — судить о его позициях нечем;
          • отдал `oracle_price <= 0` — HF не считается;
          • отдал состояние, но подвызов `position()` именно по этому адресу не декодировался.
        Пустой реестр рынков → нечитаемы ВСЕ (раньше это разом эвиктило весь вотчлист).

        Raises on the primary aggregate3 failure (caller rotates).

        `market_borrowers` (optional, {market_id → set[borrower]}) scopes each market to the
        borrowers discovery mapped into it (the v2 behaviour) — avoids probing every address in
        every market. When None, every address is probed in every market (correct but heavier;
        the isolated feeder in S4 always passes the scoped map)."""
        if not addresses:
            return {}, set()
        if at_risk_hf is None:
            at_risk_hf = float(getattr(config, "MORPHO_WATCHLIST_HF_THRESHOLD", 1.20))
        if min_debt_usd is None:
            min_debt_usd = float(getattr(config, "MORPHO_MIN_DEBT_USD", 200.0))

        addr_set = _safe_checksums(addresses)
        markets = get_market_params()
        if not markets:
            # Реестр рынков пуст — это «нечего читать», а НЕ «долгов нет» (P0-1).
            return {a: [] for a in addr_set}, set(addr_set)

        best: Dict[str, list] = {a: [] for a in addr_set}
        scoped_by: Dict[str, list] = {}
        for mid in markets:
            if market_borrowers is not None:
                scoped = [a for a in (_safe_checksums(market_borrowers.get(mid, ())) )
                          if a in best]
            else:
                scoped = addr_set
            if scoped:
                scoped_by[mid] = scoped

        # B7a: с упаковкой состояние читается только у рынков, которые скан затрагивает
        # (а не у всего реестра — 343 рынка, 686 подвызовов с тяжёлыми oracle.price()).
        packed = _pos_pack_enabled()
        states = self._read_market_states(
            {mid: markets[mid] for mid in scoped_by} if packed else markets)

        unreadable: set = set()
        # B4-частично (разбор пролива 2026-08-28): кэш записей и asset-индекс ключуются
        # ТОЛЬКО адресом, а сюда возвращается одна «худшая» позиция — значит у заёмщика с
        # N рынками N−1 позиций между сканами не будят нужный ценовой бакет вообще.
        # Полный переход на ключ (borrower, market_id) — отдельная работа по всему
        # вотчлисту/гейту; здесь закрывается конкретный вред: собираем ВСЕ символы, к
        # которым чувствителен заёмщик по ВСЕМ его at-risk рынкам, и кладём их в запись
        # (`sensitive_assets`). Фидер регистрирует их в morpho_asset_index → тик по
        # коллатералю «скрытой» позиции будит заёмщика, и скан перевыбирает худшую.
        sensitive: Dict[str, set] = {}
        market_count: Dict[str, int] = {}

        todo: list = []
        for mid, scoped in scoped_by.items():
            mstate = states.get(mid)
            if not _market_state_readable(mstate):
                # Состояние рынка не прочитано → его заёмщики не подлежат эвикшену (P0-1).
                unreadable.update(scoped)
                continue
            if mstate["total_borrow_shares"] <= 0:
                continue  # рынок прочитан и пуст: долгов тут действительно нет
            todo.append(mid)

        if packed:
            packed_pos, packed_unread = self._packed_positions(
                [(mid, cs) for mid in todo for cs in scoped_by[mid]])

        for mid in todo:
            params, mstate = markets[mid], states[mid]
            if packed:
                pos_map = packed_pos.get(mid, {})
                pos_unread = packed_unread.get(mid, set())
            else:
                pos_map, pos_unread = self._batch_positions(mid, scoped_by[mid])
            unreadable.update(a for a in pos_unread if a in best)
            for cs, pos in pos_map.items():
                if cs not in best:
                    continue
                if pos["borrowShares"] <= 0 or pos["collateral"] <= 0:
                    continue
                rec = self._build_record(cs, mid, params, pos, mstate)
                if rec is None:
                    continue
                if rec["health_factor"] >= at_risk_hf or rec["debt_usd"] < min_debt_usd:
                    continue
                _syms = sensitive.setdefault(cs, set())
                _syms.add(rec.get("collateral_symbol", ""))
                if rec.get("debt_symbol"):
                    _syms.add(rec["debt_symbol"])
                market_count[cs] = market_count.get(cs, 0) + 1
                cur = best.get(cs) or []
                if not cur:
                    best[cs] = [rec]
                else:
                    old = cur[0]
                    new_liq = rec["health_factor"] < 1.0
                    old_liq = old["health_factor"] < 1.0
                    # Prefer liquidatable; then lower HF; then larger debt.
                    if (new_liq and not old_liq) or (
                        new_liq == old_liq and (
                            rec["health_factor"] < old["health_factor"] or (
                                rec["health_factor"] == old["health_factor"]
                                and rec["debt_usd"] > old["debt_usd"]))):
                        best[cs] = [rec]
        for cs, recs in best.items():
            if not recs:
                continue
            recs[0]["sensitive_assets"] = sorted(a for a in sensitive.get(cs, set()) if a)
            recs[0]["at_risk_markets"] = market_count.get(cs, 1)
        return best, unreadable

    def fetch_user_positions(self, address: str) -> list:
        """Single-borrower best at-risk record (0 or 1)."""
        try:
            cs = Web3.to_checksum_address(address)
        except Exception:
            return []
        return self.fetch_multi_user_positions([cs], batch_size=1).get(cs, [])

    # ── discovery helper (S2/C5) — mirrors CompoundPositionsFetcher.active_borrowers ───
    def active_borrowers(self, market_borrowers: Dict[str, set]) -> set:
        """Subset of the given {market_id → addrs} that has live debt (borrowShares>0) in
        THAT market. Morpho's authoritative "borrowShares==0" liveness check (plan §C5),
        used by discovery to (a) cull Borrow-event candidates that have since repaid before
        censusing them, and (b) confirm eviction: checked − active = closed positions.

        Reads only position(marketId, borrower) — needs neither the market-state read nor a
        registered MarketParams (the marketId alone keys the position). Best-effort: on an
        aggregate3 RPC failure that market's batch is skipped (never raises), mirroring
        CompoundPositionsFetcher.active_borrowers (discovery must survive a flaky provider)."""
        return self.active_borrowers_ex(market_borrowers)[0]

    def active_borrowers_ex(self, market_borrowers: Dict[str, set]) -> tuple:
        """`active_borrowers` + множество адресов, чьё состояние прочитать НЕ удалось:
        (active, unread). Пропущенный по RPC-сбою батч раньше был неотличим от «долг закрыт»,
        а вызывающий (`morpho_discovery._evict_closed`) считает `checked − active = закрытые`
        и метит их inactive — то есть флапающий провайдер выселял живых заёмщиков из census
        и вотчлиста (P0-1, ревью 2026-08-21). Эвиктить можно только `checked − active − unread`."""
        by_market, unread = self.active_pairs_ex(market_borrowers)
        out: set = set()
        for addrs in by_market.values():
            out |= addrs
        return out, (unread - out)

    def active_pairs_ex(self, market_borrowers: Dict[str, set]) -> tuple:
        """То же, что `active_borrowers_ex`, но БЕЗ схлопывания рынков:
        ({market_id → set(активные в ЭТОМ рынке)}, unread).

        B3 (разбор пролива 2026-08-28): `active_borrowers_ex` отдаёт плоское множество, и
        вызывающий `_evict_closed` терял единственное, что ему нужно — В КАКОМ рынке долг
        закрылся. Итог: `borrowShares==0` в одном рынке приводил к `_unmap_borrower`, а тот
        вычищал заёмщика из ВСЕХ рынков сразу, вместе с `mark_protocol_borrower_inactive` и
        `evict_borrower`. Мультирыночный заёмщик с живым долгом выпадал целиком до
        следующего census (24 ч). Per-market результат чинит это в источнике."""
        by_market: Dict[str, set] = {}
        unread: set = set()
        if _pos_pack_enabled():
            # B7a: пары всех рынков — в общие пакеты; упавший пакет → его пары unread.
            orig: Dict[str, Any] = {}
            pairs: list = []
            for mid, addrs in market_borrowers.items():
                nm = _norm_mid(mid)
                orig.setdefault(nm, mid)
                pairs.extend((nm, cs) for cs in _safe_checksums(addrs))
            pos_by, unread_by = self._packed_positions(pairs, best_effort=True)
            for nm, s in unread_by.items():
                unread.update(s)
            for nm, pos_map in pos_by.items():
                live = {cs for cs, pos in pos_map.items() if pos.get("borrowShares", 0) > 0}
                if live:
                    by_market.setdefault(orig[nm], set()).update(live)
            return by_market, unread
        for mid, addrs in market_borrowers.items():
            scoped = _safe_checksums(addrs)
            if not scoped:
                continue
            try:
                pos_map, pos_unread = self._batch_positions(_norm_mid(mid), scoped)
            except Exception:
                # _batch_positions RAISES on the RPC failure (after on_cold_429); here we
                # want per-market best-effort, so swallow and move on — но весь батч при
                # этом остаётся НЕПРОЧИТАННЫМ, а не «пустым».
                unread.update(scoped)
                continue
            unread.update(pos_unread)
            live = {cs for cs, pos in pos_map.items() if pos.get("borrowShares", 0) > 0}
            if live:
                by_market[mid] = live
        return by_market, unread

    # ── pre-fire on-chain confirm (S3/C7, plan §3.4) ──────────────────────────────────
    def confirm_liquidatable(self, borrower: str, record: dict,
                             block_tag: str | None = None, with_meta: bool = False) -> tuple:
        """См. _confirm_liquidatable. with_meta=True (BR3) → 4-й элемент {"block": номер блока ответа | 0}."""
        res = self._confirm_liquidatable(borrower, record, block_tag)
        return res if with_meta else res[:3]

    def _confirm_liquidatable(self, borrower: str, record: dict,
                              block_tag: str | None = None) -> tuple:
        """Authoritative pre-fire check: Morpho has NO isLiquidatable() view, so re-read
        market(id) + oracle.price() + position(id, borrower) via ONE Multicall3 and recompute
        HF on FRESH chain state (plan §3.4). Mirrors CompoundPositionsFetcher.is_liquidatable_now
        but computes the verdict itself. Returns (verdict, oracle_price, state):
          verdict True/False = HF<1.0 recomputed live (False also = position already closed);
          None                = RPC error / timeout / can't judge → caller FAILS CLOSED (skip).
        oracle_price = the fresh raw oracle.price() (×1e36) so the gate can refresh
        morpho_oracle_cache, or None when unavailable.
        state = {oracle_price, collateral_raw, borrow_raw, borrow_shares} read in this very
        call, or None — the gate rebuilds the calldata on it (fixplan B2) so the sizing that
        gets signed is chain-authoritative instead of an up-to-30s-old scan snapshot.
        Interest is ACCRUED first (readiness №9): Morpho.liquidate runs _accrueInterest before
        anything else, while market(id) returns the stored totals — judging on those made our
        debt too small and our HF too large, i.e. we stayed silent on exactly the borderline
        positions a competitor (who accrues) already sees as liquidatable.
        Fast endpoint + tight timeout expected (like the Compound confirm — ~34ms arb1,
        fail-CLOSED on error since incident 2026-06-28).

        `block_tag` (F1, пролив 30/31.08) — тег блока для eth_call. None → прежнее поведение
        (`latest`). "pending" против Flashblocks-preconf-эндпоинта читает состояние ТЕКУЩЕГО
        строящегося блока, т.е. уже ВКЛЮЧАЯ приземлившийся transmit Chainlink. Без него
        confirm выносил вердикт по состоянию, которое по построению старее той цены, ради
        форы на которой существует preconf-фид: 49 позиций на $4 903 за одну ночь были
        отсечены собственным гейтом с константной дельтой hf_onchain − hf_model = +0.0053.
        Инвариант fail-CLOSED не меняется: «не смогли прочитать» по-прежнему ≠ «стреляем»."""
        _meta: dict = {"block": 0}
        mp = record.get("market_params") or {}
        mid_hex = _norm_mid(record.get("market_id", ""))
        oracle = mp.get("oracle")
        lltv_wad = int(mp.get("lltv_wad", record.get("lltv_wad", 0)) or 0)
        if not mid_hex or not oracle or lltv_wad <= 0:
            return (None, None, None, _meta)
        try:
            market_bytes = bytes.fromhex(mid_hex)
            cs = Web3.to_checksum_address(borrower)
            oracle_cs = Web3.to_checksum_address(oracle)
        except Exception:
            return (None, None, None, _meta)

        calls = [
            {"target": self.morpho_address, "allowFailure": True, "callData": _ENC_MARKET(market_bytes)},
            {"target": oracle_cs, "allowFailure": True, "callData": _ENC_ORACLE_PRICE()},
            {"target": self.morpho_address, "allowFailure": True,
             "callData": _ENC_POSITION(market_bytes, cs)},
        ]
        # ── №9: начисление процентов (два ДОБАВОЧНЫХ саб-вызова, тот же eth_call) ──
        # Morpho.liquidate начинает с _accrueInterest, а market(id) отдал СОХРАНЁННЫЕ
        # totalBorrowAssets. Без начисления наш долг занижен → HF завышен → на границе мы
        # промолчим там, где конкурент уже стреляет. Обе ветки best-effort: провалились —
        # считаем как раньше (без начисления), вердикт всё равно выносим.
        rate_idx = ts_idx = -1
        market_struct = record.get("market_struct")
        irm = mp.get("irm")
        if market_struct and irm:
            try:
                calls.append({"target": Web3.to_checksum_address(irm), "allowFailure": True,
                              "callData": _enc_borrow_rate_view(mp, market_struct)})
                rate_idx = len(calls) - 1
                calls.append({"target": self.multicall_address, "allowFailure": True,
                              "callData": _ENC_BLOCK_TIMESTAMP()})
                ts_idx = len(calls) - 1
            except Exception:
                rate_idx = ts_idx = -1
        # BR3 (F4): номер блока ответа — последним саб-вызовом, allowFailure; индексы выше не сдвигаются.
        calls.append({"target": self.multicall_address, "allowFailure": True,
                      "callData": _ENC_BLOCK_NUMBER()})
        bn_idx = len(calls) - 1
        try:
            self._slot()
            _tx = {"to": self.multicall_address,
                   "data": encode_aggregate3(calls), **_AGG3_CALL_OPTS}
            raw = (self.w3.eth.call(_tx, block_identifier=block_tag) if block_tag
                   else self.w3.eth.call(_tx))
            mc = decode_aggregate3(raw)
        except Exception as e:
            on_cold_429(e, self.w3)
            return (None, None, None, _meta)

        try:
            b_ok, b_data = mc[bn_idx]
            if b_ok:
                (_bn,) = decode(["uint256"], b_data)
                _meta["block"] = int(_bn)
        except Exception:
            pass
        try:
            (m_ok, m_data), (o_ok, o_data), (p_ok, p_data) = mc[0], mc[1], mc[2]
            if not (m_ok and o_ok and p_ok):
                return (None, None, None, _meta)
            mdec = decode(_MARKET_OUT, m_data)
            total_borrow_assets = int(mdec[2])
            total_borrow_shares = int(mdec[3])
            last_update = int(mdec[4])
            (oracle_price,) = decode(["uint256"], o_data)
            oracle_price = int(oracle_price)
            pdec = decode(_POSITION_OUT, p_data)
            borrow_shares = int(pdec[1])
            collateral_raw = int(pdec[2])
        except Exception:
            return (None, None, None, _meta)

        # №9: доначисляем то, что Morpho начислит сама первой строкой liquidate().
        # Best-effort и ТОЛЬКО ВВЕРХ по долгу (HF вниз) — то есть в сторону реальности, а
        # не в сторону более смелой стрельбы: HF по-прежнему считается по факту цепочки.
        accrued = 0
        if rate_idx >= 0 and ts_idx >= 0 and last_update > 0:
            try:
                r_ok, r_data = mc[rate_idx]
                t_ok, t_data = mc[ts_idx]
                if r_ok and t_ok:
                    (borrow_rate,) = decode(["uint256"], r_data)
                    (chain_ts,) = decode(["uint256"], t_data)
                    grown = accrue_borrow_assets(total_borrow_assets, int(borrow_rate),
                                                 int(chain_ts) - last_update)
                    accrued = grown - total_borrow_assets
                    total_borrow_assets = grown
            except Exception:
                accrued = 0

        if oracle_price <= 0 or total_borrow_shares <= 0:
            return (None, None, None, _meta)  # can't judge → fail CLOSED
        if collateral_raw <= 0 or borrow_shares <= 0:
            return (False, oracle_price, None, _meta)  # position closed / repaid → not liquidatable
        # F18 (BR0 §5.12): после ликвидации остаются пылевые доли долга — 07.10 0xB3d1f266 после Atlas
        # в 52289916: borrowShares=702287 при ~1e6 shares/wei → долг 0 при целочисленном делении.
        # compute_position_metrics отдаёт на нём None, и закрытая позиция уходила в «ошибку RPC»
        # (src=none, обход всех узлов). Долга нет — ликвидировать нечего: тот же исход, что выше.
        if (borrow_shares * total_borrow_assets) // total_borrow_shares <= 0:
            return (False, oracle_price, None, _meta)

        m = compute_position_metrics(
            collateral_raw=collateral_raw, borrow_shares=borrow_shares,
            total_borrow_assets=total_borrow_assets, total_borrow_shares=total_borrow_shares,
            oracle_price=oracle_price, lltv_wad=lltv_wad,
            collateral_decimals=1, loan_decimals=1,          # decimals do not affect HF
            collateral_price_usd=0.0, loan_price_usd=0.0,
        )
        if m is None:
            return (None, oracle_price, None, _meta)  # unexpected → fail CLOSED
        # Fresh chain state the gate rebuilds the calldata on (B2) — same read, no extra RPC.
        # "hf" — тот самый HF, по которому вынесен вердикт; отдаётся наружу для
        # post-revert re-verify (D1: receipt_collector решает, банить заёмщика или
        # снова взводить), чтобы не считать его вторым RPC.
        state = {
            "oracle_price":   oracle_price,
            "collateral_raw": collateral_raw,
            "borrow_raw":     m["borrow_raw"],
            "borrow_shares":  borrow_shares,
            "hf":             m["hf"],
            # №9: сколько процентов доначислено к рыночному долгу перед расчётом. 0 =
            # начисление недоступно (IRM/таймстамп не ответили) — считали как раньше.
            "accrued_market_assets": accrued,
        }
        return (m["hf"] < 1.0, oracle_price, state, _meta)


def _decode_position(success: bool, returndata: bytes) -> Optional[dict]:
    """Подвызов position() → {supplyShares, borrowShares, collateral}; None = не прочитано
    (success=false, короткий ответ, не декодировался) — это НЕ «позиция пуста» (P0-1)."""
    if not success or len(returndata) < 96:
        return None
    try:
        dec = decode(_POSITION_OUT, returndata)
    except Exception:
        return None
    return {"supplyShares": int(dec[0]), "borrowShares": int(dec[1]), "collateral": int(dec[2])}


def _safe_checksums(addresses) -> list:
    out: list = []
    seen: set = set()
    for a in addresses:
        try:
            cs = Web3.to_checksum_address(a)
        except Exception:
            continue
        if cs not in seen:
            seen.add(cs)
            out.append(cs)
    return out
