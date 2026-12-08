"""DN (04.11): fire_at пути 1 после Denim — раунд без разлока к t_send уходит в N* (SVR_NO_UNLOCK_NSTAR),
до подтверждения Denim / с флагом 0 — откат no_unlock, как было (BR20a)."""
import asyncio

import pytest

import config
from workers import sniper_broadcast, svr_shot
from tests.test_b4b_svr_shot_live_2026_09_28 import _env  # noqa: F401  (стенд B4b)
from tests.test_br20_unlock_transmit_shot_2026_10_13 import _br20, _capture_fire, _signed  # noqa: F401


def test_no_unlock_sends_at_nstar_after_denim(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_NO_UNLOCK_NSTAR", True, raising=False)
    monkeypatch.setattr(svr_shot, "_denim_shot", lambda shot: True)
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    sent = _capture_fire(monkeypatch)
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 0.01)
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "sent"
    assert sent == [(e["borrower"], "svr_nstar")]


def test_no_unlock_rolls_back_before_denim_confirmed(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_NO_UNLOCK_NSTAR", True, raising=False)
    monkeypatch.setattr(svr_shot, "_denim_shot", lambda shot: False)
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("до Denim без разлока не отправляем"))
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 0.01)
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "no_unlock"


def test_nstar_late_still_aborts(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_NO_UNLOCK_NSTAR", True, raising=False)
    monkeypatch.setattr(svr_shot, "_denim_shot", lambda shot: True)
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("опоздали к N* — не шлём"))
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 5.0)
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "late"
