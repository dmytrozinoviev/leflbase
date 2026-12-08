"""B1 (ревью le-base 2026-09-27 §4.1) — гейт `stale` до confirm'а и ярус refresh по живому HF.

Реплей каскада 15.09 18:42: заёмщик 0x549f8311 (cbXRP/USDC, приз ~$10k) — запись старше
MORPHO_EMERGENCY_AGE_SEC, живой HF модели 0.9978, гейт печатал `safety floor blocked (stale)`
каждые 2–4 с до самой чужой ликвидации. Проверяем:
  1. флаг off — поведение прежнее (`stale` блокирует ДО confirm'а);
  2. флаг on — кандидат доходит до confirm'а: «ликвидируема» → FIRE, «здорова» / RPC-сбой → skip;
  3. без confirm'а флаг не действует (защищать больше нечему);
  4. ярус: запись hf=1.0429, живой HF<1 → attack-воркер берёт позицию первой, планировщик
     refresh — каденцией near-liq; флаг off — как раньше, по HF записи.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from cache import morpho_record_cache as _mrec
from cache import morpho_watchlist as _mwl
from cache.price_cache import update_price
import workers.morpho_gate as mg
import workers.morpho_scan_worker as msw
import workers.morpho_attack_refresh as mar

from tests.test_morpho_gate import (  # noqa: F401 — фикстуры харнесса гейта
    _FakeConfirm, _record, _addr, _run, adapter, _wire, ORACLE_PRICE_3000,
)

_STALE_AGE = 400.0          # > MORPHO_EMERGENCY_AGE_SEC=300


def _stale_pos() -> SimpleNamespace:
    now = time.time()
    return SimpleNamespace(liq_price=3020.0, liq_price_updated_at=now - _STALE_AGE,
                           onchain_hf=1.0429, onchain_hf_at=now - _STALE_AGE)


def _liq_record() -> dict:
    return _record(base_debt_tokens=2600.0, borrow_raw=2600 * 10 ** 6)   # живой hf≈0.9923


# ── 1–3. гейт ─────────────────────────────────────────────────────────────────────
def test_flag_off_stale_still_blocks_before_confirm(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", False)
    calls = []
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: calls.append(1) or [("fake", _FakeConfirm(True, ORACLE_PRICE_3000), None)])
    b = _addr(0x549f8311)
    _mrec.put(b, _liq_record())
    assert _run(adapter, b, _stale_pos()) is False
    out = capsys.readouterr().out
    assert "safety floor blocked" in out and "stale" in out
    assert calls == []                                   # до confirm'а не дошли


def test_flag_on_stale_reaches_confirm_and_fires(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", True)
    monkeypatch.setattr(mg, "_stale_logged", {})
    b = _addr(0x549f8312)
    _mrec.put(b, _liq_record())
    assert _run(adapter, b, _stale_pos()) is True
    out = capsys.readouterr().out
    assert "safety floor blocked" not in out
    assert "stale record → confirm decides" in out
    assert "[DRY_RUN] FIRE morpho" in out


def test_flag_on_confirm_healthy_still_skips(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", True)
    monkeypatch.setattr(mg, "_stale_logged", {})
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(False, ORACLE_PRICE_3000), None)])
    b = _addr(0x549f8313)
    _mrec.put(b, _liq_record())
    assert _run(adapter, b, _stale_pos()) is False
    assert "not liquidatable" in capsys.readouterr().out


def test_flag_on_confirm_rpc_error_fails_closed(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", True)
    monkeypatch.setattr(mg, "_stale_logged", {})
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(None, None), None)])
    b = _addr(0x549f8314)
    _mrec.put(b, _liq_record())
    assert _run(adapter, b, _stale_pos()) is False
    assert "confirm RPC error" in capsys.readouterr().out


def test_flag_on_without_confirm_stale_blocks(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", True)
    monkeypatch.setattr(mg, "_ONCHAIN_CONFIRM", False)
    b = _addr(0x549f8315)
    _mrec.put(b, _liq_record())
    assert _run(adapter, b, _stale_pos()) is False
    assert "stale" in capsys.readouterr().out


def test_stale_log_is_rate_limited(adapter, monkeypatch, capsys):
    monkeypatch.setattr(mg, "_STALE_DEFERS", True)
    monkeypatch.setattr(mg, "_stale_logged", {})
    monkeypatch.setattr(mg, "_get_confirm_fetchers",
                        lambda: [("fake", _FakeConfirm(False, ORACLE_PRICE_3000), None)])
    b = _addr(0x549f8316)
    _mrec.put(b, _liq_record())
    for _ in range(3):
        _run(adapter, b, _stale_pos())
    assert capsys.readouterr().out.count("stale record → confirm decides") == 1


# ── 4. ярус по живому HF ──────────────────────────────────────────────────────────
@pytest.fixture
def watch(monkeypatch):
    """Два заёмщика: A — запись 1.0429, живой HF<1 (каскад); B — запись 1.01, живой ≈1.29."""
    update_price("WETH", 3000.0)
    monkeypatch.setattr(msw, "_live_price_fn", None)
    monkeypatch.setattr(msw, "_last_refresh", {})
    a, b = _addr(0xa1), _addr(0xb2)
    _mrec.put(a, _liq_record())
    _mrec.put(b, _record(base_debt_tokens=2000.0, borrow_raw=2000 * 10 ** 6))
    pa = SimpleNamespace(onchain_hf=1.0429, liq_price_updated_at=0.0)
    pb = SimpleNamespace(onchain_hf=1.01, liq_price_updated_at=0.0)
    _mwl.add_position("WETH", a, pa)
    _mwl.add_position("WETH", b, pb)
    yield a, b, pa, pb
    for x in (a, b):
        _mwl.remove_borrower_all(x)
        _mrec.remove(x)


def test_tier_hf_flag_off_is_record_hf(watch, monkeypatch):
    a, _b, pa, _pb = watch
    monkeypatch.setattr(msw, "_TIER_BY_LIVE_HF", False)
    assert msw.tier_hf(a, pa) == pytest.approx(1.0429)
    # attack-воркер — как раньше: запись 1.01 впереди записи 1.0429
    sel = mar._select_near_liq(time.time())
    assert sel.index(_b) < sel.index(a)


def test_tier_hf_flag_on_takes_live_when_lower(watch, monkeypatch):
    a, b, pa, pb = watch
    monkeypatch.setattr(msw, "_TIER_BY_LIVE_HF", True)
    assert msw.tier_hf(a, pa) < 1.0
    assert msw.tier_hf(b, pb) == pytest.approx(1.01)     # живой выше записи → запись
    sel = mar._select_near_liq(time.time())
    assert sel[0] == a


def test_tier_due_near_cadence_with_live_hf(watch, monkeypatch):
    a, _b, pa, _pb = watch
    now = time.time()
    msw._last_refresh[a] = now - 10.0      # 10 с назад: MAINT (70 с) не должен, near (5 с) должен
    monkeypatch.setattr(msw, "_TIER_BY_LIVE_HF", False)
    assert a not in msw._due_watchlisted(now)
    monkeypatch.setattr(msw, "_TIER_BY_LIVE_HF", True)
    assert a in msw._due_watchlisted(now)


def test_tier_hf_without_record_falls_back(monkeypatch):
    monkeypatch.setattr(msw, "_TIER_BY_LIVE_HF", True)
    assert msw.tier_hf(_addr(0xdead1), SimpleNamespace(onchain_hf=1.05)) == pytest.approx(1.05)
