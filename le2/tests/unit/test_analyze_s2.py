"""Разбор сессии 2 (research/pour_0306_s2/analyze_s2.py), раздел cutoff: время блока, вступление раунда Dual
(разлок или cutoff 30 с по времени блока), действующий раунд в блоке победителя."""
import json

import pytest

from research.pour_0306_s2 import analyze_s2 as A


def _src(tmp_path, pairs):
    (tmp_path / "rows_k.json").write_text(json.dumps([{"blk": b, "ts": t} for b, t in pairs]))
    return str(tmp_path)


def test_block_ts_grid(tmp_path):
    ts_of = A.block_ts(_src(tmp_path, [(1000, 200), (1004, 200), (1005, 201), (1012, 202)]))  # секунда 200 = 1000..1004
    assert [ts_of(b) for b in (1000, 1004, 1005, 1009, 1010, 1150)] == [200, 200, 201, 201, 202, 230]
    with pytest.raises(SystemExit):                                  # пары не в одной решётке 5 блоков/с
        A.block_ts(_src(tmp_path, [(1000, 200), (1007, 200)]))


def test_eff_rounds_cutoff_unlock_and_current(tmp_path):
    ts_of = A.block_ts(_src(tmp_path, [(1000, 200)]))                # 1000 — первый блок секунды 200
    a = "0xagg"
    tr = {(a, 1): (1002, 0, "t1"), (a, 2): (1200, 0, "t2"), (a, 3): (1210, 0, "t3")}
    un = {(a, 2): (1214, 0, "m2"), (a, 3): (1500, 0, "late")}       # раунд 3 разлочен после своего cutoff
    rs = A.eff_rounds(tr, un, ts_of)[a]
    # раунд 1: transmit 1002 (ts 200) → первый блок с ts > 230 — 1155 (ts 231), не T+150 и не T+145
    assert rs[0] == (1, 1002, 1155, "cutoff")
    assert rs[1] == (2, 1200, 1214, "разлок")
    assert rs[2][3] == "cutoff" and ts_of(rs[2][2]) == ts_of(1210) + 31 and ts_of(rs[2][2] - 1) == ts_of(1210) + 30
    assert A.eff_round(rs, 1154) is None                            # раунд 1 ещё не вступил
    assert A.eff_round(rs, 1160)[:3] == (1, "cutoff", 1155) and A.eff_round(rs, 1160)[4] == 1214
    assert A.eff_round(rs, 1213)[0] == 1                            # раунд 2 передан, но не разлочен и не по cutoff
    assert A.eff_round(rs, 1214)[:3] == (2, "разлок", 1214)
    assert A.eff_round(rs, rs[2][2])[:2] == (3, "cutoff")           # старший вступивший раунд
