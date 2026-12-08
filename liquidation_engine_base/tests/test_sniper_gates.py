"""
test_sniper_gates.py — _try_execute_aio gate chain (async hot path).

Покрывает:
  - Gate 0:  executing, revert_blocked, cooldown
  - Size:    debt_amount bounds
  - Profit:  effective_min_profit filter
  - Gate 6:  stale pre_calldata (PRE_COMPUTE_TTL exceeded)
  - Gate 7:  no precompute at all
  - Gate 8:  price drift on debt token
  - Gate 9:  stale liq_price (LIQ_PRICE_MAX_AGE_SEC exceeded)
  - Gate 12: oracle price ≥ liq_price → not liquidatable
  - Gate 12b: oracle_price_unconfirmed (HTTP confirms higher price)
  - Claim:   try_claim = False → race_lost
  - Happy path: all gates open, DRY_RUN → True
  - Fire path: dry_run=False → _fire_async_coro called
  - _candidate_score: profit/velocity/proximity priority
  - sweep_gate_state_caches: evicts old entries
  - _is_pre_event_disabled: kill switch logic
"""

import os
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from conftest import (
    ACCOUNT,
    BORROWER,
    COLL_SYMBOL,
    CONTRACT_ADDR,
    DEBT_SYMBOL,
    LIQ_PRICE,
    ORACLE_PRICE,
    gates_open,
    make_position,
    run,
)

pytestmark = pytest.mark.unit


# ── Async call helper ─────────────────────────────────────────────────────────

async def _call_aio(
    pos=None,
    *,
    price: float = ORACLE_PRICE,
    hf: float = 0.999,
    effective_min_profit: float = 0.0,
    is_debt_side: bool = False,
) -> bool:
    """_try_execute_aio без собственных патчей — для тестов, которые сами открывают
    gates_open(...) и проверяют его моки. Вложенный gates_open() из _run_aio с дефолтом
    dry_run=True перекрывал внешний dry_run=False и подменял _fire_async_coro своим моком."""
    from workers.sniper_gates import _try_execute_aio
    if pos is None:
        pos = make_position()
    return await _try_execute_aio(
        BORROWER, pos, COLL_SYMBOL, DEBT_SYMBOL,
        price, hf, time.time(),
        ACCOUNT, CONTRACT_ADDR, effective_min_profit,
        is_debt_side=is_debt_side,
    )


async def _run_aio(
    pos=None,
    *,
    price: float = ORACLE_PRICE,
    hf: float = 0.999,
    effective_min_profit: float = 0.0,
    is_debt_side: bool = False,
    **gate_kw,
) -> bool:
    with gates_open(**gate_kw):
        return await _call_aio(
            pos, price=price, hf=hf,
            effective_min_profit=effective_min_profit, is_debt_side=is_debt_side,
        )


def _run(*args, **kwargs) -> bool:
    return run(_run_aio(*args, **kwargs))


# ── Gate 0: execution guards ──────────────────────────────────────────────────

class TestGate0:
    def test_is_executing_blocks(self):
        assert _run(is_executing_val=True) is False

    def test_revert_blocked_blocks(self):
        assert _run(is_revert_blocked_val=True) is False

    def test_cooldown_blocks(self):
        assert _run(cooldowns={BORROWER: time.time() + 60}) is False

    def test_expired_cooldown_passes(self):
        assert _run(cooldowns={BORROWER: time.time() - 1}) is True

    def test_no_guards_passes(self):
        assert _run() is True


# ── Size filter ───────────────────────────────────────────────────────────────

class TestSizeFilter:
    def test_debt_below_min_blocks(self):
        from config import MIN_DEBT_USD
        pos = make_position(debt_amount=MIN_DEBT_USD * 0.5)
        assert _run(pos=pos) is False

    def test_debt_at_min_passes(self):
        from config import MIN_DEBT_USD
        pos = make_position(debt_amount=MIN_DEBT_USD)
        assert _run(pos=pos) is True

    def test_normal_debt_passes(self):
        assert _run(pos=make_position(debt_amount=50_000.0)) is True


# ── Profit filter ─────────────────────────────────────────────────────────────

class TestProfitFilter:
    def test_profit_below_min_blocks(self):
        pos = make_position(pre_profit=5.0)
        assert _run(pos=pos, effective_min_profit=10.0) is False

    def test_profit_equal_min_passes(self):
        pos = make_position(pre_profit=10.0)
        assert _run(pos=pos, effective_min_profit=10.0) is True

    def test_zero_min_profit_always_passes(self):
        pos = make_position(pre_profit=0.01)
        assert _run(pos=pos, effective_min_profit=0.0) is True


# ── Gate 6: stale pre-compute ─────────────────────────────────────────────────

class TestGate6:
    def test_stale_precompute_blocks(self):
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        with patch.object(__import__("config"), "HF_ATTACK_WINDOW", 0.0):
            result = _run(pos=pos)
        assert result is False

    def test_fresh_precompute_passes(self):
        pos = make_position(pre_computed_at=time.time() - 10)
        assert _run(pos=pos) is True


# ── Gate 7: no pre-compute at all ────────────────────────────────────────────

class TestGate7:
    def test_no_precompute_blocks(self):
        pos = make_position()
        pos.pre_computed_at = 0
        with patch.object(__import__("config"), "HF_ATTACK_WINDOW", 0.0):
            result = _run(pos=pos)
        assert result is False


# ── Gate 8: debt price drift ─────────────────────────────────────────────────

class TestGate8:
    """
    DEBT_SYMBOL default = "USDC" (stablecoin). P5 fix skips drift check for stablecoins,
    so tests that verify drift blocking must use a non-stablecoin debt.
    FIX-5.1: раньше хелпер передавал WETH как coll И debt — с появлением same-asset
    пар такой вызов блокируется гейтом same_asset_needs_onchain ДО Gate 8.
    _run_weth_debt() теперь использует ARB (волатильный, не corr, не same-asset).
    """

    def setup_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)

    def teardown_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)

    @staticmethod
    def _run_weth_debt(pos=None, *, price: float = ORACLE_PRICE, hf: float = 0.999,
                       pre_debt_price: float = 1.0, **gate_kw) -> bool:
        """Run gate chain with ARB debt (non-stablecoin) so drift check is active."""
        import asyncio
        from workers.sniper_gates import _try_execute_aio
        if pos is None:
            pos = make_position(debt_symbol="ARB", pre_debt_price=pre_debt_price)
        async def _inner():
            with gates_open(**gate_kw):
                return await _try_execute_aio(
                    BORROWER, pos, "WETH", "ARB",
                    price, hf, time.time(),
                    ACCOUNT, CONTRACT_ADDR, 0.0,
                )
        return asyncio.run(_inner())

    # ── Existing behaviour (unchanged) ─────────────────────────────────────
    def test_zero_pre_debt_price_bypasses_drift_check(self):
        pos = make_position(pre_debt_price=0.0)
        assert _run(pos=pos) is True

    def test_small_drift_within_max_passes(self):
        pos = make_position(pre_debt_price=ORACLE_PRICE)
        assert _run(pos=pos) is True

    # ── P1+P2 fix: HOT requeue after price_drift block ──────────────────────
    def test_large_debt_drift_blocks(self):
        # ARB debt: pre=1.0, current=ORACLE_PRICE → drift=(1799-1)/1 >> 2% → block
        assert self._run_weth_debt(pre_debt_price=1.0) is False

    def test_large_debt_drift_triggers_requeue(self):
        from workers import sniper_gates as sg
        self._run_weth_debt(pre_debt_price=1.0)
        assert BORROWER in sg._stale_requeue_last, \
            "P1+P2 fix: price_drift skip must set _stale_requeue_last to trigger fresh precompute"

    def test_price_drift_skip_count(self):
        from workers import sniper_gates as sg
        sg._skip_counts.clear()
        self._run_weth_debt(pre_debt_price=1.0)
        assert sg._skip_counts.get("price_drift", 0) >= 1

    # ── P5 fix: stablecoin debt skips drift check ────────────────────────────
    def test_stablecoin_debt_skips_drift_check(self):
        # USDC debt: pre_debt_price=1.0, get_price returns 1799 (>> 2% drift).
        # Gate 8 must skip for stablecoins. Set debt_price_at_breakdown=ORACLE_PRICE
        # to neutralise Gate 13 (which checks the same drift via oracle, 0.1% threshold).
        pos = make_position(pre_debt_price=1.0)
        pos.debt_price_at_breakdown = ORACLE_PRICE
        assert _run(pos=pos) is True, \
            "P5 fix: stablecoin debt must skip gate 8 even when get_price >> 1.0"

    def test_stablecoin_no_requeue(self):
        from workers import sniper_gates as sg
        pos = make_position(pre_debt_price=1.0)
        pos.debt_price_at_breakdown = ORACLE_PRICE
        _run(pos=pos)
        assert BORROWER not in sg._stale_requeue_last, \
            "P5 fix: stablecoin gate 8 skip must not enqueue requeue"


# ── Gate 9: stale liq_price ───────────────────────────────────────────────────

class TestGate9:
    def setup_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)
        sg._stale_first_seen.pop(BORROWER, None)

    def teardown_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)
        sg._stale_first_seen.pop(BORROWER, None)

    def test_stale_liq_price_blocks(self):
        from workers.sniper_state import LIQ_PRICE_MAX_AGE_SEC
        pos = make_position(liq_price_updated_at=time.time() - (LIQ_PRICE_MAX_AGE_SEC + 60))
        result = _run(pos=pos)
        assert result is False

    def test_fresh_liq_price_passes(self):
        pos = make_position(liq_price_updated_at=time.time() - 10)
        assert _run(pos=pos) is True

    def test_stale_increments_skip_count(self):
        from workers.sniper_state import LIQ_PRICE_MAX_AGE_SEC
        from workers import sniper_gates as sg
        sg._skip_counts.clear()
        pos = make_position(liq_price_updated_at=time.time() - (LIQ_PRICE_MAX_AGE_SEC + 60))
        _run(pos=pos)
        assert sg._skip_counts.get("stale_liq_price", 0) >= 1


# ── Gate 12: oracle gate (collateral USD) ─────────────────────────────────────

class TestGate12:
    def test_oracle_clearly_above_liq_blocks(self):
        pos = make_position(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=LIQ_PRICE * 1.02) is False

    def test_oracle_clearly_below_liq_passes(self):
        pos = make_position(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=ORACLE_PRICE) is True

    def test_oracle_none_blocks(self):
        pos = make_position(liq_price=LIQ_PRICE)

        async def _inner():
            from workers.sniper_gates import _try_execute_aio
            with gates_open(oracle_price=None):
                return await _try_execute_aio(
                    BORROWER, pos, COLL_SYMBOL, DEBT_SYMBOL,
                    0.0, 0.999, time.time(),
                    ACCOUNT, CONTRACT_ADDR, 0.0,
                )

        assert run(_inner()) is False


# ── Gate 12b: oracle_price_unconfirmed ────────────────────────────────────────

class TestGate12b:
    def test_http_confirmed_above_liq_blocks(self):
        pos = make_position(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=ORACLE_PRICE, last_http_confirmed_price=LIQ_PRICE + 5) is False

    def test_http_confirmed_zero_blocks(self):
        # FIX-2.2: позитивное подтверждение — незасеянная confirmed-цена (0.0)
        # блокирует fire. До фикса гейт был negative-only (блок только при
        # confirmed ВЫШЕ liq) → выстрелы по чистому WS/CEX → 86% ревертов
        # inclusion<0 на проливе 06-05.
        assert _run(last_http_confirmed_price=0.0) is False

    def test_http_confirmed_below_oracle_passes(self):
        pos = make_position(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=ORACLE_PRICE, last_http_confirmed_price=ORACLE_PRICE - 10) is True


# ── FIX-2.1 slow-sweeper ──────────────────────────────────────────────────────

def _make_sweeper_pos(**kw):
    """Position с подтверждённым on-chain HF<1 (sweeper-eligible)."""
    now = time.time()
    pos = make_position(**kw)
    pos.onchain_hf = 0.98
    pos.onchain_hf_at = now - 1.0
    pos.onchain_hf_sub1_since = now - 5.0   # > SWEEPER_MIN_SUB1_AGE_SEC (4.0 on Base, was 0.5 on Arbitrum)
    return pos


class TestSweeperConfirmed:
    def test_eligible(self):
        from workers.sniper_gates import _sweeper_confirmed
        assert _sweeper_confirmed(_make_sweeper_pos()) is True

    def test_stale_measurement_not_eligible(self):
        from workers.sniper_gates import _sweeper_confirmed
        pos = _make_sweeper_pos()
        pos.onchain_hf_at = time.time() - 60.0   # > SWEEPER_HF_MAX_AGE_SEC (15)
        assert _sweeper_confirmed(pos) is False

    def test_sub1_too_fresh_not_eligible(self):
        # HF<1 должен держаться ≥2 блока (4.0s на Base) — первый замер не стреляет.
        from workers.sniper_gates import _sweeper_confirmed
        pos = _make_sweeper_pos()
        pos.onchain_hf_sub1_since = time.time() - 0.1
        assert _sweeper_confirmed(pos) is False

    def test_hf_above_one_not_eligible(self):
        from workers.sniper_gates import _sweeper_confirmed
        pos = _make_sweeper_pos()
        pos.onchain_hf = 1.01
        assert _sweeper_confirmed(pos) is False

    def test_no_measurement_not_eligible(self):
        from workers.sniper_gates import _sweeper_confirmed
        assert _sweeper_confirmed(make_position()) is False


class TestSweeperBypass:
    def test_sweeper_bypasses_unconfirmed_oracle(self):
        # FIX-2.2 блокирует fire без confirmed-цены; sweeper (on-chain HF<1
        # подтверждён) — единственный путь мимо: getUserAccountData authoritative.
        assert _run(pos=_make_sweeper_pos(), last_http_confirmed_price=0.0) is True

    def test_sweeper_bypasses_ws_lead_hard_block(self):
        assert _run(pos=_make_sweeper_pos(), ws_lead_ms=5000.0) is True

    def test_sweeper_bypasses_oracle_above_liq(self):
        # Кривой liq_price у multi-collateral: USD-прокси говорит «не ликвидируема»,
        # on-chain HF<1 — истина (кейс rETH: 4.5 мин hf<1 без выстрела).
        pos = _make_sweeper_pos(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=LIQ_PRICE * 1.02) is True

    def test_non_sweeper_still_blocked_above_liq(self):
        pos = make_position(liq_price=LIQ_PRICE)
        assert _run(pos=pos, oracle_price=LIQ_PRICE * 1.02) is False

    def test_sweeper_does_not_bypass_stale_liq_price(self):
        # Экономические гейты сохраняются: Gate 9 (stale liq_price) блокирует
        # и sweeper-позиции (calldata/dtc построены на breakdown-данных).
        from workers.sniper_state import LIQ_PRICE_MAX_AGE_SEC
        pos = _make_sweeper_pos(
            liq_price_updated_at=time.time() - (LIQ_PRICE_MAX_AGE_SEC + 60)
        )
        assert _run(pos=pos) is False


class TestPreEventBackoffThreshold:
    def test_n_bad_is_three(self):
        # FIX-2.4: 1→3 — лучший путь (6.7% hit rate) не выключается после
        # первого раннего реверта.
        from cache import pre_event_state as pes
        assert pes._N_BAD == 3

    def test_two_reverts_no_backoff_third_trips(self):
        from cache import pre_event_state as pes
        b = "0xTESTBACKOFF"
        pes._bad_count.pop(b, None)
        pes._backoff_until.pop(b, None)
        pes.record_revert(b, -300.0)
        pes.record_revert(b, -300.0)
        assert pes.is_blocked(b) is False
        pes.record_revert(b, -300.0)
        assert pes.is_blocked(b) is True
        pes.record_success(b)   # cleanup


# ── Claim gate ────────────────────────────────────────────────────────────────

class TestClaimGate:
    def test_race_lost_blocks(self):
        assert _run(claim_result=False) is False

    def test_claim_succeeds_passes(self):
        assert _run(claim_result=True) is True


# ── Happy path ────────────────────────────────────────────────────────────────

class TestHappyPath:
    def test_default_dry_run_returns_true(self):
        assert _run() is True

    def test_dry_run_skips_fire_async_coro(self):
        """DRY_RUN mode: _fire_async_coro не вызывается."""
        with gates_open(dry_run=True) as mocks:
            run(_call_aio())
        assert not mocks["_fire_async_coro"].called

    def test_live_mode_calls_fire_async_coro(self):
        """dry_run=False: _fire_async_coro вызывается."""
        with gates_open(dry_run=False) as mocks, \
             patch("workers.sniper_gates._record_fire"):
            result = run(_call_aio())
        assert result is True
        assert mocks["_fire_async_coro"].called

    def test_live_mode_records_fire(self):
        """dry_run=False: _record_fire вызывается с collateral symbol."""
        with gates_open(dry_run=False), \
             patch("workers.sniper_gates._record_fire") as rec_mock:
            run(_call_aio())
        rec_mock.assert_called_once_with(COLL_SYMBOL)


# ── _candidate_score ──────────────────────────────────────────────────────────

class TestCandidateScore:
    def test_higher_profit_scores_higher(self):
        from workers.sniper_gates import _candidate_score
        s_hi = _candidate_score(make_position(pre_profit=50.0), None, ORACLE_PRICE, 0.5)
        s_lo = _candidate_score(make_position(pre_profit=5.0),  None, ORACLE_PRICE, 0.5)
        assert s_hi > s_lo

    def test_negative_velocity_boosts_score(self):
        from workers.sniper_gates import _candidate_score
        pos = make_position()
        s_neg  = _candidate_score(pos, -0.005, ORACLE_PRICE, 0.5)
        s_none = _candidate_score(pos, None,   ORACLE_PRICE, 0.5)
        assert s_neg > s_none

    def test_deeper_underwater_scores_higher(self):
        from workers.sniper_gates import _candidate_score
        pos_deep    = make_position(liq_price=ORACLE_PRICE * 1.10)
        pos_shallow = make_position(liq_price=ORACLE_PRICE * 1.001)
        s_deep    = _candidate_score(pos_deep,    None, ORACLE_PRICE, 0.5)
        s_shallow = _candidate_score(pos_shallow, None, ORACLE_PRICE, 0.5)
        assert s_deep > s_shallow

    def test_higher_win_rate_scales_score(self):
        from workers.sniper_gates import _candidate_score
        pos = make_position(pre_profit=20.0)
        s_hi = _candidate_score(pos, None, ORACLE_PRICE, 1.0)
        s_lo = _candidate_score(pos, None, ORACLE_PRICE, 0.0)
        assert s_hi > s_lo

    def test_score_non_negative(self):
        from workers.sniper_gates import _candidate_score
        pos = make_position(pre_profit=0.01, liq_price=ORACLE_PRICE * 2)
        assert _candidate_score(pos, None, ORACLE_PRICE, 0.0) >= 0.0


# ── sweep_gate_state_caches ───────────────────────────────────────────────────

class TestSweepGateStateCaches:
    def test_evicts_old_stale_requeue_entries(self):
        from workers.sniper_gates import sweep_gate_state_caches, _stale_requeue_last
        _stale_requeue_last["old"] = time.time() - 100
        _stale_requeue_last["new"] = time.time() - 1
        sweep_gate_state_caches(time.time())
        assert "old" not in _stale_requeue_last
        assert "new" in _stale_requeue_last
        _stale_requeue_last.pop("new", None)

    def test_evicts_old_stale_first_seen(self):
        from workers.sniper_gates import sweep_gate_state_caches, _stale_first_seen
        _stale_first_seen["old"] = time.time() - 700
        _stale_first_seen["new"] = time.time() - 1
        sweep_gate_state_caches(time.time())
        assert "old" not in _stale_first_seen
        assert "new" in _stale_first_seen
        _stale_first_seen.pop("new", None)

    def test_preserves_recent_borderline_entries(self):
        from workers.sniper_gates import sweep_gate_state_caches, _borderline_hf_cache, _borderline_hf_lock
        with _borderline_hf_lock:
            _borderline_hf_cache["recent_b"] = (0.95, time.time() - 5)
        sweep_gate_state_caches(time.time())
        with _borderline_hf_lock:
            assert "recent_b" in _borderline_hf_cache
            del _borderline_hf_cache["recent_b"]

    def test_evicts_stale_borderline_entries(self):
        from workers.sniper_gates import sweep_gate_state_caches, _borderline_hf_cache, _borderline_hf_lock
        with _borderline_hf_lock:
            _borderline_hf_cache["old_b"] = (0.95, time.time() - 60)
        sweep_gate_state_caches(time.time())
        with _borderline_hf_lock:
            assert "old_b" not in _borderline_hf_cache

    def test_evicts_old_bal_requeue_entries(self):
        from workers.sniper_gates import sweep_gate_state_caches, _bal_requeue_last, _BAL_REQUEUE_THROTTLE_SEC
        _bal_requeue_last["old"] = time.time() - (_BAL_REQUEUE_THROTTLE_SEC + 10)
        _bal_requeue_last["new"] = time.time() - 1
        sweep_gate_state_caches(time.time())
        assert "old" not in _bal_requeue_last
        assert "new" in _bal_requeue_last
        _bal_requeue_last.pop("new", None)


# ── _is_pre_event_disabled ────────────────────────────────────────────────────

class TestIsPreEventDisabled:
    def setup_method(self):
        from workers import sniper_gates as sg
        sg._PRE_EVENT_DISABLED_UNTIL.clear()

    def teardown_method(self):
        from workers import sniper_gates as sg
        sg._PRE_EVENT_DISABLED_UNTIL.clear()

    def test_returns_false_when_not_disabled(self):
        from workers.sniper_gates import _is_pre_event_disabled
        result = _is_pre_event_disabled("WETH_TEST_FRESH_ASSET")
        assert result is False

    def test_returns_true_when_timed_out(self):
        from workers import sniper_gates as sg
        from workers.sniper_gates import _is_pre_event_disabled
        sg._PRE_EVENT_DISABLED_UNTIL["WBTC"] = time.time() + 300
        assert _is_pre_event_disabled("WBTC") is True

    def test_expired_block_returns_false(self):
        from workers import sniper_gates as sg
        from workers.sniper_gates import _is_pre_event_disabled
        sg._PRE_EVENT_DISABLED_UNTIL["WBTC"] = time.time() - 1
        result = _is_pre_event_disabled("WBTC")
        assert result is False


# ── Skip counter helpers ──────────────────────────────────────────────────────

class TestSkipCounters:
    def test_skip_increments_counter(self):
        from workers.sniper_gates import _skip, _skip_counts
        _skip_counts.clear()
        _skip("test_reason")
        _skip("test_reason")
        assert _skip_counts["test_reason"] == 2
        _skip_counts.clear()

    def test_drain_clears_counts(self):
        from workers.sniper_gates import _skip, _drain_skip_log, _skip_counts
        _skip_counts.clear()
        _skip("drain_test")
        _drain_skip_log()
        assert len(_skip_counts) == 0

    def test_stale_throttle_by_hf(self):
        from workers.sniper_gates import _stale_requeue_throttle_sec
        assert _stale_requeue_throttle_sec(0.990) < _stale_requeue_throttle_sec(0.999)
        assert _stale_requeue_throttle_sec(0.999) < _stale_requeue_throttle_sec(1.010)


# ── _compute_debt_oracle_margin ───────────────────────────────────────────────

class TestComputeDebtOracleMargin:
    def test_returns_base_margin_when_no_lead(self):
        from workers.sniper_gates import _compute_debt_oracle_margin
        with patch("workers.sniper_gates.get_ws_lead_ms", return_value=None):
            margin, reason = _compute_debt_oracle_margin("USDC")
        from config import DEBT_ORACLE_GATE_MARGIN
        assert margin == pytest.approx(DEBT_ORACLE_GATE_MARGIN)
        assert "no_lead" in reason

    def test_returns_tiered_margin_for_fast_lead(self):
        from workers.sniper_gates import _compute_debt_oracle_margin
        from config import DEBT_ORACLE_GATE_MARGIN_TIERS
        if not DEBT_ORACLE_GATE_MARGIN_TIERS:
            pytest.skip("no tiers configured")
        first_upper_ms, first_margin = DEBT_ORACLE_GATE_MARGIN_TIERS[0]
        with patch("workers.sniper_gates.get_ws_lead_ms", return_value=first_upper_ms - 1):
            margin, reason = _compute_debt_oracle_margin("USDC")
        assert margin == pytest.approx(first_margin)
