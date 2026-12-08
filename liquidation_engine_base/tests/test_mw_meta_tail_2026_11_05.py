"""
MW (05.11 18:00:42, JitoSOL round 5718 — первый разлок Atlas после Denim): канонические логи `logs` приходят
по одному сообщению на лог. Разлок пришёл с 1 ликвидацией Atlas из 7, остальные 6 той же tx — следующими
сообщениями за ≈50 мс; гонка V6 ушла раньше них и легла no-op в N+2. Первый выстрел гонки ждёт хвост логов,
если часть целей уже взята, а часть нет.
"""
import threading
import time

import pytest

import config
import services.denim_feed as dn
import services.flashblocks_feed as fb
from workers import v6_batch as v6

BS = ["0x" + f"{i:02x}" * 20 for i in range(1, 8)]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    def clear():
        with fb._meta_lock:
            fb._meta_bodies.clear()
            fb._meta_txs.clear()
        with fb._preconf_liq_lock:
            fb._preconf_liq.clear()
    clear()
    monkeypatch.setattr(dn, "active", lambda: True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 1, raising=False)
    monkeypatch.setattr(config, "V6_META_TAIL_WAIT_MS", 60.0, raising=False)
    monkeypatch.setattr(config, "V6_META_TAIL_QUIET_MS", 20.0, raising=False)
    yield
    clear()


def _st():
    return {"asset": "JitoSOL", "syms": {"JitoSOL"}, "round": 5718, "n_star": 10, "t_star": time.time() + 0.3,
            "ev_block": 1, "plans": [{"mid": "0x09276541", "n": 7, "gate": 0, "calldata": b"", "gas": 1,
                                       "borrowers": list(BS)}],
            "unlocked_at": time.time(), "post": 0, "sent": [], "planned_at": time.time() - 3.0}


def _run():
    v6._frame.set()                        # кадр уже пришёл — первая итерация без ожидания 0.25 с
    v6._spray(_st(), standing=False)


def _sender(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(time.monotonic()) or True)
    return sent


def test_tail_arrives_race_not_sent(monkeypatch, capsys):
    """18:00:42: 1 из 7 взята к разлоку, остальные 6 — за ≈50 мс по одной → гонку не шлём."""
    sent = _sender(monkeypatch)
    fb._record_preconf_liq(BS[0], "morpho")

    def tail():
        for b in BS[1:]:
            time.sleep(0.008)
            fb._record_preconf_liq(b, "morpho")
    t = threading.Thread(target=tail)
    t.start()
    _run()
    t.join()
    assert sent == []
    out = capsys.readouterr().out
    assert "meta tail wait" in out and "взяты 7/7" in out
    assert "гонку не шлём" in out


def test_partial_take_leftover_shoots_after_quiet(monkeypatch):
    """Atlas взял 6 из 7, хвоста больше нет → выстрел после тишины QUIET, не позже WAIT."""
    sent = _sender(monkeypatch)
    for b in BS[:6]:
        fb._record_preconf_liq(b, "morpho")
    t0 = time.monotonic()
    _run()
    assert len(sent) == 1
    assert 0.015 <= sent[0] - t0 <= 0.09


def test_nothing_taken_shoots_without_wait(monkeypatch, capsys):
    """Ни одной цели не взято — настоящий хвост: стреляем сразу, без ожидания."""
    sent = _sender(monkeypatch)
    t0 = time.monotonic()
    _run()
    assert len(sent) == 1 and sent[0] - t0 < 0.01
    assert "meta tail wait" not in capsys.readouterr().out


def test_no_wait_before_denim(monkeypatch, capsys):
    """До Denim (флешблок несёт всю tx разом) — поведение как было."""
    monkeypatch.setattr(dn, "active", lambda: False)
    sent = _sender(monkeypatch)
    fb._record_preconf_liq(BS[0], "morpho")
    t0 = time.monotonic()
    _run()
    assert len(sent) == 1 and sent[0] - t0 < 0.01
    assert "meta tail wait" not in capsys.readouterr().out


def test_wait_flag_off(monkeypatch):
    monkeypatch.setattr(config, "V6_META_TAIL_WAIT_MS", 0.0, raising=False)
    sent = _sender(monkeypatch)
    fb._record_preconf_liq(BS[0], "morpho")
    t0 = time.monotonic()
    _run()
    assert len(sent) == 1 and sent[0] - t0 < 0.01
