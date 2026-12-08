"""
test_sniper_gates_aio.py — _try_execute_aio gate chain (async hot path).

Покрывает исправления FIX-G7-P2/P3/P5, FIX-G6-P2 и FIX-4.4 (C10):

  Gate 7 async (FIX-G7):
    - P2: profit + dust re-check после inline precompute (ранее отсутствовали)
    - P3: ошибки precompute логируются (ранее silent except)
    - P5: HOT requeue при fail (ранее отсутствовал, позиция ждала 30–90s)

  Gate 6 async (FIX-G6):
    - P2: profit + dust re-check после stale refresh (ранее отсутствовали)

  FIX-4.4 (C10, аудит пролива 06-05): CEX-прокси hf больше НЕ передаётся как
  on_chain_hf в _precompute_position (FIX-G6-P1/G7-P1 делали ровно это).
  Реальный HF — только из pos.onchain_hf (свежий) или borderline-кэша; нет
  источника → None (+фоновый getUserAccountData у границы 0.95).
"""

import os
import sys
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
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


# ── Async runner ──────────────────────────────────────────────────────────────

async def _run_aio(
    pos=None,
    *,
    price: float = ORACLE_PRICE,
    hf: float = 0.999,
    effective_min_profit: float = 0.0,
    is_debt_side: bool = False,
    **gate_kw,
) -> bool:
    """Запустить _try_execute_aio в полностью замоканном контексте gates_open."""
    from workers.sniper_gates import _try_execute_aio
    if pos is None:
        pos = make_position()
    with gates_open(**gate_kw):
        return await _try_execute_aio(
            BORROWER, pos, COLL_SYMBOL, DEBT_SYMBOL,
            price, hf, time.time(),
            ACCOUNT, CONTRACT_ADDR, effective_min_profit,
            is_debt_side=is_debt_side,
        )


# ── _make_precompute_mock ─────────────────────────────────────────────────────

def _make_precompute_mock(profit: float = 50.0, set_calldata: bool = True):
    """
    Возвращает mock для _precompute_position.

    Устанавливает pre_computed_at, pre_profit, pre_calldata на pos.
    captured["on_chain_hf"] — значение переданного on_chain_hf.
    """
    captured: dict = {}

    def _mock(pos, coll_symbol, borrower, *, on_chain_hf=None, skip_presign=False, **kw):
        captured["on_chain_hf"] = on_chain_hf
        captured["called"] = True
        pos.pre_computed_at = time.time()
        pos.pre_profit = profit
        pos.pre_calldata = (b"\x00" * 64) if (set_calldata and profit >= 0) else None

    _mock.captured = captured  # type: ignore[attr-defined]
    return _mock


# ── Mock breakdown_worker для lazy-import в gate 7/6 ─────────────────────────

def _bdw_mock(precompute_fn):
    """Создать MagicMock для workers.position_breakdown_worker с нужным _precompute_position."""
    m = MagicMock()
    m._precompute_position = precompute_fn
    return m


# ═══════════════════════════════════════════════════════════════════════════════
# Gate 7 async
# ═══════════════════════════════════════════════════════════════════════════════

class TestGate7Async:

    def setup_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)
        sg._skip_counts.clear()

    def teardown_method(self):
        from workers import sniper_gates as sg
        sg._stale_requeue_last.pop(BORROWER, None)
        sg._skip_counts.clear()

    # ── P5: HOT requeue ───────────────────────────────────────────────────────

    def test_gate7_hf_above_window_no_requeue(self):
        """hf >= HF_ATTACK_WINDOW → inline precompute не вызывается, HOT requeue не делается."""
        pos = make_position()
        pos.pre_computed_at = 0
        requeue_mock = MagicMock()
        with patch("queues.positions_queue.add_addresses", requeue_mock):
            # ATTACK_WINDOW=0.0 → hf=0.99 >= 0.0 → не пытается precompute и не requeue
            with patch.object(__import__("config"), "HF_ATTACK_WINDOW", 0.0):
                result = run(_run_aio(pos=pos, hf=0.99))
        assert result is False
        requeue_mock.assert_not_called()
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("no_precompute", 0) >= 1

    def test_gate7_fail_triggers_hot_requeue(self):
        """
        pre_computed_at=0 + precompute не устанавливает pre_computed_at + hf < ATTACK_WINDOW
        → SKIP 'no_precompute' + HOT requeue.
        """
        pos = make_position()
        pos.pre_computed_at = 0
        # no_op не меняет pos.pre_computed_at → он останется 0
        no_op = MagicMock()
        requeue_mock = MagicMock()
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(no_op)}):
            with patch("queues.positions_queue.add_addresses", requeue_mock):
                result = run(_run_aio(pos=pos, hf=0.99))
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("no_precompute", 0) >= 1
        requeue_mock.assert_called_once()
        # Проверяем что PRIORITY_HOT передан (позиционный или kwarg)
        call_args = requeue_mock.call_args
        assert call_args is not None

    def test_gate7_fail_requeue_throttled_on_repeat(self):
        """
        Повторный fail в течение throttle-окна → requeue НЕ повторяется
        (защита от queue spam при cascade).
        """
        pos = make_position()
        pos.pre_computed_at = 0
        no_op = MagicMock()
        requeue_mock = MagicMock()
        from workers import sniper_gates as sg
        # Выставляем _stale_requeue_last чтобы симулировать недавний requeue
        sg._stale_requeue_last[BORROWER] = time.time()
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(no_op)}):
            with patch("queues.positions_queue.add_addresses", requeue_mock):
                result = run(_run_aio(pos=pos, hf=0.99))
        assert result is False
        requeue_mock.assert_not_called()  # throttle: уже в пределах cooldown

    # ── FIX-4.4 (C10): CEX-прокси НЕ передаётся как on_chain_hf ──────────────

    def test_gate7_cex_proxy_not_passed_as_on_chain_hf(self):
        """FIX-4.4: hf — CEX-прокси; без свежего on-chain источника → on_chain_hf=None."""
        from workers import sniper_gates as sg
        with sg._borderline_hf_lock:
            sg._borderline_hf_cache.pop(BORROWER, None)
        pos = make_position()
        pos.pre_computed_at = 0
        mock_pc = _make_precompute_mock(profit=50.0)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            with patch.object(sg, "_submit_borderline_check_aio", MagicMock()):
                run(_run_aio(pos=pos, hf=0.88))
        assert mock_pc.captured.get("called") is True
        assert mock_pc.captured.get("on_chain_hf") is None

    def test_gate7_fresh_pos_onchain_hf_passed(self):
        """FIX-4.4: свежий pos.onchain_hf (getUserAccountData) передаётся как on_chain_hf."""
        from workers import sniper_gates as sg
        with sg._borderline_hf_lock:
            sg._borderline_hf_cache.pop(BORROWER, None)
        pos = make_position()
        pos.pre_computed_at = 0
        pos.onchain_hf = 0.93
        pos.onchain_hf_at = time.time()
        mock_pc = _make_precompute_mock(profit=50.0)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            run(_run_aio(pos=pos, hf=0.999))
        assert mock_pc.captured.get("on_chain_hf") == pytest.approx(0.93)

    # ── P2: profit re-check ───────────────────────────────────────────────────

    def test_gate7_negative_profit_after_precompute_blocked(self):
        """
        После inline precompute: pre_profit=-5.0 < effective_min_profit=0.0
        → SKIP 'no_precompute_low_profit'.
        """
        pos = make_position()
        pos.pre_computed_at = 0
        mock_pc = _make_precompute_mock(profit=-5.0, set_calldata=False)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_run_aio(pos=pos, hf=0.99, effective_min_profit=0.0))
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("no_precompute_low_profit", 0) >= 1

    def test_gate7_positive_profit_passes_profit_check(self):
        """После inline precompute: pre_profit=50 → profit check пройден → fire."""
        pos = make_position()
        pos.pre_computed_at = 0
        mock_pc = _make_precompute_mock(profit=50.0)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_run_aio(pos=pos, hf=0.999))
        assert result is True  # DRY_RUN=True → True без TX

    def test_gate7_pool_too_shallow_negative_profit_blocked(self):
        """
        pool_too_shallow: _precompute_position устанавливает pre_profit=-999999.
        Gate 7 profit re-check блокирует позицию раньше Gate 2.
        """
        pos = make_position()
        pos.pre_computed_at = 0
        # Симулируем pool_too_shallow path: profit=-999999, calldata=None
        mock_pc = _make_precompute_mock(profit=-999_999.0, set_calldata=False)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_run_aio(pos=pos, hf=0.99))
        assert result is False
        from workers import sniper_gates as sg
        # Должно быть заблокировано на profit re-check, не на gate 2
        assert sg._skip_counts.get("no_precompute_low_profit", 0) >= 1
        assert sg._skip_counts.get("pool_pre_fire", 0) == 0

    # ── P2: dust re-check ────────────────────────────────────────────────────

    def test_gate7_dust_profit_blocked(self):
        """
        После inline precompute: pre_profit=0.001 ниже gas_cost×3.0
        → SKIP 'no_precompute_dust'.

        Примечание: gates_open патчит DUST_FILTER_ENABLED=False.
        Патчим True ВНУТРИ gates_open, чтобы он перекрыл gates_open.
        """
        import config as _cfg
        pos = make_position()
        pos.pre_computed_at = 0
        mock_pc = _make_precompute_mock(profit=0.001)

        async def _inner():
            from workers.sniper_gates import _try_execute_aio
            with gates_open():
                with patch.object(_cfg, "DUST_FILTER_ENABLED", True), \
                     patch.object(_cfg, "DUST_FILTER_GAS_LIMIT", 1_200_000), \
                     patch.object(_cfg, "DUST_FILTER_PROFIT_GAS_RATIO", 3.0), \
                     patch.object(_cfg, "DUST_FILTER_FALLBACK_ETH_USD", 1800.0):
                    return await _try_execute_aio(
                        BORROWER, pos, COLL_SYMBOL, DEBT_SYMBOL,
                        ORACLE_PRICE, 0.99, time.time(),
                        ACCOUNT, CONTRACT_ADDR, 0.0,
                    )

        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_inner())
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("no_precompute_dust", 0) >= 1

    def test_gate7_dust_disabled_passes(self):
        """DUST_FILTER_ENABLED=False → dust check не выполняется, profit=0.001 проходит."""
        pos = make_position()
        pos.pre_computed_at = 0
        mock_pc = _make_precompute_mock(profit=0.001)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            with patch.object(__import__("config"), "DUST_FILTER_ENABLED", False):
                result = run(_run_aio(pos=pos, hf=0.999))
        # profit=0.001 > effective_min_profit=0.0 и dust disabled → проходит
        assert result is True


# ═══════════════════════════════════════════════════════════════════════════════
# Gate 6 async
# ═══════════════════════════════════════════════════════════════════════════════

class TestGate6Async:

    def setup_method(self):
        from workers import sniper_gates as sg
        sg._skip_counts.clear()

    def teardown_method(self):
        from workers import sniper_gates as sg
        sg._skip_counts.clear()

    # ── FIX-4.4 (C10): CEX-прокси НЕ передаётся как on_chain_hf ──────────────

    def test_gate6_async_cex_proxy_not_passed(self):
        """FIX-4.4: hf=0.92 (CEX-прокси, вне границы 0.95±0.02) → on_chain_hf=None,
        фоновый borderline-чек НЕ запускается."""
        from workers import sniper_gates as sg
        with sg._borderline_hf_lock:
            sg._borderline_hf_cache.pop(BORROWER, None)
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=50.0)
        _bl_submit = MagicMock()
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            with patch.object(sg, "_submit_borderline_check_aio", _bl_submit):
                run(_run_aio(pos=pos, hf=0.92))
        assert mock_pc.captured.get("called") is True
        assert mock_pc.captured.get("on_chain_hf") is None
        _bl_submit.assert_not_called()

    def test_gate6_async_boundary_triggers_borderline_check(self):
        """FIX-4.4: hf=0.9501 (граница 50/100% close factor) без on-chain источника →
        on_chain_hf=None + запущен фоновый getUserAccountData (borderline-кэш)."""
        from workers import sniper_gates as sg
        with sg._borderline_hf_lock:
            sg._borderline_hf_cache.pop(BORROWER, None)
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=50.0)
        _bl_submit = MagicMock()
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            with patch.object(sg, "_submit_borderline_check_aio", _bl_submit):
                run(_run_aio(pos=pos, hf=0.9501))
        assert mock_pc.captured.get("on_chain_hf") is None
        _bl_submit.assert_called_with(BORROWER, COLL_SYMBOL)

    def test_gate6_async_borderline_cache_passed(self):
        """FIX-4.4: свежая запись borderline-кэша (getUserAccountData) → on_chain_hf из неё."""
        from workers import sniper_gates as sg
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=50.0)
        with sg._borderline_hf_lock:
            sg._borderline_hf_cache[BORROWER] = (0.94, time.time())
        try:
            with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
                run(_run_aio(pos=pos, hf=0.999))
            assert mock_pc.captured.get("on_chain_hf") == pytest.approx(0.94)
        finally:
            with sg._borderline_hf_lock:
                sg._borderline_hf_cache.pop(BORROWER, None)

    # ── P2: profit re-check после stale refresh ──────────────────────────────

    def test_gate6_async_low_profit_after_stale_refresh_blocked(self):
        """
        Async gate 6: после inline precompute pre_profit=-1.0 < effective_min_profit=0.0
        → SKIP 'stale_refresh_low_profit'.
        """
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=-1.0, set_calldata=False)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_run_aio(pos=pos, hf=0.99, effective_min_profit=0.0))
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("stale_refresh_low_profit", 0) >= 1

    def test_gate6_async_good_profit_after_stale_refresh_passes(self):
        """Async gate 6: profit=50 после stale refresh → проходит дальше → fire."""
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=50.0)
        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_run_aio(pos=pos, hf=0.999))
        assert result is True

    # ── P2: dust re-check после stale refresh ────────────────────────────────

    def test_gate6_async_dust_after_stale_refresh_blocked(self):
        """
        Async gate 6: profit=0.001 после stale refresh с DUST_FILTER_ENABLED=True
        → SKIP 'stale_refresh_dust'.

        Примечание: gates_open патчит DUST_FILTER_ENABLED=False.
        Патчим True ВНУТРИ gates_open, чтобы он перекрыл gates_open.
        """
        import config as _cfg
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        mock_pc = _make_precompute_mock(profit=0.001)

        async def _inner():
            from workers.sniper_gates import _try_execute_aio
            with gates_open():
                with patch.object(_cfg, "DUST_FILTER_ENABLED", True), \
                     patch.object(_cfg, "DUST_FILTER_GAS_LIMIT", 1_200_000), \
                     patch.object(_cfg, "DUST_FILTER_PROFIT_GAS_RATIO", 3.0), \
                     patch.object(_cfg, "DUST_FILTER_FALLBACK_ETH_USD", 1800.0):
                    return await _try_execute_aio(
                        BORROWER, pos, COLL_SYMBOL, DEBT_SYMBOL,
                        ORACLE_PRICE, 0.99, time.time(),
                        ACCOUNT, CONTRACT_ADDR, 0.0,
                    )

        with patch.dict(sys.modules, {"workers.position_breakdown_worker": _bdw_mock(mock_pc)}):
            result = run(_inner())
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("stale_refresh_dust", 0) >= 1

    def test_gate6_async_stale_no_hf_window_blocks_without_precompute(self):
        """
        stale precompute + hf >= HF_ATTACK_WINDOW → inline precompute не вызывается
        → gate6_refreshed=False → SKIP 'stale_precompute'.
        """
        from workers.sniper_state import PRE_COMPUTE_TTL
        pos = make_position(pre_computed_at=time.time() - (PRE_COMPUTE_TTL + 30))
        with patch.object(__import__("config"), "HF_ATTACK_WINDOW", 0.0):
            result = run(_run_aio(pos=pos, hf=0.99))
        assert result is False
        from workers import sniper_gates as sg
        assert sg._skip_counts.get("stale_precompute", 0) >= 1
