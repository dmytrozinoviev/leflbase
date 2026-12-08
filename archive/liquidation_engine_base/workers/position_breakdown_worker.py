import time

import requests
from queues.positions_queue import get_batch_with_priority, get_queue_depth, PRIORITY_HOT

from services.aave_positions_fetcher import AavePositionsFetcher
from core.adapters import registry as _adapters  # A1: per-protocol fetch/calldata dispatch

from cache.watchlist_cache import (
    add_position, get_positions, remove_position as wl_remove,
    add_position_by_debt, remove_borrower_from_all_debt_indices,
    remove_borrower_from_other_collateral_buckets as _wl_remove_other_coll,
)
from cache.liquidation_index import add_position as index_position, remove_position as idx_remove
from cache.position_cache import Position, record_onchain_hf as _record_onchain_hf

from services.url_mask import host_of as _host_of  # R7: ключи провайдеров не в лог
from config import HF_WATCHLIST_THRESHOLD, HF_DEBT_WATCHLIST_THRESHOLD, AAVE_POOL_ADDRESS

import db.database as db

from web3 import Web3
import config
from analysis.watchlist_health_monitor import touch_position as _touch_position, remove_position as _remove_from_health
import analysis.hf_transition_detector as _hf_det

# ── Pre-computation imports (for sniper loop) ────────────────────────────────
from eth_abi import encode as _abi_encode, decode as _abi_decode
from eth_abi.packed import encode_packed as _encode_packed
from analysis.profit_simulator import simulate_profit as _simulate_profit
from analysis.profit_router import select_best_route as _select_route
from analysis.calldata_encoder import encode_liquidate as _encode_liquidate, encode_liquidate_balancer_debt as _encode_liquidate_balancer_debt
from cache.price_cache import get_price as _get_price, notify_update as _notify_update
try:
    from cache.gas_cache import get_gas_price as _get_gas_price
except ImportError:
    def _get_gas_price() -> float:
        return 0.020
from analysis.debt_side_utils import (
    compute_debt_hf as _compute_debt_hf,
    get_live_debt_usd as _get_live_debt_usd,
    is_correlated_debt_pair,
)

# Phase 3: use central rpc_cold_pool instead of duplicate rotation.
# All cold workers share one pool with per-provider cooldown and health tracking.
from services.rpc_cold_pool import get_cold_w3 as _get_cold_w3, on_cold_429 as _on_cold_429, mark_cold_ok as _mark_cold_ok, acquire_cold_slot as _acquire_slot
import services.worker_health_monitor as _health

# Audit33-B9: missed_liquidation check uses eth_getLogs — route through logs pool (LOW priority)
# instead of call pool to respect architectural separation (call pool = multicall/eth_call only).
from services.rpc_logs_pool import get_logs_w3 as _get_logs_w3, acquire_logs_slot_low as _acquire_logs_low


def _make_cold_fetcher() -> "AavePositionsFetcher":
    # A1: fetcher TYPE resolved via the adapter. Hardcoded "aave" because discovery
    # only feeds Aave borrowers today; Phase B (protocol-tagged borrowers) makes this
    # get_adapter(borrower.protocol).make_fetcher(...). Byte-identical for Aave.
    return _adapters.get_adapter("aave").make_fetcher(_get_cold_w3())


# ── Warm fallback pool for HOT positions ──────────────────────────────────────
# When a HOT borrower (HF < 1.02 or watchdog emergency) fails on cold_pool due
# to 429/quota, retry once via a free RPC that has no daily quota.
# skip_throttle=True bypasses the global cold-pool slot (BUG-83-FOLLOWUP-3).
# ПЕРЕСОБРАН 2026-08-12 (Phase 6.5 hot-path gap, тот же класс проблемы, что
# нашли в workers/sniper_oracle.py _ORACLE_LOGS_URL_POOL): этот список нёс
# дословный Arbitrum-снимок 2026-06-10 (arb1/Ankr-dead-key-2026-06-23) и не был
# тронут переездом на Base. Это eth_call/multicall путь (не getLogs), поэтому
# сюда годятся и Chainstack/publicnode, у которых getLogs заблокирован, но
# eth_call/MC×100 живы — порядок по реальной Base latency (RPC_MAP_BASE.md §2,
# §1.5-1.7). Nodereal (месячная квота исчерпана) сознательно не включён в этот
# конкретный список — latency-critical single-retry fallback, мёртвый провайдер
# тратит единственную попытку; он остаётся в rpc_cold_pool (20 провайдеров) для
# путей с менее жёстким таймингом.
# 2026-08-12, полная ревалидация из us-east-1 (RPC_MAP_BASE.md §2.5-2.6,
# direct-EC2 + SOCKS-туннель метод, см. rpc_cold_pool.py header). dRPC был
# PRIMARY здесь И в sniper_oracle._ORACLE_LOGS_URL_POOL одновременно —
# конвергенция, которую нашёл аудит §1.8. blastapi — новый PRIMARY (confirmed
# 43ms, call-only — не был в этом списке вообще, ранее недооценён на dev как
# 268-321ms); не PRIMARY нигде ещё среди пулов этой сессии — диверсифицирует
# нагрузку. GetBlock/BlockPI добавлены (были underrated на dev, в
# SOCKS-туннель тесте оказались в одном кластере с confirmed-топ-5). Lava —
# ПРОТИВОРЕЧИЕ (262-544ms direct плохо vs 640ms через туннель норм),
# демотирована по direct-числу. publicnode/Tenderly/base.org confirmed
# быстрыми, но оставлены не-PRIMARY здесь — каждый уже PRIMARY в другом пуле
# (protocol/logs/cold соответственно), чтобы не сходиться на одном upstream
# под нагрузкой.
_WARM_POOL_URLS: list[str] = [u for u in [
    config.RPC_BLASTAPI,   # blastapi    — no quota, p50 43ms confirmed us-east-1 direct (dev: 268-321ms — was underrated), MC×100✓ — PRIMARY, не занят другим пулом
    config.RPC_DRPC,       # dRPC        — no quota, p50 48ms confirmed us-east-1 direct (dev: 158-177ms), MC×100✓ — PRIMARY в oracle-пуле тоже, здесь как fallback
    config.RPC_TENDERLY,   # Tenderly    — no quota, p50 29-40ms confirmed us-east-1 direct (dev: 210-218ms), MC×100✓ — PRIMARY в rpc_logs_pool
    config.RPC_NATIVE,     # base.org    — без квоты, p50 36ms confirmed us-east-1 direct (dev: 274ms — была сильно недооценена) — PRIMARY в rpc_cold_pool
    config.RPC_PUBLICNODE, # publicnode  — p50 27ms confirmed us-east-1 direct, самый быстрый raw — PRIMARY в rpc_protocol_pool, MC×100✓ — call-only, годится сюда
    config.RPC_GETBLOCK,   # GetBlock (keyed) — relative p50 611ms via SOCKS-туннель — в одном кластере с топ-5 (was underrated on dev: ~480-490ms), MC×100✓
    config.RPC_BLOCKPI,    # BlockPI (keyed) — relative p50 621ms via SOCKS-туннель — в одном кластере с топ-5 (was underrated on dev: 382-408ms), MC×100✓
    config.RPC_CHAINSTACK, # Chainstack (новый узел) — relative p50 639ms via SOCKS-туннель, согласуется с dev-числом 172ms, MC×100✓ — getLogs заблокирован, но здесь не нужен
    config.RPC_LAVA,       # Lava        — demoted: ПРОТИВОРЕЧИЕ 262-544ms confirmed direct (плохо) vs 640ms relative через туннель (норм) — доверяем direct, MC×100✓
    config.RPC_DWELLIR,    # Dwellir (reused v3 key) — relative p50 753ms via SOCKS-туннель — промотирован (был #18 на dev-числе ~1.0-1.1s), MC×50✓
    config.RPC_ANKR,       # Ankr (переиспользованный v3-ключ, /base/<key>) — demoted: relative p50 888ms via SOCKS-туннель (было 226ms dev-only), MC×50✓
] if u]
# Per-URL cooldown for warm pool (root cause of 2026-05-21 incident: Infura 402 blocked
# HOT positions because blind round-robin kept cycling back to the dead key every 4th request).
_warm_pool_cooldown: dict[str, float] = {}  # url → expiry timestamp
# Keep-alive fetcher cache per URL — the priority[0] provider (blastapi, see
# _WARM_POOL_URLS above) reuses its socket instead of a fresh TCP+TLS handshake
# per HOT breakdown. Dropped on error so a dead socket is rebuilt.
_warm_fetcher_cache: dict[str, "AavePositionsFetcher"] = {}
_warm_last_url: str | None = None   # last URL handed out — target of _warm_on_error cooldown

# Cooldown durations: auth errors mean a dead key (long); rate-limit is transient (short).
_WARM_COOLDOWN_AUTH = 1800.0   # 402/401 — key expired/revoked
_WARM_COOLDOWN_RATE = 60.0     # 429/-32001 — per-second/daily rate limit, back off briefly


def _warm_on_error(exc: Exception) -> None:
    """Cool down the last warm URL on auth (long) OR rate-limit (short) errors.

    FIX (2026-05-29): previously only cooled on 402/401, so a 429 from Infura/Nodereal
    left them in rotation → priority/round-robin kept re-hitting the rate-limited provider
    → chronic 429 storm (3440 Nodereal + 566 Infura per 1.5h). Now 429/-32001 → 60s
    cooldown (mirrors rpc_cold_pool), so a rate-limited provider is skipped until it
    recovers and traffic flows to the next healthy URL.
    """
    global _warm_last_url
    if not _warm_last_url:
        return
    msg = str(exc)
    is_auth = "402" in msg or "Payment Required" in msg or "401" in msg or "Unauthorized" in msg
    is_rate = (
        "429" in msg or "Too Many Requests" in msg
        or "32001" in msg or "32003" in msg  # 1rpc/QuickNode daily-limit codes
    )
    if is_auth:
        cd = _WARM_COOLDOWN_AUTH
    elif is_rate:
        cd = _WARM_COOLDOWN_RATE
    else:
        return
    _warm_pool_cooldown[_warm_last_url] = time.time() + cd
    _warm_fetcher_cache.pop(_warm_last_url, None)  # drop possibly-dead socket → rebuild on recovery
    print(f"[POSITIONS] warm pool {'auth' if is_auth else 'rate-limit'} → cooldown {cd:.0f}s: {_host_of(_warm_last_url)}")


def _make_warm_fetcher(timeout: int = 5) -> "AavePositionsFetcher | None":
    """Priority-first warm fetcher: prefer index 0 (keep-alive), skip cooled URLs.

    FIX (2026-05-29, Arbitrum era): was a blind round-robin that advanced the index on
    EVERY call, sending ~50% of HOT breakdowns to rate-limited Infura/Nodereal even while
    the top-priority provider (arb1 on Arbitrum, no quota, ~2ms from Ohio) was healthy.
    Now mirrors rpc_cold_pool FIX-C1: always search from index 0, so the fastest no-quota
    provider (blastapi on Base — see _WARM_POOL_URLS above) absorbs the ~1.3 req/s HOT load
    alone and slower/keyed providers are touched only when higher-priority URLs are in
    cooldown. Combined with 429-cooldown in _warm_on_error, a failing provider is skipped
    instead of re-hammered.

    FIX-PROLIV-3 (2026-05-22): default timeout 5s (was 15s) so dead RPCs fail fast and
    HOT liq_price refresh doesn't deadlock into STALE_BLOCK during a cascade.
    """
    global _warm_last_url
    if not _WARM_POOL_URLS:
        return None
    now = time.time()
    chosen: "str | None" = None
    for url in _WARM_POOL_URLS:                      # priority-first: index 0 (dRPC) preferred
        if now >= _warm_pool_cooldown.get(url, 0.0):
            chosen = url
            break
    if chosen is None:
        # All cooled — use the one whose cooldown expires soonest.
        chosen = min(_WARM_POOL_URLS, key=lambda u: _warm_pool_cooldown.get(u, 0.0))
    _warm_last_url = chosen
    fetcher = _warm_fetcher_cache.get(chosen)
    if fetcher is None:
        fetcher = _adapters.get_adapter("aave").make_fetcher(
            Web3(Web3.HTTPProvider(chosen, request_kwargs={"timeout": timeout})),
            skip_throttle=True,
        )
        _warm_fetcher_cache[chosen] = fetcher
    return fetcher

_CONN_ERR_KEYWORDS = ("RemoteDisconnected", "400", "Connection", "timeout", "ConnectionError", "Read timed out")

_LIQUIDATION_CALL_TOPIC = "0x" + Web3.keccak(
    text="LiquidationCall(address,address,address,uint256,uint256,address,bool)"
).hex()


def _check_missed_liquidation(borrower: str) -> bool:
    """Returns True if a competitor liquidation was found, False otherwise."""
    """
    After a borrower goes inactive, check if a competitor liquidated them
    while they were in our watchlist (HF < threshold).
    Only runs if the borrower had a recent near-liquidation position in DB.
    """
    try:
        recent_pos = db.get_recent_position(borrower)
        if not recent_pos or recent_pos["health_factor"] >= HF_WATCHLIST_THRESHOLD:
            return False  # Not near liquidation — likely just repaid

        # Search last 300 blocks (~75s on Arbitrum) for LiquidationCall on this borrower.
        # Audit33-B9+B4: use rpc_logs_pool (LOW priority) for eth_getLogs — correct architectural
        # separation (call pool = multicall only). LOW slot rate-limits the burst at bootstrap.
        _acquire_logs_low()
        _cw3 = _get_logs_w3()
        latest_block  = _cw3.eth.block_number
        from_block    = max(0, latest_block - 300)
        borrower_topic = "0x" + borrower[2:].lower().zfill(64)

        logs = _cw3.eth.get_logs({
            "fromBlock": from_block,
            "toBlock":   latest_block,
            "address":   Web3.to_checksum_address(AAVE_POOL_ADDRESS),
            "topics":    [_LIQUIDATION_CALL_TOPIC, None, None, borrower_topic],
        })

        if not logs:
            return False  # Not liquidated — just repaid

        liq_log   = logs[-1]
        liq_block = liq_log["blockNumber"]

        # Decode liquidator from event data (3rd slot, last 20 bytes)
        data     = liq_log["data"]
        # Audit33-B6: lstrip("0x") strips any leading '0'/'x' chars (character set, not prefix).
        # For "0x0000...beef" this strips leading zeros → wrong byte offsets.
        data_hex = data.hex() if isinstance(data, bytes) else (
            data[2:] if data.startswith("0x") else data
        )
        liquidator = "0x" + data_hex[128:192][-40:]

        tx_hash = liq_log["transactionHash"]
        if isinstance(tx_hash, bytes):
            tx_hash = tx_hash.hex()

        # Get competitor gas price
        competitor_gas_gwei = None
        try:
            comp_tx = _cw3.eth.get_transaction(tx_hash)
            competitor_gas_gwei = comp_tx.get("gasPrice", 0) / 1e9
        except Exception:
            pass

        # Watchlist duration = time since first_seen
        watchlist_duration_sec = None
        borrower_row = db.get_borrower(borrower)
        if borrower_row:
            first_seen = borrower_row["first_seen"]
            if isinstance(first_seen, str):
                import datetime as _dt
                first_seen = _dt.datetime.fromisoformat(first_seen).timestamp()
            watchlist_duration_sec = time.time() - float(first_seen)

        db.insert_missed_liquidation({
            "borrower":              borrower,
            "collateral_symbol":     recent_pos["collateral_symbol"],
            "debt_symbol":           recent_pos["debt_symbol"],
            "debt_usd":              recent_pos["debt_usd"],
            "liq_price":             recent_pos["liq_price"],
            "watchlist_duration_sec": watchlist_duration_sec,
            "liq_block":             liq_block,
            "competitor":            liquidator,
            "competitor_gas_gwei":   competitor_gas_gwei,
        })

        gas_str = f" gas={competitor_gas_gwei:.2f}gwei" if competitor_gas_gwei else ""
        print(
            f"[POSITIONS] MISSED {borrower} "
            f"{recent_pos['collateral_symbol']}/{recent_pos['debt_symbol']} "
            f"competitor={liquidator[:10]}{gas_str}"
        )
        return True

    except Exception as e:
        print(f"[POSITIONS] missed_liquidation check error {borrower}: {e}")
        return False


# Track previous HF per borrower — log only when HF changes meaningfully
_prev_hf: dict[str, float] = {}

# Counters of inactive borrowers evicted since last [REFRESH]
_inactive_repaid: int = 0
_inactive_liquidated: int = 0

# Per-borrower consecutive fetch failure counter.
# After 3 failures the borrower is marked inactive to stop re-queuing.
_fetch_failures: dict[str, int] = {}

# Borrowers already processed as inactive this session.
# Prevents calling _check_missed_liquidation multiple times for the same
# address (it can appear in positions_queue several times from bootstrap).
_inactive_seen: set[str] = set()


# Audit33-B3: three worker threads share this module → protect mutable state.
# _fetch_failures race: two workers can read 0 simultaneously → counter never reaches 3.
# _inactive_seen race: TOCTOU — both workers pass "in set" check → double DB insert.
import threading as _threading
_state_lock: _threading.Lock = _threading.Lock()


def pop_inactive_count() -> tuple[int, int]:
    """Returns (repaid, liquidated) counts and resets both."""
    global _inactive_repaid, _inactive_liquidated
    counts = (_inactive_repaid, _inactive_liquidated)
    _inactive_repaid = 0
    _inactive_liquidated = 0
    return counts


def clear_inactive_seen() -> None:
    """BUG-64-2: Reset inactive dedup guard after a deep scan completes.

    _inactive_seen prevents double-processing the same borrower in one scan batch.
    Without periodic clearing, re-activated borrowers (new loan after repay) can't
    be marked inactive again in the same session — mark_borrower_inactive() is skipped.
    Safe to clear between scans: each scan is self-contained and re-deduplicates.
    """
    with _state_lock:
        _inactive_seen.clear()


# Cached-debt floor separating "repaid" from "has debt on a pair we don't track".
_UNTRACKED_PAIR_DEBT_FLOOR_USD = 100.0


def _should_blacklist_on_empty_positions(br_row) -> tuple[bool, str]:
    """Decide whether an empty fetch_user_positions() result means the borrower is dead.

    BUG-90: fetch_user_positions returns [] for three distinct cases, and only one of
    them justifies mark_borrower_inactive() — which, because get_deep_scan_borrowers()
    filters is_active=1, is a PERMANENT removal from our universe:
      A) truly repaid (measured, no debt)                    → blacklist
      B) has debt on a pair we don't track (measured, debt)  → keep, may switch back
      C) never measured at all (NULL debt)                   → keep, we know nothing

    FIX-INACTIVE-NULL-EVIDENCE (2026-08-02): case C used to collapse into A. The old
    check was `float(row.get("total_debt_usd") or 0) > 100`, and `None or 0` is 0, so a
    borrower hf_batch had never measured was blacklisted BEFORE the first measurement —
    absence of evidence read as evidence of zero debt. Rows arrive that way routinely:
    insert_borrowers_bulk (subgraph_sync / scan_historical) leaves last_hf and
    total_debt_usd NULL, the deep scan feeds them to breakdown, and any untracked pair
    returns [] here. Measured on the live DB 2026-08-02: 65,207 of ~161k inactive rows
    had NULL total_debt_usd AND NULL last_hf — 40% of the "dead" base had never been
    looked at, and the 2026-08-02 sweep found 49% of a 4000-row slice holding live debt.
    Companion safety net: FIX-COVERAGE-RESURRECT re-probes inactive rows hourly.

    Returns (should_blacklist, reason_for_log).
    """
    if br_row is None:
        return False, "no DB row (never measured)"
    raw_debt = br_row.get("total_debt_usd") if hasattr(br_row, "get") else br_row["total_debt_usd"]
    if raw_debt is None:
        return False, "never measured (total_debt_usd IS NULL), awaiting hf_batch"
    try:
        debt = float(raw_debt)
    except (TypeError, ValueError):
        # Unparseable is still not proof of zero debt — treat as unknown.
        return False, f"unparseable total_debt_usd={raw_debt!r}"
    if debt > _UNTRACKED_PAIR_DEBT_FLOOR_USD:
        return False, f"untracked pair (debt=${debt:.0f})"
    return True, f"repaid (debt=${debt:.0f})"


def _precompute_position(position: "Position", collateral_symbol: str, borrower: str,
                         *, skip_presign: bool = False, on_chain_hf: float | None = None) -> None:
    """
    Pre-compute profit, calldata, swap path for positions near liquidation.
    Called from position_breakdown_worker for HF < HF_ATTACK_WINDOW.
    Results stored directly on Position object — sniper_loop reads them.
    skip_presign=True for debt-side positions: avoids overwriting the collateral-side
    presign in the shared borrower-keyed cache (presign collision bug).
    on_chain_hf: Aave on-chain HF from getUserAccountData (pos_data["health_factor"]).
    When provided, used for close-factor decision (50%/100%) and partial liq guard
    instead of the CEX price proxy. Prevents incorrect 50% DTC when on-chain HF < 0.95.
    """
    try:
        debt_asset = position.debt_asset
        debt_symbol = position.debt_symbol
        collateral_asset = position.collateral_asset

        if not debt_asset or not collateral_asset:
            return
        # FIX-5.1: same-asset из SAME_ASSET_SYMBOLS precompute'ится — round-trip
        # своп coll→X→coll задан в MULTI_HOP_PATHS (select_best_route Route A).
        if collateral_symbol == debt_symbol and not config.is_same_asset_pair(collateral_symbol, debt_symbol):
            return
        # FIX-PC4 REVERTED (2026-04-16 — confirmed missed $30k liquidation):
        # Previous logic skipped precompute for weETH/WETH, wstETH/WETH, etc., claiming
        # "phantom HF crosses" would cause not_liquidatable reverts.
        # ACTUAL BUG: this blocked precompute for COLLATERAL-SIDE liquidations too.
        # e.g. 0x4B9859dF weETH/WETH HF=0.9995 — position was genuinely liquidatable,
        # HF_CROSS detected it, but no calldata existed → sniper skipped with no_precompute.
        #
        # Debt-side protection for correlated pairs is correct and lives in two other places:
        #   1. position_breakdown_worker line ~315: debt-side Position objects are never
        #      created for correlated pairs (is_correlated_debt_pair guard there is kept).
        #   2. sniper_loop: debt-side path skips correlated pairs (guard there is kept).
        # Oracle gate (oracle_price / liq_price < HF_EXECUTION_THRESHOLD) prevents
        # phantom-cross reverts for collateral-side — the gate is the correct protection.

        debt_usd = _get_live_debt_usd(position)
        # Этап 1.1: все мутации Position в _precompute_position — через apply_update
        # (функция вызывается и из гейтов 6/7 inline на ЖИВЫХ позициях watchlist).
        from cache.position_cache import apply_update as _pos_apply_pc
        _pos_apply_pc(position, _stream="pos_precompute", debt_amount=debt_usd)
        if debt_usd < config.MIN_DEBT_USD:
            return
        # Corr-pairs exempt: flash loan always ≤ MAX_DEBT_USD ($2M) regardless of total debt
        if debt_usd > config.SKIP_DEBT_USD and not is_correlated_debt_pair(collateral_symbol, debt_symbol):
            # BUG-73-2: invalidate stale precompute if debt grew past threshold
            _pos_apply_pc(position, _stream="pos_precompute", pre_computed_at=0)
            return

        _coll_price = _get_price(collateral_symbol) or 0.0
        _cex_hf = (_coll_price / position.liq_price) if (position.liq_price > 0 and _coll_price > 0) else 1.0
        # ПРОБЛЕМА-4 FIX (2026-06-04): prefer on-chain HF for close-factor decision.
        # CEX proxy (_cex_hf) straddles the 0.95 boundary → compute_debt_to_cover_usd
        # returns 50% DTC when Aave requires 100%, causing MustNotLeaveDust reverts.
        # on_chain_hf comes from pos_data["health_factor"] (Multicall3 getUserAccountData).
        _est_hf = on_chain_hf if on_chain_hf is not None else _cex_hf

        liq_pair = {
            "debt_balance_usd":  debt_usd,
            "liq_bonus":         position.liq_bonus,
            "collateral_symbol": collateral_symbol,
            "debt_symbol":       debt_symbol,
            "estimated_hf":      _est_hf,
            "health_factor":     _est_hf,
            "collateral_balance_usd": _coll_price * position.collateral_amount,
        }

        result = _simulate_profit(liq_pair)
        expected_profit = result["expected_profit_usd"]
        _is_partial = result.get("partial_liquidation", False)
        _pos_apply_pc(position, _stream="pos_precompute", partial_liq_marker=_is_partial)

        if _is_partial:
            print(
                f"[POSITIONS] PARTIAL_LIQ {borrower[:10]}... {collateral_symbol}/{debt_symbol} "
                f"dtc=${result['debt_to_cover_usd']:.0f} profit=${expected_profit:.1f} "
                f"venue={result['swap_venue']} pool_tvl=${result['pool_tvl_usd']:.0f}"
            )

        _alt_fee_tier = result.get("swap_fee_tier")
        if _alt_fee_tier:
            # BOTTLENECK-POST-6: primary Uniswap V3 pool was too shallow; profit_simulator
            # approved alt fee tier pool and already computed swap_fee_usd with alt rate.
            # Build direct path with alt fee tier; skip route optimizer (primary path invalid).
            swap_path = _encode_packed(
                ["address", "uint24", "address"],
                [collateral_asset, _alt_fee_tier, debt_asset],
            )
        else:
            route = _select_route(
                collateral_asset, collateral_symbol,
                debt_asset, debt_symbol,
                result["collateral_received_usd"],
            )
            # Apply route improvement
            if route["improved"]:
                fee_saving = (route["base_fee_rate"] - route["fee_rate"]) * result["collateral_received_usd"]
                expected_profit += fee_saving
            swap_path = route["swap_path"]

        if expected_profit < config.MIN_PROFIT_USD:
            # BUG-POOL-20-B: pool_too_shallow with stale DEX cache can temporarily reset
            # a valid partial calldata. If prior precompute was recent and profitable, keep it.
            # BUG-20 GAP FIX: removed `< 30s` age guard — FIX-PC2 copies pre_computed_at from
            # old Position (may be older than 30s but still within PRE_COMPUTE_TTL=180s).
            # The 30s guard incorrectly rejected FIX-PC2-preserved calldata → SKIP_PROFIT.
            # FIX-PC2 already validates age < PRE_COMPUTE_TTL before copying, so pre_profit>0
            # here is always within 180s tolerance.
            if result.get("pool_too_shallow") and position.pre_profit > 0:
                # refresh timestamp, calldata still valid
                _pos_apply_pc(position, _stream="pos_precompute", pre_computed_at=time.time())
                return
            # Still store profit for sniper_loop filtering — it checks pre_profit
            _low_fields = dict(
                pre_profit=expected_profit,
                pre_computed_at=time.time(),
                pre_trigger_price=position.liq_price * (1 + getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)),
            )
            if position.debt_liq_price > 0:
                _low_fields["pre_debt_trigger_price"] = position.debt_liq_price * (
                    1 - getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)
                )
            _pos_apply_pc(position, _stream="pos_precompute", **_low_fields)
            return

        # Compute wei amounts
        debt_info = config.DEBT_TOKENS.get(debt_asset, {})
        debt_decimals = debt_info.get("decimals", 18)

        debt_to_cover_usd = result["debt_to_cover_usd"]

        if config.is_stablecoin(debt_symbol):
            dtc_price = 1.0
        else:
            dtc_price = _get_price(debt_symbol)

        if not dtc_price or dtc_price <= 0:
            return

        dtc_wei = int(debt_to_cover_usd / dtc_price * 10 ** debt_decimals)
        if dtc_wei == 0:
            return

        # FIX-4.1 (C5): floor $0.5 защита от «FL: profit insufficient» на микро-профите.
        # 2026-06-15 COVERAGE-режим: при DUST_FILTER_ENABLED=False floor=0 (беремо все,
        # включаючи пил; mp_wei = тільки 10% профіту як буфер слиппеджу). Інакше floor=$0.5.
        _min_profit_floor = 0.0 if not getattr(config, "DUST_FILTER_ENABLED", True) else 0.5
        _mp_floor = max(_min_profit_floor, expected_profit * 0.10)
        mp_wei = int(_mp_floor / dtc_price * 10 ** debt_decimals)

        # FIX-VENUE-PRECALLDATA (2026-06-11, BUG-CORR-REVERSE Gap 1): venue-aware
        # encode для pre_calldata. До фикса breakdown всегда кодировал плоский
        # liquidate()/liquidateBalancerDebt с одним UniV3 swap_path, ИГНОРИРУЯ
        # swap_venue из profit_simulator. Для LST/WETH партиал сайзился по сумме
        # Aerodrome+Fluid (venue=split/aerodrome/fluid), но on-chain своп гнал весь объём
        # через один тонкий UniV3-пул (weETH/WETH fee=3000 ~$473k TVL) → contract
        # min_profit guard → revert. Теперь pre_calldata строится тем же venue-aware
        # билдером, что и decision_worker, через тот venue, под который посчитан партиал.
        # deadline=0: pre_calldata пресайнится и стреляет позже по триггеру цены —
        # 30s-экспирация _tx_deadline() (для немедленного decision-пути) здесь ревертит
        # "FL: EXPIRED"; deadline==0 отключает checkDeadline (контракт держит профит
        # через require(finalBalance>=repay+minProfit)).
        calldata = _adapters.get_adapter_for(position).build_calldata(
            result, borrower, collateral_asset, debt_asset,
            dtc_wei, swap_path, mp_wei, collateral_symbol, deadline=0,
        ).calldata

        # Store on Position — sniper_loop reads these fields.
        # Этап 1.1: одна «транзакция» precompute = один apply_update (все поля
        # согласованы — calldata/dtc/mp/profit пишутся атомарно для репликации).
        _pc_fields = dict(
            pre_profit=expected_profit,
            pre_calldata=calldata,
            pre_swap_path=swap_path,
            pre_dtc_wei=dtc_wei,
            pre_mp_wei=mp_wei,
            pre_gas_mul=config.GAS_MULTIPLIER_ATTACK,
            pre_computed_at=time.time(),
            pre_trigger_price=position.liq_price * (1 + getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)),
            pre_debt_price=dtc_price,
            pre_use_balancer=result.get("use_balancer_flash", False),
            pre_dtc_usd=result.get("debt_to_cover_usd", 0.0),
        )
        if position.debt_liq_price > 0:
            _pc_fields["pre_debt_trigger_price"] = position.debt_liq_price * (
                1 - getattr(config, "PREDICTIVE_TRIGGER_BUFFER", 0.001)
            )
        _pos_apply_pc(position, _stream="pos_precompute", **_pc_fields)

        # Pre-sign tx for nonce window (reuse decision_worker's _try_presign logic).
        # skip_presign=True for debt-side positions: presign cache is keyed by borrower only,
        # so a debt-side presign would overwrite the collateral-side presign → wrong calldata fired.
        if not skip_presign:
            try:
                from workers.decision_worker import _try_presign
                _try_presign(borrower, calldata, config.GAS_MULTIPLIER_ATTACK)
            except Exception:
                pass  # presign is optional — live sign fallback in sniper_loop

        # Partial liquidation: wake sniper immediately after fresh calldata is ready.
        # Without this, sniper_loop waits up to SNIPER_POLL_MS=2000ms for next price event.
        # After TX1 executes (partial), execution_worker re-queues borrower → breakdown runs here
        # and computes calldata for TX2. notify_update() cuts TX1→TX2 gap from ~2250ms to ~350ms.
        if _is_partial and not skip_presign:
            try:
                _notify_update(collateral_symbol)
            except Exception:
                pass

    except Exception as e:
        print(f"[POSITIONS] precompute error {borrower[:10]}...: {e}")


def _build_debt_side_positions(
    pos_data: dict,
    collateral_symbol: str,
    collateral_tokens: float,
    liq_price: float,
    liq_bonus: float,
) -> list[tuple[str, Position]]:
    """
    Build one Position per volatile debt leg.

    This lets debt-side detection/execution use the correct debt asset even when
    the primary collateral-side position stores another leg (e.g. largest debt is
    USDC, but the actionable upside trigger is the smaller WETH debt).
    """
    debt_positions: list[tuple[str, Position]] = []
    now_ts = time.time()
    volatile_debts = tuple(pos_data.get("volatile_debts", ()) or ())

    for debt_leg in volatile_debts:
        debt_symbol = debt_leg.get("symbol", "")
        if not debt_symbol or debt_symbol == collateral_symbol:
            continue
        if is_correlated_debt_pair(collateral_symbol, debt_symbol):
            continue

        debt_liq_price = float(debt_leg.get("debt_liq_price", 0.0) or 0.0)
        debt_tokens = float(debt_leg.get("tokens", 0.0) or 0.0)
        if debt_liq_price <= 0 or debt_tokens <= 0:
            continue

        debt_position = Position(
            collateral_amount=collateral_tokens,
            debt_amount=float(debt_leg.get("usd", 0.0) or 0.0),
            liq_price=liq_price,
            collateral_asset=pos_data["collateral_asset"],
            collateral_symbol=collateral_symbol,
            debt_asset=debt_leg["asset"],
            debt_symbol=debt_symbol,
            liq_bonus=liq_bonus,
            debt_liq_price=debt_liq_price,
        )
        debt_position.debt_token_amount = debt_tokens
        debt_position.debt_price_at_breakdown = float(debt_leg.get("price", 0.0) or 0.0)
        debt_position.volatile_debts = volatile_debts
        debt_position.liq_price_updated_at = now_ts
        debt_position.liq_price_breakdown_at = now_ts
        debt_positions.append((debt_symbol, debt_position))

    return debt_positions


_DIRECT_POOL_ABI = [{
    "inputs": [{"name": "user", "type": "address"}],
    "name": "getUserAccountData",
    "outputs": [
        {"name": "totalCollateralBase",         "type": "uint256"},
        {"name": "totalDebtBase",               "type": "uint256"},
        {"name": "availableBorrowsBase",        "type": "uint256"},
        {"name": "currentLiquidationThreshold", "type": "uint256"},
        {"name": "ltv",                         "type": "uint256"},
        {"name": "healthFactor",                "type": "uint256"},
    ],
    "stateMutability": "view",
    "type": "function",
}]
_DIRECT_SELECTOR = Web3.keccak(text="getUserAccountData(address)")[:4]
_DIRECT_CONNECT_TIMEOUT_SEC = 0.35
_DIRECT_READ_TIMEOUT_SEC = 1.5
_DIRECT_TOTAL_TIMEOUT_SEC = 3.0


def _raw_direct_account_call(url: str, borrower: str, read_timeout: float) -> tuple:
    """Minimal JSON-RPC getUserAccountData call without web3.py retry latency."""
    borrower_cs = Web3.to_checksum_address(borrower)
    call_data = _DIRECT_SELECTOR + _abi_encode(["address"], [borrower_cs])
    resp = requests.post(
        url,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [
                {
                    "to": Web3.to_checksum_address(config.AAVE_POOL_ADDRESS),
                    "data": "0x" + call_data.hex(),
                },
                "latest",
            ],
        },
        headers={"Connection": "close", "Content-Type": "application/json"},
        timeout=(_DIRECT_CONNECT_TIMEOUT_SEC, read_timeout),
    )
    resp.raise_for_status()
    payload = resp.json()
    if payload.get("error"):
        raise RuntimeError(payload["error"])
    result = payload.get("result")
    if not isinstance(result, str) or not result.startswith("0x"):
        raise RuntimeError(f"bad eth_call result: {result!r}")
    return _abi_decode(
        ["uint256", "uint256", "uint256", "uint256", "uint256", "uint256"],
        bytes.fromhex(result[2:]),
    )


def _try_direct_hf_update(borrower: str) -> bool:
    """Fix 4 (BUG-89): refresh liq_price for a HOT borrower via direct getUserAccountData.

    When aggregate3 keeps returning b'\x00', a single-call getUserAccountData bypasses the
    multicall batch and succeeds. Recomputes liq_price from fresh on-chain HF using the
    cached collateral token count — no getUserReserveData needed.

    Mutates the cached Position object in-place so sniper_loop sees the fresh
    liq_price_updated_at immediately (STALE_BLOCK unblocked on next tick).

    Returns True if update applied, False on any error.
    """
    try:
        from cache.watchlist_cache import watchlist_by_asset as _wla
        from cache.price_cache import (get_oracle_price as _gop, get_price as _gp,
                                       get_last_http_confirmed_oracle_price as _gohcp,
                                       get_applied_oracle_price as _gaop)

        _pos = None
        _coll_sym = None
        # Snapshot keys (list(_wla)) instead of iterating _wla.items() directly:
        # breakdown ×4 can add a new collateral key concurrently → RuntimeError
        # ("dictionary changed size during iteration") would abort this fallback.
        for sym in list(_wla):
            pos_map = _wla.get(sym) or {}
            # BUG-89-D: accept collateral_amount=0 (multi-collateral borrowers where
            # WBTC is a tiny fraction have collateral_amount≈0 in stale cached Position).
            # Formula fallback below handles the zero-denom case via oracle_p/hf.
            p = pos_map.get(borrower)
            if p and p.liq_price > 0:
                _pos = p
                _coll_sym = sym
                break

        if _pos is None:
            return False

        # FIX-PROLIV-4 (2026-05-26): try fast direct RPCs before cold_pool.
        # The old order tried cold_pool first; during provider degradation that could spend
        # another slow timeout before reaching a working provider. Direct fallback is only
        # meant to freshen HOT liq_price_updated_at, so prefer short single-call endpoints.
        # RPC_EXEC_PRIMARY is not in this list — it's empty on Base (no arb1-sequencer
        # equivalent, see config.py) and reserved for broadcast if it's ever filled, not reads.
        # ПЕРЕСОБРАН 2026-08-12 (тот же Phase 6.5 hot-path gap, см. _WARM_POOL_URLS выше):
        # 3s общий бюджет / 1.5s на кандидата — умещается максимум 2 попытки, поэтому здесь
        # особенно вредно держать заведомо мёртвого (Nodereal, квота) или заведомо медленного
        # (Infura, ~1.3s p50 — съедает почти весь бюджет за одну попытку) кандидата высоко в
        # списке. Порядок — по реальной Base latency, dRPC добавлен (не был в списке).
        _acc = None
        _direct_rpc_candidates = []
        _seen_rpc = set()
        for _url in (
            # 2026-08-12, ревалидация из us-east-1 (RPC_MAP_BASE.md §2.5): Lava
            # demoted 2-й→3-й (confirmed 262-544ms, была 158-184ms на dev — за
            # 1.5s/попытка съедала бы часть бюджета); dRPC promoted на её место
            # (confirmed 48ms, надёжный второй слот в 3s общем бюджете).
            config.RPC_NATIVE,   # base.org — no quota, p50 36ms confirmed us-east-1 direct (dev: 274ms), freshness
            config.RPC_DRPC,     # dRPC — no quota, p50 48ms confirmed us-east-1 direct (dev: 158-177ms)
            config.RPC_WARM,     # Lava — no quota — demoted: ПРОТИВОРЕЧИЕ 262-544ms confirmed direct (плохо) vs 640ms relative через SOCKS-туннель (норм), доверяем direct
            config.RPC_ANKR,     # переиспользованный v3-ключ, /base/<key> — demoted: relative p50 888ms via SOCKS-туннель (было 226ms dev-only)
            config.RPC_INFURA,   # слот дедупа — редко достижим в 3s бюджете, relative p50 895ms via SOCKS-туннель (качественно совпадает с dev ~1.3s), оставлен последним
        ):
            if _url and _url not in _seen_rpc:
                _seen_rpc.add(_url)
                _direct_rpc_candidates.append(_url)
        _deadline = time.time() + _DIRECT_TOTAL_TIMEOUT_SEC
        for _drpc in _direct_rpc_candidates:
            _remaining = _deadline - time.time()
            if _remaining <= 0:
                break
            try:
                _acc = _raw_direct_account_call(
                    _drpc,
                    borrower,
                    read_timeout=min(_DIRECT_READ_TIMEOUT_SEC, max(0.15, _remaining)),
                )
                break  # success
            except Exception as _drpc_err:
                _host = _drpc.split("//")[-1].split("/")[0].split(".")[0]
                print(f"[POSITIONS] HOT direct fallback {_host} failed: {_drpc_err}")
                continue  # try next candidate

        if _acc is None:
            return False

        _hf           = _acc[5] / 1e18
        _total_debt   = _acc[1] / 1e8
        _total_coll   = _acc[0] / 1e8
        _current_lt   = _acc[3] / 10000.0

        if _total_debt == 0:
            return False  # repaid — let normal inactive path handle it

        _oracle_p = _gop(_coll_sym) or _gp(_coll_sym) or 0.0
        if _oracle_p <= 0:
            return False

        # BUG-ORACLE-LAG: use HTTP-confirmed oracle price for liq_price formula to match
        # Aave's on-chain oracle (getUserAccountData hf uses on-chain round N, while
        # oracle_price_cache may already have round N+1 from WS → mismatched inputs).
        _oracle_p_confirmed = _gohcp(_coll_sym) or _oracle_p
        # FIX-LIQ-FORMULA-DUAL (2026-06-24): для DualAggregator-активов (WETH/WBTC/ARB/…)
        # AaveOracle возвращает SVR-фильтрованную цену (лаг 2-31s). HTTP-confirmed цена
        # (_gohcp) = последний Chainlink-раунд (тоже опережает AaveOracle). Когда
        # _oracle_p_confirmed > AaveOracle_at_refresh: liq_price_model завышается →
        # Gate 12s проходит ложно → not_liquidatable (кейс ARB attempt 765, 2026-06-24:
        # 0.03% завышение → Gate 12s: $0.07558/$0.07562=0.9995<0.9997 пропустил,
        # on-chain AaveOracle=$0.07563 > TRUE_liq=$0.07560 → HF=1.0005 → revert).
        # Использование applied_oracle_price (= то что AaveOracle реально читает) в
        # формуле даёт liq_price = TRUE_liq точно:
        #   liq_price = applied + TRUE_liq − applied = TRUE_liq (без ошибки).
        _dual = getattr(config, "DUAL_AGGREGATOR_ASSETS", frozenset())
        if _coll_sym in _dual:
            _applied = _gaop(_coll_sym, max_age_s=10.0)
            if _applied and _applied > 0:
                _oracle_p_confirmed = _applied

        # FIX-BUG1: Position has no liq_threshold slot — use config whitelist lookup instead.
        # When currentLiquidationThreshold=0 (delisted collateral edge case), falling back
        # to _pos.liq_threshold raised AttributeError caught silently → emergency refresh
        # failed with misleading "breakdown queue deadlock" message.
        _eff_lt   = _current_lt if 0.0 < _current_lt <= 1.0 else (
            config.COLLATERAL_WHITELIST.get(
                config.COLLATERAL_BY_SYMBOL.get(_coll_sym, ""), {}
            ).get("liq_threshold", 0.825)
        )
        _denom    = _pos.collateral_amount * _eff_lt

        # FIX-4.2b (C9b): убран BUG-89-D патч collateral_amount = total_coll/oracle_p.
        # Для multi-collateral он пересчитывал ВЕСЬ портфель как один best-актив →
        # знаменатель завышен → liq_price слишком ВЫСОКИЙ → преждевременные выстрелы
        # → not_liquidatable. При _denom<=0 ниже срабатывает консервативный fallback
        # oracle/hf (занижает liq_price — безопасно: oracle gate блокирует до
        # реального пересечения).

        # FIX-5.1: same-asset пара — формула с ценовой чувствительностью невалидна
        # (HF price-инвариантен); сразу консервативный oracle/hf (как в fetcher).
        if getattr(_pos, "debt_symbol", "") == _coll_sym:
            _new_liq = 0.0
        else:
            _new_liq = (_oracle_p_confirmed + _total_debt * (1.0 - _hf) / _denom
                        if _denom > 0 else 0.0)

        # Final fallback: oracle_price / hf gives a conservative lower-bound liq_price.
        # Accurate for single-collateral; safe (underestimates real liq_price) for
        # multi-collateral — sniper correctly computes HF > 1 and oracle gate blocks.
        _method = "formula"
        if _new_liq <= 0:
            if _hf > 0:
                _new_liq = _oracle_p_confirmed / _hf
                _method = "oracle/hf"
            if _new_liq <= 0:
                return False

        _now_dh = time.time()
        # FIX-DEBT-LIQ-FALLBACK (2026-07-04): debt_liq_price замораживался навсегда на
        # fallback-пути (только полный breakdown его пересчитывал) → hf_worker слал
        # фантомные CROSS_UP_DEBT по протухшему порогу (0x2C48A579: debt_liq=$1,776
        # при живом on-chain HF=1.19 весь день). Одноногий волатильный долг: HF линеен
        # по цене долга → P* = P_debt × HF (точно). Мульти-долг: реальный P* выше →
        # оценка консервативна (гейты страхуют). Same-asset пары не трогаем —
        # для них валидна только нетто-форма фетчера (FIX-A).
        _upd_fields = dict(
            liq_price=_new_liq,
            liq_price_updated_at=_now_dh,
            liq_price_breakdown_at=_now_dh,
        )
        _debt_sym_dh = getattr(_pos, "debt_symbol", "") or ""
        if (getattr(_pos, "debt_liq_price", 0.0) > 0
                and _debt_sym_dh and _debt_sym_dh != _coll_sym):
            _debt_p_dh = _gop(_debt_sym_dh) or _gp(_debt_sym_dh) or 0.0
            if _debt_p_dh > 0:
                _upd_fields["debt_liq_price"] = _debt_p_dh * _hf
        # Этап 1.1: мутация живой Position — через единый сеттер.
        from cache.position_cache import apply_update as _pos_apply_dh
        _pos_apply_dh(_pos, _stream="pos_liq_refresh", **_upd_fields)
        # FIX-2.1 (slow-sweeper): подтверждённый on-chain HF → Position.
        from cache.position_cache import record_onchain_hf as _rec_hf_dh
        _rec_hf_dh(_pos, _hf, _now_dh)
        # Debt-индекс держит ОТДЕЛЬНЫЕ Position-объекты (add_position_by_debt) —
        # hf_worker читает CROSS_UP_DEBT именно из них. Освежаем и их, иначе
        # фантомный порог живёт в debt-бакете независимо от _pos.
        try:
            from cache.watchlist_cache import (
                watchlist_by_debt_asset as _wda, get_positions_by_debt as _gpbd)
            for _dsym in list(_wda):
                _dpos = _gpbd(_dsym).get(borrower)
                if _dpos is None or _dpos is _pos:
                    continue
                _d_fields = dict(liq_price_updated_at=_now_dh)
                if (getattr(_dpos, "debt_liq_price", 0.0) > 0
                        and _dsym != getattr(_dpos, "collateral_symbol", "")):
                    _dp = _gop(_dsym) or _gp(_dsym) or 0.0
                    if _dp > 0:
                        _d_fields["debt_liq_price"] = _dp * _hf
                _pos_apply_dh(_dpos, _stream="pos_liq_refresh", **_d_fields)
                _rec_hf_dh(_dpos, _hf, _now_dh)  # тот же getUserAccountData-замер
        except Exception:
            pass
        # FIX-2.6: burn-cooldown (pending-verify) снимается при подтверждённом HF<1 —
        # позиция жива и ликвидируема, нечего ждать.
        if _hf < 1.0:
            try:
                from services.receipt_collector import confirm_still_liquidatable as _csl_dh
                _csl_dh(borrower)
            except Exception:
                pass
        print(
            f"[POSITIONS] {borrower[:10]}... HOT direct fallback: "
            f"HF={_hf:.4f} liq=${_new_liq:,.4f} ({_method})"
        )
        return True

    except Exception as _e:
        print(f"[POSITIONS] {borrower[:10]}... direct fallback error: {_e}")
        return False


def position_breakdown_worker():
    """Crash-resilient обёртка. FIX-SUPERVISE-ALL (2026-07-04): все 4 breakdown-треда
    умерли от одного неперехваченного исключения ~00:00 UTC (тело while True не имело
    top-level try/except) → 15+ часов без полных breakdown'ов: debt_liq_price заморожен,
    промах 0x2C48A579, фантомные CROSS_UP_DEBT. Traceback утрачен (journald
    ротируется ~2ч), поэтому ловим и логируем всё, перезапуская цикл."""
    import traceback as _tb
    while True:
        try:
            _position_breakdown_worker_impl()
        except Exception:
            print("[POSITIONS] worker loop CRASHED — traceback follows; restart in 5s")
            _tb.print_exc()
            time.sleep(5)


def _position_breakdown_worker_impl():
    # Each worker instance owns its own fetcher — no shared state between workers.
    # Previously a module-level global caused both workers to race on the same
    # AavePositionsFetcher object and step on each other's 429-rotation logic.
    _fetcher = _make_cold_fetcher()

    print("[POSITIONS] worker started")

    # F13: wait for price_cache warmup before processing.
    # Cold start: bootstrap dumps ~100k borrowers but price_worker WSS hasn't warmed up.
    # _decode_results silently skips collateral when get_price() returns None →
    # borrowers marked inactive incorrectly until deep_scan (2h).
    # NB: USDC/stablecoins are not in this list — they're hardcoded $1 via is_stablecoin()
    # and never enter price_cache via update_price(), so polling them would always timeout.
    from cache.price_cache import get_price as _get_price_warmup
    _critical = ["WETH", "WBTC"]
    _wait_start = time.time()
    while not all(_get_price_warmup(s) for s in _critical):
        if time.time() - _wait_start > 60:
            print("[POSITIONS] price_cache warmup timeout after 60s — proceeding anyway")
            break
        _have = [s for s in _critical if _get_price_warmup(s)]
        print(f"[POSITIONS] waiting for price_cache warmup... have {_have}")
        time.sleep(2)
    print("[POSITIONS] price_cache ready — starting breakdown loop")

    _iter = 0  # periodic provider refresh counter

    while True:

        _health.heartbeat("position_breakdown_worker")

        # Every 30 iters (~20s at 1.5 req/s): refresh provider so FIX-C1 can
        # switch back to the priority[0] free provider once a startup cascade clears
        # any paid/degraded-provider assignment picked up during cold-pool contention.
        _iter += 1
        if _iter % 30 == 0:
            _fetcher = _make_cold_fetcher()

        borrowers = get_batch_with_priority(20)

        if not borrowers:
            time.sleep(1)
            continue

        # P2-1 (2026-05-24): batch pre-fetch all non-HOT borrowers in one aggregate3 call.
        # 10 borrowers × 25 sub-calls = 250 sub-calls in 1 cold_pool slot → ~10× throughput.
        # HOT positions remain on individual warm-pool path (latency-critical).
        _non_hot_addrs = [b for p, b in borrowers if p != PRIORITY_HOT]
        _prefetched: dict[str, list] = {}
        if len(_non_hot_addrs) >= 2:
            try:
                _prefetched = _fetcher.fetch_multi_user_positions(_non_hot_addrs)
                _mark_cold_ok()
            except Exception as _bf_err:
                _prefetched = {}
                if _on_cold_429(_bf_err):
                    _fetcher = _make_cold_fetcher()

        for _prio, borrower in borrowers:

            # FIX-63-1: evict PENDING placeholder written by hf_batch_worker.
            # add_position("PENDING", borrower, ...) is never removed by any existing
            # code path — all wl_remove() calls use real collateral_symbol. Clear here
            # before any branch so the PENDING bucket doesn't accumulate orphans.
            wl_remove("PENDING", borrower)


            t_fetch = time.time()
            _fetch_ok = False
            _fetch_err = None
            positions = None

            # P2-1: use pre-fetched result if available (non-HOT path only)
            if _prio != PRIORITY_HOT:
                try:
                    _cs_addr = Web3.to_checksum_address(borrower)
                except Exception:
                    _cs_addr = None
                if _cs_addr and _cs_addr in _prefetched:
                    positions = _prefetched[_cs_addr]
                    _fetch_ok = True

            # Fix-HOT-RPC: HOT positions try warm pool FIRST, bypassing cold_pool
            # rate limiter (2 req/s shared). With 47+ HOT positions, cold_pool alone
            # causes 23s+ queue → liq_price_age > LIQ_PRICE_MAX_AGE_SEC → STALE_BLOCK.
            # Warm pool: priority-first over free RPCs (see _WARM_POOL_URLS above for current order).
            if _prio == PRIORITY_HOT and _WARM_POOL_URLS:
                _wf_hot = _make_warm_fetcher()
                if _wf_hot is not None:
                    try:
                        positions = _wf_hot.fetch_user_positions(borrower)
                        _fetch_ok = True
                    except Exception as e_hot_warm:
                        _fetch_err = e_hot_warm
                        _warm_on_error(e_hot_warm)  # cooldown URL on auth (1800s) or rate-limit (60s)
                        # Warm failed → fall through to cold pool below

            if not _fetch_ok:
                # Rate limiting handled inside AavePositionsFetcher.fetch_user_positions()
                # via _acquire_slot(). Audit33-B2: removed duplicate acquire here —
                # having it both here and inside fetcher halved effective throughput to 0.5 req/s.
                try:
                    positions = _fetcher.fetch_user_positions(borrower)
                    _fetch_ok = True
                    _mark_cold_ok()  # clear cooldown on successful fetch
                except Exception as e:
                    _fetch_err = e
                    # 429/413/403/32001 — rotate via central cold pool (with cooldown)
                    if _on_cold_429(e):
                        _fetcher = _make_cold_fetcher()
                        # HOT positions: retry via warm pool (priority-first; the just-429'd
                        # provider is likely cooled now, so this advances to the next healthy URL).
                        if _prio == PRIORITY_HOT and not _fetch_ok:
                            _wf = _make_warm_fetcher()
                            if _wf is not None:
                                try:
                                    positions = _wf.fetch_user_positions(borrower)
                                    _fetch_ok = True
                                    print(f"[POSITIONS] HOT {borrower[:10]}... cold 429 → warm pool OK")
                                except Exception as e_warm:
                                    _fetch_err = e_warm
                                    _warm_on_error(e_warm)  # cooldown URL on auth (1800s) or rate-limit (60s)
                                    print(f"[POSITIONS] HOT {borrower[:10]}... warm pool failed: {e_warm}")
                    # Try cold pool backup on other connection errors (e is in scope here — inside except)
                    if not _fetch_ok:
                        _e_str = str(e)
                        _is_conn_err = any(kw in _e_str for kw in _CONN_ERR_KEYWORDS)
                        if _is_conn_err:
                            try:
                                # Get a fresh w3 from pool (may be same or different provider)
                                positions = _adapters.get_adapter("aave").make_fetcher(_get_cold_w3()).fetch_user_positions(borrower)
                                _fetch_ok = True
                                print(f"[POSITIONS] RPC failover: cold pool used for {borrower[:10]}...")
                            except Exception as e2:
                                _fetch_err = e2
            if not _fetch_ok:
                # Multicall / RPC error — track failures per borrower but NEVER
                # mark inactive: RPC failure ≠ no debt. Marking inactive here was
                # the root cause of 1146 borrowers being wrongly evicted during the
                # March-29 429-storm. After 3 consecutive failures just skip this
                # session; refresh_worker will re-queue the borrower next cycle.
                # Audit33-B3: _state_lock protects against race between 3 worker threads.
                with _state_lock:
                    _fetch_failures[borrower] = _fetch_failures.get(borrower, 0) + 1
                    n_fail = _fetch_failures[borrower]
                    if n_fail >= 3:
                        _fetch_failures.pop(borrower, None)  # reset — retry next cycle
                # Fix 4 (BUG-89): for HOT positions failing aggregate3, try a direct
                # getUserAccountData call (single eth_call, no multicall3 batch). This bypasses
                # the b'\x00' aggregate3 failure and freshens liq_price_updated_at on the cached
                # Position so STALE_BLOCK in sniper_loop doesn't keep blocking the TX.
                if _prio == PRIORITY_HOT:
                    if _try_direct_hf_update(borrower):
                        _touch_position(borrower)
                        # FIX-VISIBILITY (2026-07-04): _fetch_err молча глотался при
                        # успешном фолбэке — причина деградации полного breakdown
                        # была невидима в логах.
                        print(f"[POSITIONS] {borrower[:10]}... full fetch failed "
                              f"({type(_fetch_err).__name__}: {str(_fetch_err)[:100]}) — direct fallback OK")
                        continue  # liq_price refreshed — skip normal error path
                if n_fail >= 3:
                    print(f"[POSITIONS] {borrower[:10]}... fetch failed {n_fail}x (RPC) — skipping this cycle")
                else:
                    print(f"[POSITIONS] {borrower[:10]}... fetch error ({n_fail}/3): {_fetch_err}")
                continue
            try:
                db.insert_pipeline_latency("positions_fetch", (time.time() - t_fetch) * 1000)
            except Exception:
                pass

            # Reset failure counter on successful fetch
            with _state_lock:
                _fetch_failures.pop(borrower, None)

            if not positions:
                # Skip if we already handled this borrower as inactive this session
                # (bootstrap may queue the same address multiple times).
                # Audit33-B3: _state_lock prevents TOCTOU race between 3 workers
                # that would cause double _check_missed_liquidation + double DB insert.
                with _state_lock:
                    if borrower in _inactive_seen:
                        # BUG-90: hf_batch re-adds inactive borrowers via add_position("PENDING")
                        # which calls _touch → _refresh_times refreshed. Without this call,
                        # WATCHDOG sees the re-added timestamp aging → CRITICAL noise.
                        _remove_from_health(borrower)
                        continue
                # F14: do NOT add to _inactive_seen here unconditionally.
                # We add below ONLY if the borrower has no active debt (true inactive).
                # Untracked-pair case must remain re-fetchable on next event.
                try:
                    was_liquidated = _check_missed_liquidation(borrower)
                    # Evict from watchlist so refresh_worker stops re-queuing this borrower
                    recent = db.get_recent_position(borrower)
                    if recent:
                        wl_remove(recent["collateral_symbol"], borrower)
                        idx_remove(recent["collateral_symbol"], borrower)
                    remove_borrower_from_all_debt_indices(borrower)
                    _remove_from_health(borrower)
                    _hf_det.remove_borrower(borrower)  # BUG-64-1: evict stale hf_history entry
                    # BUG-90: fetch_user_positions returns [] for two distinct cases:
                    #   A) Borrower truly repaid (no Aave debt) → mark_borrower_inactive is correct
                    #   B) Borrower switched to a pair we don't track (still has debt) → do NOT
                    #      mark inactive, or we'll miss them if they switch to a trackable pair.
                    # Distinguish by checking cached total_debt_usd from last hf_batch scan.
                    _br_row = db.get_borrower(borrower)
                    _blacklist, _why = _should_blacklist_on_empty_positions(_br_row)
                    if _blacklist:
                        db.mark_borrower_inactive(borrower)
                        with _state_lock:
                            _inactive_seen.add(borrower)  # F14: only when truly inactive
                    else:
                        print(f"[POSITIONS] {borrower[:10]}... {_why} — not blacklisting")
                    # Clear stale HF in positions table — prevents ghost positions from
                    # re-entering watchlist on next restart via get_near_liquidation_positions.
                    db.mark_positions_repaid(borrower)
                    global _inactive_repaid, _inactive_liquidated
                    if was_liquidated:
                        _inactive_liquidated += 1
                        # BUG-58-1a fix: clear predictive queue + set extended cooldown.
                        # Without this, sniper_loop fires predictive TX into already-liquidated
                        # position → not_liquidatable revert (observed 2026-04-26).
                        # predictive_queue removed (path C disabled)
                        try:
                            from services.receipt_collector import set_cooldown as _sc
                            _sc(borrower, 300)  # 5 min: position is dead, block all retries
                        except Exception:
                            pass
                    else:
                        _inactive_repaid += 1
                except Exception as _e:
                    print(f"[POSITIONS] inactive eviction error {borrower[:10]}...: {_e}")
                continue

            pos_data = positions[0]

            collateral_symbol = pos_data["collateral_symbol"]
            collateral_tokens = pos_data["collateral_tokens"]
            collateral_usd    = pos_data["collateral_usd"]
            debt_usd          = pos_data["debt_usd"]
            liq_bonus         = pos_data["liq_bonus"]
            hf                = pos_data["health_factor"]

            # Same-asset pairs (e.g. WETH collateral + WETH debt).
            # FIX-5.1: поддерживаемые пары (SAME_ASSET_SYMBOLS) проходят дальше —
            # fetcher уже выдал liq_price = P/hf (формула с ценовым триггером для них
            # невалидна), своп — round-trip через MULTI_HOP_PATHS, fire — только
            # sweeper-путём (гейт same_asset_needs_onchain в _try_execute_aio).
            # Неподдерживаемые (ARB/ARB и т.п.) — прежний skip:
            # BUG-SAME-ASSET: touch_position must be called here or WATCHDOG perpetually
            # flags same-asset positions as stale (infinite CRITICAL loop, no liq_price update).
            if (collateral_symbol == pos_data["debt_symbol"]
                    and not config.is_same_asset_pair(collateral_symbol, pos_data["debt_symbol"])):
                _touch_position(borrower)
                continue

            # liq_price is computed in aave_positions_fetcher using the HF-based formula:
            #   P_liq = P_A + total_debt × (1 - HF_aave) / (tokens_A × LT_A)
            #
            # liq_price < 0 means this asset alone cannot trigger liquidation
            # (position too healthy OR collateral too small relative to total debt).
            # liq_price > current_price means position is already liquidatable (HF < 1).
            liq_price      = pos_data.get("liq_price", 0.0)
            debt_liq_price = pos_data.get("debt_liq_price", 0.0)

            # Multi-collateral oracle lag guard.
            # When Chainlink oracle lags (e.g. WETH $1995 on Aave vs $2021 on CEX),
            # getUserAccountData returns hf < 1.0 → liq_price_oracle > current_price
            # → false-positive attack triggers. If execution_worker recently confirmed
            # HF ≥ 1.0 via pre-check, use that value to compute correct liq_price,
            # preventing the infinite detect→block→re-queue→detect cycle.
            if liq_price <= 0:
                # Formula gives liq_price ≤ 0: listed collateral alone cannot
                # trigger liquidation (real collateral is an unlisted asset, or
                # the listed portion is too small vs total debt).
                # Evict from watchlist and clear DB so bootstrap doesn't reload.
                wl_remove(collateral_symbol, borrower)
                idx_remove(collateral_symbol, borrower)
                remove_borrower_from_all_debt_indices(borrower)
                _remove_from_health(borrower)
                _hf_det.remove_borrower(borrower)  # BUG-64-1: evict stale hf_history entry
                # Set health_factor = 2.0 in DB so get_near_liquidation_positions
                # skips this borrower on restart (prevents endless re-queueing).
                db.mark_positions_repaid(borrower)
                # BUG-84-B (2026-05-18): missing inactive marking → hf_batch_worker re-adds
                # ghost borrowers on every scan. liq_price ≤ 0 means dust position (e.g.
                # HF=29.73, debt=$0.03) that breakdown correctly evicts but wasn't blacklisted.
                # Without mark_borrower_inactive: stays in active_borrowers table → hf_batch
                # rescans → re-adds to watchlist with liq_price_updated_at=0 → STALE_BLOCK loop.
                # Without _inactive_seen: HOT requeue from STALE_BLOCK triggers another breakdown
                # that hits the same liq_price ≤ 0 branch repeatedly (wasted RPC calls).
                db.mark_borrower_inactive(borrower)
                with _state_lock:
                    _inactive_seen.add(borrower)
                continue

            position = Position(
                collateral_amount=collateral_tokens,
                debt_amount=debt_usd,
                liq_price=liq_price,
                collateral_asset=pos_data["collateral_asset"],
                collateral_symbol=collateral_symbol,
                debt_asset=pos_data["debt_asset"],
                debt_symbol=pos_data["debt_symbol"],
                liq_bonus=liq_bonus,
                debt_liq_price=debt_liq_price,
            )
            # FIX-1: mark when liq_price was computed from on-chain data.
            # sniper_loop uses this to block fire if liq_price is stale (>60s).
            _now_bd = time.time()
            position.liq_price_updated_at = _now_bd
            position.liq_price_breakdown_at = _now_bd

            # FIX-2.1 (slow-sweeper): hf здесь — pos_data["health_factor"] из
            # getUserAccountData (authoritative). Новый Position теряет историю
            # onchain_hf_sub1_since старого объекта — переносим, чтобы требование
            # «HF<1 держится ≥2 блока» не сбрасывалось каждым breakdown'ом.
            _record_onchain_hf(position, hf, _now_bd)
            if hf < 1.0:
                _old_sw = get_positions(collateral_symbol).get(borrower)
                if (_old_sw is not None
                        and getattr(_old_sw, "onchain_hf_sub1_since", 0.0) > 0.0
                        and getattr(_old_sw, "onchain_hf", 0.0) < 1.0):
                    position.onchain_hf_sub1_since = _old_sw.onchain_hf_sub1_since
                # FIX-2.6: подтверждённый HF<1 → снять burn-cooldown (pending-verify).
                try:
                    from services.receipt_collector import confirm_still_liquidatable as _csl_bd
                    _csl_bd(borrower)
                except Exception:
                    pass

            # Improvement 3: ratio-based liq threshold for correlated pairs.
            # corr_ratio_liq = liq_price_usd / WETH_price_now
            # Gives the collateral/WETH ratio at which HF = 1.0. Invariant to ETH moves:
            # even if WETH price changes 10%, the ratio threshold stays constant.
            # Used by sniper_loop for more accurate trigger_reason classification.
            # Audit33-B5: use oracle price for anchor to match liq_price source (both Chainlink).
            # Mixing oracle liq_price with CEX anchor_price introduces 0.05-0.15% ratio bias.
            _debt_sym_for_anchor = pos_data.get("debt_symbol", "")
            if is_correlated_debt_pair(collateral_symbol, _debt_sym_for_anchor):
                # corr_ratio_liq = debt_tokens / (collateral_tokens × effective_LT) — the
                # PRICE-FREE token ratio. By construction corr_ratio_hf = (P_coll/P_anchor)/
                # corr_ratio_liq = collateral_usd×LT/debt_usd = on-chain HF, for BOTH
                # orientations, using LIVE prices at fire time.
                #
                # 2026-05-27 FIX: the previous formula (liq_price / oracle_anchor, and the
                # liq_price×debt_tokens/debt_usd variant) both bake in an LST USD price at
                # breakdown time. Right after a restart the LST price is stale (~WETH level)
                # until the rare wstETH_ETH ratio feed fires → corr_ratio_liq froze as garbage
                # (0xB1e1 WETH/wstETH: corr_ratio_hf=0.81 instead of 1.00, stuck because the
                # frozen value never recomputes correctly). Token-ratio form has NO price
                # dependency → immune to any oracle/spot LST staleness. effective_lt is the
                # E-Mode-aware portfolio LT (matches HF); corr LST pairs are usually in E-Mode.
                # corr_ratio_liq = liq_price × debt_tokens / total_debt_usd.
                # liq_price and total_debt_usd are BOTH derived from Aave's getUserAccountData
                # (liq_price = P_coll/HF, total_debt_usd = acc[1]) → mutually consistent and
                # NEVER use our LST USD price. By construction corr_ratio_hf = (P_coll/P_anchor)
                # / corr_ratio_liq = on-chain HF at fire time (live prices), portfolio-HF-correct
                # for multi-asset too. Immune to the LST-oracle staleness that froze garbage
                # corr_ratio_liq right after restart (0xB1e1 WETH/wstETH: 0.997→hf=0.81).
                # NOTE: the earlier per-leg debt_usd / D/(C×LT) variants were wrong — debt_usd
                # uses our (transiently stale) LST price; D/(C×LT) ignores other portfolio legs.
                _corr_debt_tokens = float(pos_data.get("debt_token_amount", 0.0) or 0.0)
                _corr_total_debt = float(pos_data.get("total_debt_usd", 0.0) or 0.0)
                if liq_price > 0 and _corr_debt_tokens > 0 and _corr_total_debt > 0:
                    position.corr_ratio_liq = liq_price * _corr_debt_tokens / _corr_total_debt
                else:
                    # Fallback (debt token amount / total unavailable): consistent oracle anchor.
                    from cache.price_cache import get_oracle_price as _get_oracle_price
                    _anchor_p = _get_oracle_price(_debt_sym_for_anchor) or _get_price(_debt_sym_for_anchor) or 0.0
                    if _anchor_p > 0 and liq_price > 0:
                        position.corr_ratio_liq = liq_price / _anchor_p

            position.debt_token_amount = float(pos_data.get("debt_token_amount", 0.0) or 0.0)
            position.debt_price_at_breakdown = float(pos_data.get("debt_price_at_breakdown", 0.0) or 0.0)
            position.volatile_debts = tuple(pos_data.get("volatile_debts", ()) or ())

            debt_symbol_pos = pos_data["debt_symbol"]

            debt_side_positions = _build_debt_side_positions(
                pos_data,
                collateral_symbol=collateral_symbol,
                collateral_tokens=collateral_tokens,
                liq_price=liq_price,
                liq_bonus=liq_bonus,
            )

            if hf < HF_WATCHLIST_THRESHOLD:
                if debt_usd >= 1.0:
                    remove_borrower_from_all_debt_indices(borrower)
                    # FIX-PC2: Preserve precomputed calldata from old Position before
                    # replacing it in watchlist. Every breakdown run creates a new Position
                    # with pre_computed_at=0 — if oracle lags (on-chain HF > ATTACK_WINDOW
                    # but CEX HF < ATTACK_WINDOW), precompute is skipped and calldata is lost.
                    # Carry over fields if: new pos has no precompute AND old pos does AND
                    # the calldata is fresh enough (< PRE_COMPUTE_TTL).
                    _spot_preserve = _get_price(collateral_symbol) or 0.0
                    _cex_hf_preserve = (_spot_preserve / liq_price) if (_spot_preserve > 0 and liq_price > 0) else 99.0
                    if _cex_hf_preserve < config.HF_ATTACK_WINDOW:
                        _old_positions = get_positions(collateral_symbol)
                        _old_pos = _old_positions.get(borrower)
                        if _old_pos is not None and _old_pos.pre_computed_at > 0:
                            _precompute_age = time.time() - _old_pos.pre_computed_at
                            from workers.sniper_state import PRE_COMPUTE_TTL as _PRE_COMPUTE_TTL
                            if _precompute_age < _PRE_COMPUTE_TTL:  # Audit33-B7: linked to sniper_loop constant
                                position.pre_profit            = _old_pos.pre_profit
                                position.pre_calldata          = _old_pos.pre_calldata
                                position.pre_swap_path         = _old_pos.pre_swap_path
                                position.pre_dtc_wei           = _old_pos.pre_dtc_wei
                                position.pre_mp_wei            = _old_pos.pre_mp_wei
                                position.pre_gas_mul           = _old_pos.pre_gas_mul
                                position.pre_computed_at       = _old_pos.pre_computed_at
                                position.pre_trigger_price     = _old_pos.pre_trigger_price
                                position.pre_debt_trigger_price = _old_pos.pre_debt_trigger_price
                                position.pre_debt_price        = _old_pos.pre_debt_price
                    # BUG-82-B: remove ghost entries from other collateral buckets.
                    # When primary collateral changes (e.g. ARB→WBTC), the old ARB
                    # entry from bootstrap persists and generates spurious fires.
                    _wl_remove_other_coll(borrower, keep_symbol=collateral_symbol)
                    # BUG-RACE-1: precompute BEFORE add_position so sniper never reads a
                    # position with stale pre_profit from FIX-PC2. Previously, the window
                    # between add_position (storing FIX-PC2's -999,999) and _precompute
                    # (updating to $38k in-place) caused SKIP_PROFIT on every oracle tick.
                    _spot_cex = _get_price(collateral_symbol) or 0.0
                    _cex_hf = (_spot_cex / liq_price) if (_spot_cex > 0 and liq_price > 0) else hf
                    if hf < config.HF_ATTACK_WINDOW or _cex_hf < config.HF_ATTACK_WINDOW:
                        _precompute_position(position, collateral_symbol, borrower, on_chain_hf=hf)
                    for debt_symbol_idx, debt_position in debt_side_positions:
                        debt_price = float(getattr(debt_position, "debt_price_at_breakdown", 0.0) or 0.0)
                        if debt_price > 0 and _compute_debt_hf(debt_position, debt_price) < HF_DEBT_WATCHLIST_THRESHOLD:
                            _precompute_position(debt_position, collateral_symbol, borrower, skip_presign=True, on_chain_hf=hf)
                    add_position(collateral_symbol, borrower, position)
                    index_position(collateral_symbol, borrower, position)
                    for debt_symbol_idx, debt_position in debt_side_positions:
                        add_position_by_debt(debt_symbol_idx, borrower, debt_position)
                    _touch_position(borrower)
                else:
                    # Debt repaid / dust — evict stale watchlist entry so hf_worker
                    # stops including this borrower in candidates and REFRESH stats
                    # stop showing misleading "ready(<1.0)" counts.
                    wl_remove(collateral_symbol, borrower)
                    idx_remove(collateral_symbol, borrower)
                    remove_borrower_from_all_debt_indices(borrower)
                    _remove_from_health(borrower)
                    _hf_det.remove_borrower(borrower)  # BUG-64-1: evict stale hf_history entry
                    _prev_hf.pop(borrower, None)  # Audit33-B8: prevent unbounded growth
                    # Also clear DB so REFRESH worker stops re-queuing this borrower
                    # (without this, dust positions loop forever: evict→re-queue→evict→…)
                    db.mark_positions_repaid(borrower)
                    # C2 fix: mark borrower inactive so deep scan (every 2h) stops
                    # re-queuing dust borrowers into positions_queue permanently.
                    db.mark_borrower_inactive(borrower)
                    # BUG FIX: skip upsert_borrower below — it would set is_active=1
                    # immediately after mark_borrower_inactive, re-activating dust positions
                    # and leaving 854+ false sub-1.0 HF borrowers "active" in DB.
                    continue
            elif debt_side_positions and debt_usd >= 1.0 and hf < HF_DEBT_WATCHLIST_THRESHOLD:
                # HF above collateral-side threshold but debt asset is volatile.
                # Track in debt-side index: if debt price rises, this borrower could
                # be liquidated before reaching the collateral watchlist threshold.
                wl_remove(collateral_symbol, borrower)
                idx_remove(collateral_symbol, borrower)
                remove_borrower_from_all_debt_indices(borrower)
                for debt_symbol_idx, debt_position in debt_side_positions:
                    add_position_by_debt(debt_symbol_idx, borrower, debt_position)
                    debt_price = float(getattr(debt_position, "debt_price_at_breakdown", 0.0) or 0.0)
                    if debt_price > 0 and _compute_debt_hf(debt_position, debt_price) < HF_DEBT_WATCHLIST_THRESHOLD:
                        _precompute_position(debt_position, collateral_symbol, borrower, skip_presign=True)
                _touch_position(borrower)
            else:
                # HF fully recovered — evict from all indices.
                wl_remove(collateral_symbol, borrower)
                idx_remove(collateral_symbol, borrower)
                remove_borrower_from_all_debt_indices(borrower)
                _remove_from_health(borrower)
                _hf_det.remove_borrower(borrower)  # BUG-64-1: evict stale hf_history entry
                _prev_hf.pop(borrower, None)  # Audit33-B8: prevent unbounded growth

            # Update borrower's last_hf in DB (hf_batch_worker only runs on bootstrap;
            # position_breakdown_worker is the recurring source of fresh Aave HF data).
            # Also stamp the HF-projection baseline (price at measurement) so admission
            # detection can project this borrower in-memory if its HF later rises >1.30.
            db.upsert_borrower(
                borrower, hf=hf, debt_usd=debt_usd, coll_usd=collateral_usd,
                coll_price=(_get_price(collateral_symbol) or None),
                debt_price=(_get_price(pos_data["debt_symbol"]) or None),
            )

            # Persist position to DB (skip dust — already marked repaid above)
            if debt_usd >= 1.0:
                db.upsert_position(borrower, {
                    "collateral_asset":  pos_data["collateral_asset"],
                    "collateral_symbol": collateral_symbol,
                    "collateral_tokens": collateral_tokens,
                    "collateral_usd":    collateral_usd,
                    "debt_asset":        pos_data["debt_asset"],
                    "debt_symbol":       pos_data["debt_symbol"],
                    "debt_usd":          debt_usd,
                    "liq_price":         liq_price,
                    "liq_bonus":         liq_bonus,
                    "health_factor":     hf,
                    "debt_liq_price":    debt_liq_price,  # BUG-7 fix: persist for warm restart
                })

            # Log only positions near liquidation, and only when HF changed meaningfully
            if hf < HF_WATCHLIST_THRESHOLD:
                prev_hf = _prev_hf.get(borrower)
                hf_changed = prev_hf is None or abs(hf - prev_hf) >= 0.003
                _prev_hf[borrower] = hf
                if hf_changed:
                    dist_pct = (1 - hf) * 100
                    change_str = f" Δ{hf - prev_hf:+.3f}" if prev_hf is not None else " new"
                    print(
                        f"[POSITIONS] {borrower} "
                        f"{collateral_symbol}/{pos_data['debt_symbol']} "
                        f"HF={hf:.3f}{change_str} "
                        f"liq=${liq_price:,.4f} ({dist_pct:+.1f}%) "
                        f"debt=${debt_usd:,.0f}"
                    )
