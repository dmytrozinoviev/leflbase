"""FBLAT (18.10): приход кадра потока флешблоков и путь кадр → секвенсер.

Пробник 10 мин (3301 кадр): index 0 приходит через 17–37 мс (p50 32) от начала сборки блока, разбор
кадра p50 <1 мс. Сводка `[FLASHBLOCKS] frames 60s` — то же в движке; печать разлока — после выстрелов.
"""
import json
import time

import services.flashblocks_feed as fb
from workers import svr_shot


def test_frame_report_off0_handler_direct(capsys):
    fb._frame_stats.update(n=0, off0=[], handler=[], direct=[])
    t = 1_000.0
    fb._frame_note(10, 0, 1002, t + 0.032, 0.4)        # index 0: 32 мс от ts−2
    fb._frame_note(10, 3, None, t + 0.5, 1.2)
    fb.note_direct(t, t + 0.004)
    fb._frame_report()
    out = capsys.readouterr().out
    assert "frames 60s: n=2" in out and "off0 p50=32" in out and "recv→direct p50=4" in out
    assert fb._frame_stats["n"] == 0                   # сброс после сводки


def test_frame_meta_from_frame():
    msg = {"index": 0, "base": {"timestamp": hex(1_792_309_035)}, "metadata": {"block_number": 52759844},
           "diff": {"transactions": []}}
    fb._doorbell_frame(json.dumps(msg))
    assert fb._frame_meta[0] == (52759844, 0, 1_792_309_035)


def test_direct_notes_frame_lag(monkeypatch):
    seen = []
    monkeypatch.setattr(fb, "frame_recv_time", lambda: 100.0)
    monkeypatch.setattr(fb, "note_direct", lambda t, now=None, tx_hash="": seen.append(t))
    from services import seq_sender
    monkeypatch.setattr(seq_sender, "submit", lambda raw, tag="", lane="": True)
    svr_shot._direct({"borrower": "0x" + "b" * 40, "raw_tx": b"\x01", "status": "signed"}, "unlock")
    assert seen == [100.0]


def test_unlock_prints_after_shots(monkeypatch, capsys):
    order = []
    monkeypatch.setattr(svr_shot, "_unlock_enabled", lambda: True)
    monkeypatch.setattr(svr_shot, "_atlas_took", lambda b: False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    monkeypatch.setattr(svr_shot, "_direct", lambda e, why: order.append(("direct", capsys.readouterr().out)))
    monkeypatch.setattr(svr_shot, "_wake", lambda e: None)
    e = {"borrower": "0x" + "c" * 40, "raw_tx": b"\x02", "status": "signed", "nonce": 1}
    key = ("cbXRP", 902)
    svr_shot._shots[key] = {"asset": "cbXRP", "round": 902, "n_star": 1, "t_star": time.time() + 9,
                            "unlocked": False, "borrowers": [e["borrower"]], "live": [e]}
    try:
        svr_shot.on_unlock("cbXRP", 902, "preconf")
    finally:
        svr_shot._shots.pop(key, None)
    assert order and "preempted" not in order[0][1]    # до выстрела ничего не печатали
    assert "preempted cbXRP round=902" in capsys.readouterr().out
