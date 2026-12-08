"""
Compound trigger gate (Phase B / B9, 2026-06-17) — production, oracle-confirmed.

Seam 3 of CompoundAdapter. Reuses the protocol-agnostic hot-path primitives (try_claim,
operator_pool nonce isolation, _fire_async_coro multi-path broadcast, kill-switch) — only
the TRIGGER + calldata target differ from Aave.

Trigger doctrine (production, mirrors Aave's oracle gate):
  Comet reads the SAME Chainlink feeds the engine already tracks. So the authoritative
  "is liquidatable" signal is: the on-chain-CONFIRMED Chainlink price (oracle_price_cache,
  ws_lead ≤ 0 via oracle_tx_worker) makes the in-memory Comet HF < 1.0. We recompute that
  HF live from the cached colls_breakdown × oracle prices (compute_live_hf) — no per-fire
  RPC, real-time. Two fire paths:
    (1) ORACLE  — oracle-confirmed live HF < 1.0  (primary, real-time)
    (2) SWEEPER — fresh on-chain isLiquidatable from the refresh worker (pos.onchain_hf<1),
                  with a live-HF sanity check so a recovered price can't fire a stale flag.
The calldata is precomputed by the refresh worker (presign-equivalent); the gate signs it
(rebuilding only if stale). Signs with this protocol's DEDICATED operator wallet, to this
protocol's contract (adapter.contract_address = FlashLiquidatorProtocol 0x605E4269…).
"""

from __future__ import annotations

import time

import config
from cache import comet_price_cache as _cpx
from cache import compound_record_cache as _crec
from cache import operator_pool as _op_pool
from cache.execution_state import clear_execution, is_executing, try_claim
from cache.position_cache import safe_age
from cache.price_cache import (
    get_oracle_price as _get_oracle_price,
    get_price as _get_price,
    get_ws_lead_ms as _get_ws_lead_ms,
    is_oracle_persisting as _is_oracle_persisting,
)
from core.execution_paths import EXEC_PATH_PROTOCOL_COMPOUND
from core.gates.safety_floor import SafetyGateFloor as _SafetyGateFloor
from config import CHAIN_ID, GAS_MULTIPLIER_ATTACK
from services.compound_positions_fetcher import (
    _DEFAULT_STORE_FRONT_PRICE_FACTOR,
    _LIQUIDATE_COLLATERAL_FACTORS,
    compute_live_hf,
)
from services.receipt_collector import get_cooldowns as _get_cooldowns
from workers.sniper_broadcast import _fire_async_coro

# Sweeper fast-path: how old the refresh worker's on-chain isLiquidatable may be
# (HOT tier refreshes every 30 s → allow a little over that).
_SWEEPER_MAX_AGE_SEC = float(getattr(config, "COMPOUND_SWEEPER_MAX_AGE_SEC", 35.0))
# Precomputed calldata is reused if younger than this, else rebuilt at fire.
_PRECALLDATA_MAX_AGE_SEC = float(getattr(config, "COMPOUND_PRECALLDATA_MAX_AGE_SEC", 30.0))
_GAS_SINGLE, _GAS_PER_EXTRA, _GAS_CAP = 800_000, 250_000, 2_500_000

# B9-FIX (post first live revert NotLiquidatable 0xddeb79ba, 2026-06-17):
#   (1) execution-threshold margin — fire only when Comet HF < this (mirrors Aave's
#       HF_EXECUTION_THRESHOLD=0.9997), never flat < 1.0 with zero buffer.
_HF_EXEC_THRESHOLD = float(getattr(config, "COMPOUND_HF_EXECUTION_THRESHOLD", 0.9997))
#   (3) authoritative on-chain isLiquidatable() confirm immediately before firing.
_ONCHAIN_CONFIRM = bool(getattr(config, "COMPOUND_ONCHAIN_CONFIRM", True))
_CONFIRM_TIMEOUT_S = float(getattr(config, "COMPOUND_CONFIRM_TIMEOUT_MS", 250.0)) / 1000.0
# CONFIRM-ALWAYS (2026-06-22, 2nd live NotLiquidatable revert 0xddeb79ba on 0x879B3270…):
#   The old floor skipped the on-chain confirm for any model HF below it ("deep-sub-1 is
#   unambiguously liquidatable"). That assumption is FALSE under a stale record: the ORACLE
#   path prices stale balances (OBS tier refreshes only every 1800s) with a live oracle, so
#   a position that already healed/shrank can show an arbitrarily deep fake HF. The reverted
#   fire showed model HF=0.9941 / profit=$683 while the real position was HF≈1.0023 / $8.4k —
#   an ~80bps gap, far beyond the few-bps feed/precision band the floor assumed. Comet itself
#   is the only authority, so the confirm now runs on EVERY fire regardless of depth. Cost is
#   ~34ms fail-open on a fast endpoint — cheap next to every false fire being a wasted
#   revert + nonce/cooldown churn.
_CONFIRM_HF_FLOOR = float(getattr(config, "COMPOUND_ONCHAIN_CONFIRM_HF_FLOOR", 0.995))  # retained for ref; no longer bypasses

# Dedicated confirm fetcher: FAST low-latency Base RPC endpoint with a tight
# timeout — NOT the ~1s scan cold pool, which would stall the fire. skip_throttle: no slot wait.
_confirm_fetcher = None


def _get_confirm_fetcher():
    global _confirm_fetcher
    if _confirm_fetcher is None:
        from web3 import Web3
        from services.compound_positions_fetcher import CompoundPositionsFetcher
        url = config.RPC_NATIVE or (config.RPC_WARM if isinstance(config.RPC_WARM, str) else "")
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": _CONFIRM_TIMEOUT_S}))
        _confirm_fetcher = CompoundPositionsFetcher(w3, skip_throttle=True)
    return _confirm_fetcher


def _comet_basis_price_fn(now: float):
    """B9-FIX (2): price each symbol in COMET'S OWN feed basis (what isLiquidatable prices
    against) by rebasing the real-time oracle reading with the cached comet/ours ratio —
    real-time reactivity, Comet-accurate magnitude. Falls back to the raw oracle price when
    no fresh basis ratio exists (so a cold cache never blinds the gate)."""
    def _fn(sym):
        return _cpx.comet_basis_price(sym, _get_oracle_price(sym), now)
    return _fn


def _estimate_profit_usd(record: dict) -> float:
    sfp = float(record.get("store_front_price_factor", _DEFAULT_STORE_FRONT_PRICE_FACTOR))
    colls = record.get("colls_breakdown", {}) or {}
    debt_usd = float(record.get("debt_usd", 0.0) or 0.0)
    gross = sum(float(info.get("value_usd", 0.0)) * sfp *
                (1.0 - float(info.get("lcf", _LIQUIDATE_COLLATERAL_FACTORS.get(sym, 0.80))))
                for sym, info in colls.items())
    flash_fee = debt_usd * float(getattr(config, "FLASH_LOAN_FEE_RATE", 0.0009))
    return gross - flash_fee - 0.20


def _gas_limit_for(record: dict) -> int:
    min_usd = float(getattr(config, "COMPOUND_MULTI_MIN_PER_ASSET_USD", 500.0))
    n = sum(1 for info in (record.get("colls_breakdown", {}) or {}).values()
            if float(info.get("value_usd", 0.0)) >= min_usd)
    if getattr(config, "COMPOUND_MULTI_LIQ_ENABLED", True) and n >= 2:
        return min(_GAS_SINGLE + _GAS_PER_EXTRA * (min(n, 5) - 1), _GAS_CAP)
    return _GAS_SINGLE


async def try_execute_compound(
    adapter, borrower, pos, coll_symbol, debt_symbol, price, hf,
    t_wake, account, contract_addr, effective_min_profit, effective_drift_max,
    *, operator=None, is_debt_side=False, oracle_confirmed=False, **kwargs,
) -> bool:
    """Compound gate chain. Returns True iff a TX was broadcast."""
    now = time.time()

    if is_executing(borrower):
        return False
    cd = _get_cooldowns().get(borrower, 0.0)
    if cd and cd > now:
        return False
    record = _crec.get(borrower)
    if record is None:
        return False

    dom = record.get("collateral_symbol", coll_symbol)

    # ── (1) ORACLE path: oracle-confirmed live Comet HF < threshold ─────────────
    # B9-FIX (2): HF priced in Comet's OWN feed basis, not the Aave aggregators.
    hf_oracle = compute_live_hf(record, _comet_basis_price_fn(now))
    _ws_lead = _get_ws_lead_ms(dom)
    _oracle_onchain = (_ws_lead is not None and _ws_lead <= 0)
    # B9-FIX (1): require a margin (Comet HF < 0.9997), never flat < 1.0.
    # 2026-06-28: block ORACLE fires during sentinel_persist — Comet's own oracle (composite
    # WBTC/BTC×BTC/USD, distinct from Chainlink WBTC/USD) lags Chainlink by 1–2 rounds,
    # so our model can show HF<1 while Comet.isLiquidatable=False until the next Chainlink
    # round propagates through. SWEEPER path is unaffected (its onchain_hf is from Comet itself).
    _persisting = _is_oracle_persisting(dom)
    # FIX-GATE12-STALE-LIQ (2026-06-30): dynamic buffer against stale liq_price in HF calculation.
    # Same issue as Aave: hf_oracle computed with cached price on stale position (5-6s old).
    # If pos_age > 5s, require stricter buffer (0.99917 vs 0.9997).
    _liq_age = safe_age(getattr(pos, 'liq_price_updated_at', 0.0), now=now)  # FIX-NEVER-INF: ts=0 → stale → строгий порог
    _hf_threshold = 0.99917 if _liq_age > 5.0 else _HF_EXEC_THRESHOLD
    fire_oracle = (hf_oracle is not None and hf_oracle < _hf_threshold
                   and _oracle_onchain and not _persisting)

    # ── (2) SWEEPER path: fresh on-chain isLiquidatable from the refresh worker ──
    onchain_hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
    onchain_age = safe_age(getattr(pos, "onchain_hf_at", 0.0), now=now, never=1e9)
    # live HF (any available price) sanity-check so a recovered price can't fire a stale flag
    hf_live_any = hf_oracle if hf_oracle is not None else compute_live_hf(record, _get_price)
    fire_sweeper = (0.0 < onchain_hf < 1.0 and onchain_age <= _SWEEPER_MAX_AGE_SEC
                    and (hf_live_any is None or hf_live_any < 1.01))

    if not (fire_oracle or fire_sweeper):
        if _persisting and hf_oracle is not None and hf_oracle < _HF_EXEC_THRESHOLD and _oracle_onchain:
            print(f"[COMPOUND_GATE] oracle_persist block {borrower[:10]} "
                  f"(hf_model={hf_oracle:.4f}, waiting next round)")
        return False
    trigger_hf = hf_oracle if fire_oracle else onchain_hf
    trigger_reason = "compound_oracle" if fire_oracle else "compound_sweeper"

    # ── SHARED SAFETY FLOOR (core.gates) ────────────────────────────────────────
    # Universal gates the thin Compound gate alone lacks: circuit-breaker (Gate 0②) +
    # warm-up + price-seeded/fresh+sane (Gate 12b) + stale (Gate 9). Catches the cold-start
    # false-HF class (incident 2026-06-17: WETH read ~$1 → healthy positions look 1000×
    # underwater → fire burst). Aave never reaches here. Price gates apply to sweeper too
    # (its onchain_hf can be derived from a cold-start false record).
    _price_syms = list((record.get("colls_breakdown") or {}).keys())
    _ds = record.get("debt_symbol")
    if _ds and _ds not in _price_syms:
        _price_syms.append(_ds)
    _floor = _SafetyGateFloor.check(
        adapter, borrower, pos, price_symbols=_price_syms,
        is_sweeper=fire_sweeper, now=now,
    )
    if not _floor.ok:
        print(f"[COMPOUND_GATE] safety floor blocked {borrower[:10]} "
              f"({_floor.reason}, hf={trigger_hf:.4f}, {trigger_reason})")
        return False

    # ── economic guard (hard backstop = on-chain min_profit_wei in the calldata) ─
    est_profit = _estimate_profit_usd(record)
    min_profit = max(float(effective_min_profit or 0.0),
                     float(getattr(config, "COMPOUND_MIN_PROFIT_USD", 3.0)))
    if est_profit < min_profit:
        return False

    if operator is None:
        return False

    # ── calldata: precomputed (presign) if fresh, else rebuild ──────────────────
    calldata = record.get("pre_calldata")
    if not calldata or safe_age(record.get("pre_calldata_at", 0.0), now=now, never=1e9) > _PRECALLDATA_MAX_AGE_SEC:
        try:
            calldata = adapter.build_liquidation(record, borrower)
        except Exception as e:
            print(f"[COMPOUND_GATE] build_calldata error {borrower[:10]}: {e}")
            return False
    if not calldata:
        return False

    target_addr = adapter.contract_address
    gas_limit = _gas_limit_for(record)

    # ── (3) B9-FIX: authoritative on-chain Comet.isLiquidatable() confirm ────────
    # Comet itself decides — so a model/feed mismatch (or a stale record) can never produce a
    # NotLiquidatable() (0xddeb79ba) revert. CONFIRM-ALWAYS (2026-06-22): runs on EVERY fire,
    # at any depth — the old floor bypass let a stale-record fake-deep HF (0.9941, real ≈1.0023)
    # skip it and revert. Fast RPC read (~38ms, 250ms timeout), fail-CLOSED on error/timeout:
    # 2026-06-28 incident (Arbitrum v3) — RPC RemoteDisconnect at fire moment → is_liq=None →
    # old fail-OPEN passed the gate → fired anyway → 0xddeb79ba revert. RPC blip = skip this tick (position
    # stays in watchlist, retried next wake). Better than a wasted nonce+revert on every outage.
    if _ONCHAIN_CONFIRM:
        try:
            is_liq = _get_confirm_fetcher().is_liquidatable_now(borrower, record.get("market_name"))
        except Exception:
            is_liq = None
        if not is_liq:
            _confirm_reason = (
                "onchain isLiquidatable=False" if is_liq is False else "confirm RPC error/timeout"
            )
            print(f"[COMPOUND_GATE] {_confirm_reason} → skip {borrower[:10]} "
                  f"(hf_model={trigger_hf:.4f}, {trigger_reason})")
            return False

    if not try_claim(borrower):
        return False
    nonce = _op_pool.allocate_nonce_for(operator)
    if nonce < 0:
        clear_execution(borrower)
        return False

    try:
        from cache.gas_cache import get_fire_gas_price_wei as _fire_gas
        gas_price_wei = _fire_gas(GAS_MULTIPLIER_ATTACK)
        tx = {
            "to": target_addr, "data": calldata,
            "gas": gas_limit, "gasPrice": gas_price_wei,
            "nonce": nonce, "chainId": CHAIN_ID,
        }
        signed = operator.sign_transaction(tx)
        raw_tx = bytes(signed.raw_transaction)

        if config.SNIPER_DRY_RUN:
            _op_pool.reset_nonce_for(operator, nonce)
            clear_execution(borrower)
            print(f"[DRY_RUN] FIRE compound {borrower[:10]}... hf={trigger_hf:.4f} "
                  f"({trigger_reason}) est_profit=${est_profit:.2f} → {target_addr[:10]}… "
                  f"[{EXEC_PATH_PROTOCOL_COMPOUND}]")
            return True

        t_send = time.time()
        oracle_price_at_send = _get_oracle_price(dom) or _get_price(dom)
        liq_price_at_send = float(getattr(pos, "liq_price", 0.0) or 0.0)
        oracle_gate_ratio = (oracle_price_at_send / liq_price_at_send
                             if oracle_price_at_send and liq_price_at_send > 0 else None)
        liq_price_age_s = safe_age(getattr(pos, "liq_price_updated_at", 0.0), now=now, never=0.0)

        await _fire_async_coro(
            raw_tx, borrower, est_profit, trigger_hf,
            t_send, t_wake, coll_symbol, debt_symbol,
            EXEC_PATH_PROTOCOL_COMPOUND, 0.0, 0.0, nonce,
            oracle_price_at_send, liq_price_at_send, oracle_gate_ratio,
            debt_to_cover_usd=float(record.get("debt_usd", 0.0) or 0.0),
            liq_bonus=float(record.get("liq_bonus", 0.05) or 0.05),
            liq_price_age_s=liq_price_age_s,
            trigger_reason=trigger_reason,
            pre_event=False,
            operator_address=operator.address,
        )
        return True
    except Exception as e:
        print(f"[COMPOUND_GATE] sign/fire error {borrower[:10]}: {e}")
        if nonce >= 0:
            _op_pool.reset_nonce_for(operator, nonce)
        clear_execution(borrower)
        return False
