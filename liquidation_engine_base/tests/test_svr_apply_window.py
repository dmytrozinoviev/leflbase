"""
test_svr_apply_window.py — FIX-SVR-APPLY-WINDOW (2026-07-27).

Хирургическое послабление Gate 12s: разрешаем выстрел в узком окне ПОСЛЕ
предсказанного момента применения SVR-цены (apply_ts = event_block_ts + cutoffTime),
пока наше собственное чтение getAssetPrice ещё не подтвердило смену. Именно в этом
зазоре (≈1 блок / 250 мс) конкуренты забирали позиции — замер 2026-07-26 на 30 днях:
9 реальных проигрышей / $773, у всех окно ровно 1 блок.

🔴 Инвариант, который тесты защищают: ВНЕ окна Gate 12s остаётся fail-closed.
Это НЕ возврат PRE_EVENT_FIRE_FAST_LANE (выключен 2026-06-10) — тот стрелял ДО
применения, что на SVR-фидах = гарантированный not_liquidatable.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import config
import cache.price_cache as pc
import workers.sniper_gates as sg


class _Pos:
    def __init__(self, liq_price=1500.0):
        self.liq_price = liq_price


def _arm(monkeypatch, *, presigned=True, blocked=False, disabled=False):
    monkeypatch.setattr(sg._presign_cache, "has_any", lambda _b: presigned)
    monkeypatch.setattr(sg._pre_event_state, "is_blocked", lambda _b: blocked)
    monkeypatch.setattr(sg, "_is_pre_event_disabled", lambda _a: disabled)


def _window(asset="WETH", apply_ts=None, price=1490.0):
    pc.set_apply_window(asset, apply_ts if apply_ts is not None else time.time(), price, 42)


def teardown_function(_fn):
    pc.clear_apply_window("WETH")


# ── окно открыто ─────────────────────────────────────────────────────────────

def test_fires_inside_window(monkeypatch):
    """apply_ts прошёл, цена раунда ниже liq с запасом, присайн есть → выстрел."""
    _arm(monkeypatch)
    _window(apply_ts=time.time() - 0.2, price=1490.0)   # 1490/1500 = 0.9933 < 0.999
    ok, price = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is True and price == 1490.0


def test_fires_at_apply_ts_exactly(monkeypatch):
    _arm(monkeypatch)
    _window(apply_ts=time.time())
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is True


# ── границы окна ─────────────────────────────────────────────────────────────

def test_blocked_before_apply_ts(monkeypatch):
    """Раньше apply_ts не стреляем: точность apply_ts ~1s, ранний выстрел = revert."""
    _arm(monkeypatch)
    _window(apply_ts=time.time() + 1.0)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_blocked_after_trail(monkeypatch):
    """Окно живёт TRAIL секунд; дальше — снова fail-closed."""
    _arm(monkeypatch)
    trail = getattr(config, "SVR_APPLY_WINDOW_TRAIL_SEC", 2.0)
    _window(apply_ts=time.time() - trail - 0.5)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_blocked_without_window(monkeypatch):
    """Нет окна (обычное время между апплаями) → путь не активируется вообще."""
    _arm(monkeypatch)
    pc.clear_apply_window("WETH")
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


# ── защитные условия ─────────────────────────────────────────────────────────

def test_blocked_on_shallow_depth(monkeypatch):
    """Цена раунда лишь на границе liq → после применения HF ~1.0, не стреляем."""
    _arm(monkeypatch)
    _window(apply_ts=time.time() - 0.2, price=1499.9)   # ratio 0.99993 > 0.999
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_blocked_without_presign(monkeypatch):
    _arm(monkeypatch, presigned=False)
    _window(apply_ts=time.time() - 0.2)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_blocked_by_borrower_backoff(monkeypatch):
    _arm(monkeypatch, blocked=True)
    _window(apply_ts=time.time() - 0.2)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_blocked_by_asset_kill_switch(monkeypatch):
    _arm(monkeypatch, disabled=True)
    _window(apply_ts=time.time() - 0.2)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


def test_master_flag_off(monkeypatch):
    _arm(monkeypatch)
    _window(apply_ts=time.time() - 0.2)
    monkeypatch.setattr(config, "SVR_APPLY_WINDOW_FIRE", False)
    ok, _ = sg._apply_window_fire_ok("WETH", _Pos(), "0xB", time.time())
    assert ok is False


# ── debt-side зеркало ────────────────────────────────────────────────────────
# Цена долга РАСТЁТ → раунд должен быть ВЫШЕ порога (debt_liq_price × gate_margin)
# с тем же запасом, только инвертированным. NEED = 8.61 (кейс ARB/LINK 2026-07-26).

def test_debt_fires_when_round_above_threshold(monkeypatch):
    _arm(monkeypatch)
    _window(asset="LINK", apply_ts=time.time() - 0.2, price=8.65)
    try:
        ok, price = sg._apply_window_fire_ok_debt("LINK", "0xB", time.time(), 8.61)
        assert ok is True and price == 8.65
    finally:
        pc.clear_apply_window("LINK")


def test_debt_blocked_when_round_below_threshold(monkeypatch):
    """Раунд ниже порога → после применения HF останется >1, стрелять нельзя."""
    _arm(monkeypatch)
    _window(asset="LINK", apply_ts=time.time() - 0.2, price=8.59)
    try:
        ok, _ = sg._apply_window_fire_ok_debt("LINK", "0xB", time.time(), 8.61)
        assert ok is False
    finally:
        pc.clear_apply_window("LINK")


def test_debt_blocked_on_borderline_round(monkeypatch):
    """Ровно на пороге — не стреляем: нужен запас depth guard (0.1%)."""
    _arm(monkeypatch)
    _window(asset="LINK", apply_ts=time.time() - 0.2, price=8.6105)
    try:
        ok, _ = sg._apply_window_fire_ok_debt("LINK", "0xB", time.time(), 8.61)
        assert ok is False
    finally:
        pc.clear_apply_window("LINK")


def test_debt_blocked_outside_window(monkeypatch):
    _arm(monkeypatch)
    _window(asset="LINK", apply_ts=time.time() + 1.0, price=8.65)
    try:
        ok, _ = sg._apply_window_fire_ok_debt("LINK", "0xB", time.time(), 8.61)
        assert ok is False
    finally:
        pc.clear_apply_window("LINK")


def test_debt_shares_guards_with_collateral_side(monkeypatch):
    """Присайн/бэкофф/kill switch — общие для обеих сторон."""
    _window(asset="LINK", apply_ts=time.time() - 0.2, price=8.65)
    try:
        for kw in ({"presigned": False}, {"blocked": True}, {"disabled": True}):
            _arm(monkeypatch, **kw)
            ok, _ = sg._apply_window_fire_ok_debt("LINK", "0xB", time.time(), 8.61)
            assert ok is False, f"не заблокировано при {kw}"
    finally:
        pc.clear_apply_window("LINK")


# ── store ────────────────────────────────────────────────────────────────────

def test_window_store_roundtrip():
    pc.set_apply_window("WETH", 1234.5, 1490.25, 77)
    assert pc.get_apply_window("WETH") == (1234.5, 1490.25, 77)
    pc.clear_apply_window("WETH")
    assert pc.get_apply_window("WETH") is None
