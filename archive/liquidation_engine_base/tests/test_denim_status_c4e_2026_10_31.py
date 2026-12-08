"""С4e (R2 W1, 31.10): статус перехода Denim в TG.

Сводка готовности до метки (несколько точек после рестарта — один пуш), сводки после включения нового пути,
тревога «поток молчит» после включения (и «вернулся»), /denim; режим new (смоук) в TG не пишет."""

from __future__ import annotations

from unittest.mock import patch

import pytest

import config
import services.denim_feed as dn
from services import base_time as bt

T = 1793901600


@pytest.fixture(autouse=True)
def _clean():
    dn._state.update(active=False, t_active=0.0, head=0, head_ts=0, t_head=0.0, url="wss://base-rpc.publicnode.com",
                     warned="")
    for k in dn._STATS:
        dn._STATS[k] = 0
    dn._last_min.clear()
    dn._status.update(pushed=set(), at_active=None, stale_since=0.0, stale_alerted=False, stale_n=0,
                      stale_push=0.0, stale_pushed=False)
    bt.reset()
    sent: list = []
    with patch.object(config, "DENIM_MODE", "auto", create=True), \
            patch.object(config, "DENIM_ACTIVATION_TS", T, create=True), \
            patch.object(config, "DENIM_STATUS_BEFORE_SEC", (3600, 300), create=True), \
            patch.object(config, "DENIM_STATUS_AFTER_SEC", (300, 3600), create=True), \
            patch.object(config, "DENIM_STALE_ALERT_SEC", 15.0, create=True), \
            patch.object(config, "DENIM_STALE_ALERT_COOLDOWN_SEC", 600.0, create=True), \
            patch.object(config, "DENIM_TRANSITION_PUSHES", True, create=True), \
            patch.object(dn, "_tg", sent.append):
        yield sent
    bt.reset()


def _live(mono: float, heads: int = 30) -> None:
    dn._state["t_head"] = mono
    dn._last_min.update(heads=heads, logs=5, gaps=0, reconnects=0, errors=0, lag="p50=110 p90=140 max=200")


def test_readiness_once_per_point(_clean):
    sent = _clean
    with patch("time.monotonic", return_value=1000.0):
        _live(1000.0)
        dn._status_tick(now=T - 4000, mono=1000.0)
        assert sent == []
        dn._status_tick(now=T - 3500, mono=1000.0)
        dn._status_tick(now=T - 3400, mono=1000.0)
        assert len(sent) == 1 and "✅ готов" in sent[0] and "через 58 мин" in sent[0]
        dn._status_tick(now=T - 200, mono=1000.0)
        assert len(sent) == 2
        dn._status_tick(now=T + 10, mono=1000.0)       # после метки — не «до»
    assert len(sent) == 2


def test_restart_inside_both_windows_pushes_once(_clean):
    sent = _clean
    with patch("time.monotonic", return_value=1000.0):
        _live(1000.0)
        dn._status_tick(now=T - 120, mono=1000.0)
        dn._status_tick(now=T - 60, mono=1000.0)
    assert len(sent) == 1


def test_readiness_flags_problems(_clean):
    sent = _clean
    with patch("time.monotonic", return_value=1000.0):
        _live(990.0, heads=3)                          # заголовок 10 с назад — поток не живой
        dn._status_tick(now=T - 100, mono=1000.0)
    assert "🔴 НЕ готов" in sent[0] and "поток не живой" in sent[0] and "заголовков за минуту 3" in sent[0]


def test_new_mode_is_silent(_clean):
    sent = _clean
    with patch.object(config, "DENIM_MODE", "new"):
        _live(1000.0)
        dn._status_tick(now=T - 100, mono=1000.0)
    assert sent == []


def _activate(t_active: float) -> None:
    dn._state.update(active=True, t_active=t_active)
    dn._status["at_active"] = dict(dn._STATS)


def test_summaries_after_activation(_clean):
    sent = _clean
    _activate(T + 2)
    dn._STATS["heads"] = 1500                          # 5 мин × 300
    with patch("time.time", return_value=T + 302), patch("time.monotonic", return_value=50.0):
        _live(50.0, heads=300)
        dn._status_tick(now=T + 302, mono=50.0)
    assert len(sent) == 1 and sent[0].startswith("📊 Denim +5 мин: ✅") and "300/мин" in sent[0]
    assert "(после рестарта)" not in sent[0]
    with patch("time.time", return_value=T + 400), patch("time.monotonic", return_value=50.0):
        dn._status_tick(now=T + 400, mono=50.0)
    assert len(sent) == 1


def test_summary_flags_low_heads_and_restart(_clean):
    sent = _clean
    _activate(T + 86400)                               # рестарт 06.11
    dn._STATS["heads"] = 150
    with patch("time.time", return_value=T + 86400 + 301), patch("time.monotonic", return_value=50.0):
        _live(50.0)
        dn._status_tick(now=T + 86400 + 301, mono=50.0)
    assert "(после рестарта)" in sent[0] and "⚠️" in sent[0] and "норма ≈300" in sent[0]


def test_stale_alert_and_recovery(_clean):
    sent = _clean
    _activate(T + 2)
    dn._status["pushed"].update({("after", 300), ("after", 3600)})
    dn._state["t_head"] = 100.0
    with patch("time.monotonic", return_value=110.0):
        dn._status_tick(now=T + 100, mono=110.0)       # 10 с — ещё рано (молчит с 102 — DENIM_STALE_SEC=2)
    assert sent == []
    with patch("time.monotonic", return_value=130.0):
        dn._status_tick(now=T + 120, mono=130.0)
        dn._status_tick(now=T + 125, mono=135.0)       # один пуш на эпизод
    assert len(sent) == 1 and "молчит" in sent[0] and "#1" in sent[0]
    dn._state["t_head"] = 140.0
    with patch("time.monotonic", return_value=140.5):
        dn._status_tick(now=T + 131, mono=140.5)
    assert len(sent) == 2 and "вернулся" in sent[1]
    # второй эпизод в пределах cooldown — без пушей (только журнал), счётчик растёт
    dn._state["t_head"] = 150.0
    with patch("time.monotonic", return_value=170.0):
        dn._status_tick(now=T + 150, mono=152.0)
        dn._status_tick(now=T + 170, mono=170.0)
    dn._state["t_head"] = 171.0
    with patch("time.monotonic", return_value=171.5):
        dn._status_tick(now=T + 171, mono=171.5)
    assert len(sent) == 2 and dn._status["stale_n"] == 2


def test_status_text_states(_clean):
    with patch("time.monotonic", return_value=1000.0):
        _live(1000.0)
        txt = dn.status_text(now=T - 600)
    assert "state=planned" in txt and "через 10 мин" in txt and "жив (base-rpc.publicnode.com)" in txt
    assert "<" not in txt.replace("<b>", "").replace("</b>", "")    # HTML TG: голые «<» ломают сообщение
    bt.observe_head(53556126, (T - 1) * 1000)
    bt.observe_head(53556127, T * 1000 + 1000)
    bt.observe_head(53556128, T * 1000 + 1200)
    _activate(T + 1)
    with patch("time.monotonic", return_value=1000.0):
        txt = dn.status_text(now=T + 60)
    assert "state=confirmed" in txt and "новый путь ВКЛ" in txt and "первый блок Denim" in txt


def test_cmd_denim_old_mode():
    from tg import bot
    out: list = []
    with patch.object(config, "DENIM_MODE", "old"), patch.object(bot, "_reply", lambda c, t: out.append(t)):
        bot._cmd_denim(1)
    assert "DENIM_MODE=old" in out[0]
    with patch.object(bot, "_reply", lambda c, t: out.append(t)):
        bot._cmd_denim(1)
    assert "<b>Denim</b>: state=" in out[1]


# ── DTP (06.11): переход состоялся — пуши перехода выключены по умолчанию, тревога потока остаётся ──────────

def test_transition_pushes_off_by_default_but_stale_alert_stays(_clean):
    sent = _clean
    with patch.object(config, "DENIM_TRANSITION_PUSHES", False, create=True):
        dn._status_tick(now=T - 299, mono=1.0)             # «через 5 мин» — молчит
        _activate(T + 2)                                   # «подтверждён цепью» — молчит
        dn._state["t_head"] = 10_000.0
        with patch("time.monotonic", return_value=10_000.5):
            dn._status_tick(now=T + 3700, mono=10_000.5)    # сводки +5/+60 — молчат
        assert sent == []
        assert ("after", 300) in dn._status["pushed"] and ("after", 3600) in dn._status["pushed"]
        with patch("time.monotonic", return_value=10_030.0):
            dn._status_tick(now=T + 3730, mono=10_030.0)    # начало тишины
            dn._status_tick(now=T + 3750, mono=10_050.0)    # молчит 20 с ≥ 15 — пуш есть
        assert len(sent) == 1 and sent[0].startswith("🔴 Поток блоков (WS) молчит")
