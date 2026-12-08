"""FX (25.10): строка кадра transmit (index, приём от начала сборки) и хвост следующих кадров —
tip головы и наше место. Повод — AERO 0xcEEA5c19 блок 53069199: конкурент голова k+1 (tip 4.61),
мы — следующий блок idx 4; кто опоздал, из журнала не понять."""

from __future__ import annotations

import rlp
from web3 import Web3

import config
import services.flashblocks_feed as fb


def _tx2(tip_wei: int, nonce: int = 0) -> str:
    body = rlp.encode([8453, nonce, tip_wei, tip_wei + 10 ** 7, 21000, b"\x11" * 20, 0, b"", [], 0, b"\x01", b"\x02"])
    return "0x02" + body.hex()


def _deposit() -> str:
    return "0x7e" + "aa" * 40


def _blk_start(blk: int) -> float:
    return config.BASE_GENESIS_TS + config.BASE_BLOCK_TIME_SEC * (blk - 1)


def _reset():
    fb._fx_trail.update(left=0, key=(0, -1), asset="")
    fb._fx_own.clear()
    fb._fx_base.clear()
    fb._frame_recv_t[0] = 0.0


def test_transmit_frame_line_and_trail_head_tip_ours(capsys):
    _reset()
    blk = 53069199
    for b in range(blk - 20, blk):                           # обычно кадр 7 приходит на 1.40 с
        fb._fx_base_note(b, 7, _blk_start(b) + 1.40)
    fb._frame_meta[0] = (blk, 7, None)
    fb._frame_recv_t[0] = _blk_start(blk) + 1.55            # → опоздание +150 мс
    fb._fx_transmit("AERO", "0xd93161d3fc1e" + "0" * 52)
    out = capsys.readouterr().out
    assert "transmit_frame AERO blk=53069199 idx=7" in out
    assert "rel=1550ms lag=+150ms" in out

    # кадр k+1: голова конкурента 4.61 gwei, наш выстрел — третий
    ours = _tx2(639_904_000, nonce=90)
    fb.note_direct(0.0, None, "0x" + Web3.keccak(hexstr=ours).hex().removeprefix("0x"))
    fb._frame_meta[0] = (blk, 8, None)
    fb._frame_txs[0] = [_deposit(), _tx2(4_612_300_000), _tx2(1_000_000), ours]
    fb._fx_frame(_blk_start(blk) + 1.62)
    out = capsys.readouterr().out
    assert "fx_trail AERO blk=53069199 idx=8" in out
    assert "head_tip=4.612gwei" in out
    assert "ours=[3]" in out
    assert fb._fx_trail["left"] == fb._FX_TRAIL - 1


def test_trail_skips_transmit_frame_and_stops():
    _reset()
    fb._frame_meta[0] = (100, 3, None)
    fb._frame_recv_t[0] = _blk_start(100) + 0.6
    fb._fx_transmit("cbETH", "0x" + "ab" * 32)
    fb._fx_frame(_blk_start(100) + 0.61)                     # тот же кадр — не считается
    assert fb._fx_trail["left"] == fb._FX_TRAIL
    for i in range(fb._FX_TRAIL + 2):
        fb._frame_meta[0] = (100, 4 + i, None)
        fb._frame_txs[0] = [_tx2(10 ** 9)]
        fb._fx_frame(_blk_start(100) + 0.8 + 0.2 * i)
    assert fb._fx_trail["left"] == 0


def test_no_trail_without_transmit(capsys):
    _reset()
    fb._frame_meta[0] = (100, 4, None)
    fb._frame_txs[0] = [_tx2(10 ** 9)]
    fb._fx_frame(_blk_start(100) + 0.8)
    assert "fx_trail" not in capsys.readouterr().out


def test_lag_unknown_without_baseline_and_ewma_moves(capsys):
    _reset()
    fb._frame_meta[0] = (200, 5, None)
    fb._frame_recv_t[0] = _blk_start(200) + 0.8
    fb._fx_transmit("WETH", "0x" + "cd" * 32, "unlock")
    out = capsys.readouterr().out
    assert "unlock_frame WETH blk=200 idx=5" in out and "lag=?ms" in out
    assert fb._fx_trail["left"] == fb._FX_TRAIL
    fb._fx_base_note(200, 5, _blk_start(200) + 0.8)
    fb._fx_base_note(201, 5, _blk_start(201) + 1.0)
    assert abs(fb._fx_base[5] - (800 + fb._FX_ALPHA * 200)) < 1e-3
    fb._fx_base_note(202, 5, _blk_start(202) + 9.0)          # мусор (переподключение) — не учитываем
    assert abs(fb._fx_base[5] - (800 + fb._FX_ALPHA * 200)) < 1e-3


def test_timing_prints_wait_and_busy(capsys):
    _reset()
    fb._fx_io[0] = (0.4, 312.0)
    fb._frame_meta[0] = (300, 4, None)
    fb._frame_recv_t[0] = _blk_start(300) + 0.84
    fb._fx_transmit("AERO", "0x" + "ef" * 32)
    assert "wait=0ms busy=312ms" in capsys.readouterr().out
