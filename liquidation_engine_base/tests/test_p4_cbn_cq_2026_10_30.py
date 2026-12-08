"""
Пролив 30.10 (docs/fixes/2026-10-30_NIGHT_PROLIV_ANALYSIS.md):
  CBN — not_liquidatable не останавливает протокол общим тормозом 10/60 с → 5 мин (свой мягкий порог);
  P4  — хвостовой режим выстрела на разлок: фиксированные низкие чаевые, верх раунда не подписывается;
  CQ  — confirm в строке выстрела делится на очередь / RPC / возврат в loop.
"""
import config
from core.gates import circuit_breaker as cb
from workers import sniper_broadcast, svr_shot
from tests.test_br20_unlock_transmit_shot_2026_10_13 import _br20, _signed  # noqa: F401
from tests.test_b4b_svr_shot_live_2026_09_28 import _env  # noqa: F401

_ANY = "0x" + "ff" * 20


def _cb_clean():
    cb.reset()


# ── CBN ──────────────────────────────────────────────────────────────────────

def test_not_liq_burst_does_not_trip_old_global_brake():
    _cb_clean()
    for i in range(12):                                   # 00:19:05 — ~10 за минуту
        cb.record_revert("morpho", f"0x{i:040x}", "not_liquidatable", now=1000.0 + i)
    assert cb.is_blocked("morpho", _ANY, now=1013.0) == (False, "")
    _cb_clean()


def test_not_liq_soft_global_rule_trips_on_its_own_threshold(monkeypatch):
    _cb_clean()
    for i in range(25):
        cb.record_revert("morpho", f"0x{i:040x}", "not_liquidatable", now=1000.0 + i * 0.5)
    assert cb.is_blocked("morpho", _ANY, now=1013.0) == (True, "protocol_burst_not_liq")
    assert cb.is_blocked("morpho", _ANY, now=1012.0 + 61.0) == (False, "")   # блок 60 с, не 5 мин


def test_not_liq_persistent_fault_stops_for_10_min():
    _cb_clean()
    for i in range(100):                                  # 100 за 10 мин, ни разу 25 за минуту
        cb.record_revert("morpho", f"0x{i:040x}", "not_liquidatable", now=1000.0 + i * 5.0)
    assert cb.is_blocked("morpho", _ANY, now=1500.0) == (True, "protocol_burst_not_liq")
    assert cb.is_blocked("morpho", _ANY, now=1495.0 + 590.0)[0] is True
    _cb_clean()
    _cb_clean()


def test_not_liq_rollback_flag_counts_in_old_brake(monkeypatch):
    _cb_clean()
    monkeypatch.setattr(config, "CB_GLOBAL_COUNT_NOT_LIQ", True, raising=False)
    for i in range(10):
        cb.record_revert("morpho", f"0x{i:040x}", "not_liquidatable", now=1000.0 + i)
    assert cb.is_blocked("morpho", _ANY, now=1011.0) == (True, "protocol_burst")
    _cb_clean()


def test_other_reverts_still_trip_old_brake():
    _cb_clean()
    for i in range(10):
        cb.record_revert("morpho", f"0x{i:040x}", "revert", now=1000.0 + i)
    assert cb.is_blocked("morpho", _ANY, now=1011.0) == (True, "protocol_burst")
    _cb_clean()


def test_per_borrower_not_liq_rule_unchanged():
    _cb_clean()
    b = "0x" + "ab" * 20
    for i in range(4):
        cb.record_revert("morpho", b, "not_liquidatable", now=1000.0 + i)
    assert cb.is_blocked("morpho", b, now=1005.0) == (True, "not_liquidatable")
    assert cb.is_blocked("morpho", _ANY, now=1005.0) == (False, "")
    _cb_clean()


# ── P4 ───────────────────────────────────────────────────────────────────────

def test_tail_mode_skips_round_top_and_signs_fixed_low_tip(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_TIP_GWEI", 0.15, raising=False)
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_SKIP_TOP", 1, raising=False)
    ents, op, _ = _signed(monkeypatch, _env, borrowers=("0xbig", "0xmid"))
    assert [e["borrower"] for e in ents] == ["0xmid"]
    assert ents[0]["tip_wei"] == int(0.15e9)


def test_tail_mode_off_keeps_round_top(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_TIP_GWEI", 0.0, raising=False)
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_SKIP_TOP", 1, raising=False)
    ents, op, _ = _signed(monkeypatch, _env, borrowers=("0xbig", "0xmid"))
    assert "0xbig" in [e["borrower"] for e in ents]


def test_tail_does_not_touch_transmit_shot(monkeypatch):
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_TIP_GWEI", 0.15, raising=False)
    monkeypatch.setattr(config, "SVR_UNLOCK_TAIL_SKIP_TOP", 2, raising=False)
    shot = {"kind": "transmit", "cands": [("a", 3.0), ("b", 2.0), ("c", 1.0)]}
    assert svr_shot._round_cands(shot) == shot["cands"]
    assert svr_shot._round_cands({"cands": shot["cands"]}) == [("c", 1.0)]


# ── CQ ───────────────────────────────────────────────────────────────────────

def test_fire_breakdown_splits_confirm():
    st = {"t_wake": 100.0, "t_gate": 100.010, "t_confirm_start": 100.020, "t_confirm_thread": 100.300,
          "t_confirm_thread_done": 100.350, "t_confirm_done": 100.650, "t_calldata": 100.700,
          "t_sign": 100.710}
    line = sniper_broadcast._format_stages(st, 100.0, 100.711)
    assert "confirm=630(q280/rpc50/back300)" in line and "calldata=50" in line
