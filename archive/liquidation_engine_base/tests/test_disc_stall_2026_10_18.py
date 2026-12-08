"""
DISC (18.10): morpho_discovery стоял с 05:54 до 23:00 — после рестарта окно 1 800 блоков, Tenderly
отвечает -32602 «Block range too large … maximum 1000», on_logs_429 это не ротировал, курсор молча
не двигался: ни новых заёмщиков, ни эвикшена, ни строк missed_liquidations.
"""
import pytest

from services import morpho_discovery as disc
from services import rpc_logs_pool as pool

_TENDERLY_32602 = ("{'code': -32602, 'message': 'invalid params', 'data': 'Block range too large for "
                   "public access: maximum 1000 blocks. Try with this block range [0x3255fe3, 0x32563ca]'}")


@pytest.fixture
def _two(monkeypatch):
    ps = [pool._Provider("Tenderly", "http://127.0.0.1:1"), pool._Provider("publicnode", "http://127.0.0.1:2")]
    monkeypatch.setattr(pool, "_providers", ps)
    monkeypatch.setattr(pool, "_idx", 0)
    return ps


def test_block_range_too_large_rotates_and_cools_down(_two):
    assert pool.on_logs_429(Exception(_TENDERLY_32602)) is True
    assert not _two[0].is_available and pool._idx == 1


def test_discovery_window_fits_pool_ceiling():
    assert disc._CHUNK_BLOCKS <= 1_000


def test_stall_is_printed_first_and_every_20th(capsys, monkeypatch):
    monkeypatch.setitem(disc._stall, "n", 0)
    for _ in range(20):
        disc._note_stall(Exception(_TENDERLY_32602), 100, 1_900)
    out = capsys.readouterr().out
    assert out.count("getLogs не прошёл") == 2
    assert "×1 подряд, курсор 100 (отставание 1801 бл.)" in out and "×20 подряд" in out
