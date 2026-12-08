"""
F17 (BR0 §5.12, 07.10) — подтверждение цели выстрела по времени тем же порогом, что и скан.

07.10 10:06 cbDOGE 1673: скан `would fire … hf_round=0.9998`, а `_confirm_one` отбросил цель полосой
реактивного гейта 0.9997 (`live skip hf_round_ge_1: 0x23Ab1FA5 hf_onchain=1.0057 → hf_round=0.9998`).
SVR_SHOT_HF_EXACT=1 — порог подписи = SVR_SHOT_HF_MAX (1.0); тень `[SVR_SHOT] hf_band` — в обоих состояниях.
"""
import pytest

import config
from workers import svr_shot
from tests.test_b4b_svr_shot_live_2026_09_28 import (  # noqa: F401
    _FakeAdapter, _env, _operator, _put, _round, _wire)
from workers import morpho_gate


def _scene(monkeypatch, env, hf_onchain, hf_anchor=None):
    # раунд 684: 1.444 к применённой 1.52 → ×0.95; запись движка (скан) и свежий ончейн HF (подпись)
    _put(env, "0xb1", debt_usd=10_000, hf_anchor=hf_anchor or hf_onchain)
    st = {"oracle_price": 152 * 10 ** 34, "hf": hf_onchain, "collateral_raw": 10 ** 24,
          "borrow_raw": 5 * 10 ** 11, "borrow_shares": 1}
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad, confirm=lambda b, r: (False, 1, dict(st), "t"))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    return svr_shot.arm_live(("cbXRP", 684))


def test_threshold_is_the_reactive_band():
    assert morpho_gate._HF_EXEC_THRESHOLD == pytest.approx(0.9997)


def test_flag_off_band_target_skipped_as_before_with_shadow(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_HF_EXACT", False, raising=False)
    out = _scene(monkeypatch, _env, 1.05242)                 # hf_round 0.99980
    assert out == []
    assert svr_shot._live_skips == {"hf_round_ge_1": 1}
    o = capsys.readouterr().out
    assert "[SVR_SHOT] hf_band would_keep 0xb1" in o and "flag=off" in o
    assert svr_shot.get_stats()["hf_band"] == 1


def test_flag_on_band_target_is_signed(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_HF_EXACT", True, raising=False)
    out = _scene(monkeypatch, _env, 1.05242)
    assert len(out) == 1 and out[0]["hf_round"] == pytest.approx(0.99980, abs=1e-5)
    o = capsys.readouterr().out
    assert "[SVR_SHOT] hf_band kept 0xb1" in o and "live signed" in o


def test_flag_on_still_skips_hf_round_at_or_above_one(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_HF_EXACT", True, raising=False)
    out = _scene(monkeypatch, _env, 1.0530, hf_anchor=1.05242)   # скан 0.9998, подпись 1.00035
    assert out == []
    assert svr_shot._live_skips == {"hf_round_ge_1": 1}
    assert "hf_band" not in capsys.readouterr().out
