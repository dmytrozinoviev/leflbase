"""
RA (18.10 19:39 cbXRP, приз ≈$21k): поток флешблоков угадал раунд 1866 («последний + 1»), лог
дал 1865 для той же цены и того же ev_blk → два shot'а; подписанные 10 выстрелов висели на 1866,
разлок 1865 их не нашёл. Через 2 с cbDOGE подписал nonce 43 над ними, откат 40–42 стал
невозможен, и мёртвые tx ушли в t_send (+4 с) в блок 52781525 — Atlas взял цели в 52781521.

  RA1 — один ev_blk = один раунд: второй номер становится псевдонимом, разлок по нему находит shot.
  RA2 — цель взята, nonce не откатить → отправка сейчас (дыра под чужим выстрелом), не в t_send.
  RA3 — по таймеру цель, уже ликвидированную во флешблоке, не шлём.
"""
import asyncio

import pytest

import config
import services.flashblocks_feed as fb
from cache import operator_pool as op_pool
from cache.price_cache import update_price
from workers import sniper_broadcast, svr_shot
from tests.test_b4b_svr_shot_live_2026_09_28 import (  # noqa: F401  (стенд B4b)
    _FakeAdapter, _env, _operator, _put, _wire,
)


@pytest.fixture(autouse=True)
def _ra(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", False, raising=False)       # прод: таймер выключен
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", True, raising=False)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    svr_shot._alias.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    yield
    svr_shot._alias.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()


def _stream_then_log(monkeypatch, _env, op_nonce=40):
    """Поток: раунд 1866 (угадан), подпись; лог того же блока: 1865."""
    _put(_env, "0xad3352f5", debt_usd=108_556)
    op = _operator(op_nonce)
    _, ev_block, now = _wire(monkeypatch, _FakeAdapter([op]))
    update_price("cbXRP", 1.52)
    assert svr_shot.on_round("cbXRP", 1866, 1.444, ev_block, 10.0, "preconf", now=now)
    ents = svr_shot.arm_live(("cbXRP", 1866))
    assert len(ents) == 1 and ents[0]["nonce"] == op_nonce
    assert svr_shot.on_round("cbXRP", 1865, 1.444, ev_block, 10.0, "sealed", now=now + 2) is None
    return ents[0], op, now


def test_log_round_of_same_block_is_alias_not_second_shot(monkeypatch, _env, capsys):
    e, op, now = _stream_then_log(monkeypatch, _env)
    assert ("cbXRP", 1865) not in svr_shot._shots
    assert svr_shot._alias[("cbXRP", 1865)] == ("cbXRP", 1866)
    assert svr_shot._stats["round_alias"] == 1
    assert "round=1865 sealed = round=1866" in capsys.readouterr().out


def test_unlock_by_log_round_drops_atlas_target_and_rolls_back(monkeypatch, _env):
    e, op, now = _stream_then_log(monkeypatch, _env)
    fb._record_preconf_liq("0xad3352f5", "morpho")          # Liquidate Atlas в tx разлока
    assert svr_shot.on_unlock("cbXRP", 1865, "preconf") == []
    assert e["status"] == "unlocked"                         # откат сверху вниз (TOPDOWN=1)
    assert op_pool.get_nonce_for_address(op.address) == 40


def test_unlock_by_neighbour_round_without_alias(monkeypatch, _env):
    """Лог раунда ещё не пришёл (нет псевдонима) — разлок 1865 находит соседний 1866."""
    _put(_env, "0xbig", debt_usd=50_000)
    op = _operator(40)
    _, ev_block, now = _wire(monkeypatch, _FakeAdapter([op]))
    update_price("cbXRP", 1.52)
    svr_shot.on_round("cbXRP", 1866, 1.444, ev_block, 10.0, "preconf", now=now)
    ents = svr_shot.arm_live(("cbXRP", 1866))
    go = svr_shot.on_unlock("cbXRP", 1865, "preconf")
    assert go == ents and svr_shot._shots[("cbXRP", 1866)]["unlocked"]


def test_unreleasable_atlas_target_goes_now_as_gap_fill(monkeypatch, _env, capsys):
    """19:39: над nonce 40 уже выдан 41 (выстрел cbDOGE) — 40 уходит сейчас, а не в t_send."""
    e, op, now = _stream_then_log(monkeypatch, _env)
    assert op_pool.allocate_nonce_for(op) == 41               # чужой выстрел полосы выше
    direct = []
    monkeypatch.setattr(svr_shot, "_direct", lambda ent, why: direct.append((ent["nonce"], why)))
    fb._record_preconf_liq("0xad3352f5", "morpho")
    svr_shot.on_unlock("cbXRP", 1865, "preconf")
    assert e["go"] and e["gap"] and direct == [(40, "gap")]
    assert svr_shot._stats["gap_fill"] == 1
    assert "gap fill 0xad3352f5 nonce=40" in capsys.readouterr().out


def test_timer_send_skips_target_taken_in_flashblock(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", True, raising=False)       # режим таймера
    e, op, now = _stream_then_log(monkeypatch, _env)
    fb._record_preconf_liq("0xad3352f5", "morpho")
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("цель уже взята — не шлём"))
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 0.01)
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "atlas_took"
    assert op_pool.get_nonce_for_address(op.address) == 40
