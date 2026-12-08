"""С4b (31.10): время блока Base до/после Denim — services/base_time.

Sepolia — реальные блоки у метки 21.10 18:00 (eth_getBlockByNumber, sepolia.base.org):
48418655 → 1792605598 (без timestampMs), 48418656 → 1792605600.000, 48418657 → …600.200, 48418661 → …601.000.
Mainnet: генезис нечётный, метка чётная — первый блок Denim 53556127, по умолчанию …601.000, якорь из заголовка.
"""
import pytest

import config
from services import base_time as bt
from workers import moonwell_gov_shadow as mgs
from workers import svr_shot

SEP_G = 1792605598 - 2 * 48418655           # генезис Base Sepolia по блоку 48418655
SEP_ACT = 1792605600
SEP = {48418652: (1792605592, None), 48418655: (1792605598, None), 48418656: (1792605600, 1792605600000),
       48418657: (1792605600, 1792605600200), 48418660: (1792605600, 1792605600800),
       48418661: (1792605601, 1792605601000), 48418667: (1792605602, 1792605602200)}

MAIN_ACT = 1793901600


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    bt.reset()
    monkeypatch.setattr(config, "BASE_GENESIS_TS", 1686789347, raising=False)
    monkeypatch.setattr(config, "BASE_BLOCK_TIME_SEC", 2, raising=False)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", MAIN_ACT, raising=False)
    monkeypatch.setattr(config, "BASE_DENIM_BLOCK_MS", 200, raising=False)
    yield
    bt.reset()


def _sepolia(monkeypatch):
    monkeypatch.setattr(config, "BASE_GENESIS_TS", SEP_G)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", SEP_ACT)


def test_sepolia_boundary_matches_chain(monkeypatch):
    _sepolia(monkeypatch)
    assert bt.denim_block() == 48418656
    for n, (ts, ms) in SEP.items():
        assert bt.ts(n) == ts, n
        if ms is not None:
            assert bt.ts_ms(n) == ms, n


def test_pre_denim_unchanged_mainnet():
    # старые сверки (B4a, MW-STREAM) — формула genesis + 2·n
    assert bt.ts(51347148) == 1789483643
    assert bt.ts(52959138) == 1792707623
    assert svr_shot.block_ts(50717969) == 1788225285
    assert bt.t(51347148) == 1789483643.0
    # apply_block до Denim = прежняя формула ev + cutoff//2 + 1 (целые и дробные cutoff)
    for c in (0, 1, 2, 3, 10, 10.5, 11, 12, 59, 60, 3600):
        assert bt.apply_block(50717969, c) == 50717969 + int(float(c) // 2) + 1, c
    assert svr_shot.apply_block(50717969, 10.0) == 50717975        # замер B4a (cutoff 10)


def test_mainnet_first_denim_block_default_and_anchor():
    nd = bt.denim_block()
    assert nd == 53556127
    assert bt.ts(nd - 1) == 1793901599                             # последний 2-секундный
    assert bt.ts_ms(nd) == 1793901601000                           # «родитель + 2 с» до заголовка
    assert bt.ts_ms(nd + 5) == 1793901602000
    # С4d: цепь подтвердила Denim на …600.000 (переходный шаг 1 с) — якорь сдвигается на всех потребителей
    bt.observe_head(nd - 1, 1793901599000)
    bt.observe_head(nd, 1793901600000)
    assert bt.denim_state() == "confirmed"
    assert bt.ts_ms(nd) == 1793901600000
    assert bt.ts(nd + 4) == 1793901600 and bt.ts(nd + 5) == 1793901601
    assert bt.ts(nd - 1) == 1793901599                             # прошлое не трогается


def test_apply_block_after_denim_is_first_block_of_next_second(monkeypatch):
    _sepolia(monkeypatch)
    nd = bt.denim_block()
    ev = nd + 3                                  # …600.600, block.timestamp 600
    n = bt.apply_block(ev, 2)                    # ts > 602 → первый блок 603.000
    assert bt.ts_ms(n) == (SEP_ACT + 3) * 1000 and bt.ts(n - 1) == SEP_ACT + 2
    # граница: раунд на стыке (ev до Denim, N* после)
    n2 = bt.apply_block(nd - 1, 3)               # ts(ev)=598 → >601 → 602.000
    assert bt.ts_ms(n2) == 1792605602000 and bt.ts(n2 - 1) == 1792605601


def test_brute_force_first_block_at(monkeypatch):
    for setup in ("main", "sep"):
        if setup == "sep":
            _sepolia(monkeypatch)
        bt.reset()
        nd = bt.denim_block()
        blocks = range(nd - 30, nd + 200)
        lo_ts, hi_ts = bt.ts(nd - 30), bt.ts(nd + 199)
        for x in range(lo_ts, hi_ts + 1):
            want = next(n for n in blocks if bt.ts(n) >= x)
            assert bt.first_block_at(x) == want, (setup, x)
            assert bt.first_block_at(x - 0.5) == bt.first_block_at(x - 0.5) and \
                bt.ts(bt.first_block_at(x - 0.5)) >= x - 0.5
        for ev in range(nd - 20, nd + 50):
            for c in (0, 1, 2, 5, 12, 60):
                want = next(n for n in range(ev, nd + 2000) if bt.ts(n) > bt.ts(ev) + c)
                assert bt.apply_block(ev, c) == want, (setup, ev, c)


def test_step_and_send_offset(monkeypatch):
    nd = bt.denim_block()
    assert bt.step_sec(nd) == 2.0 and bt.step_sec(nd + 1) == 0.2
    assert bt.step_at(MAIN_ACT - 1) == 2.0 and bt.step_at(MAIN_ACT) == 0.2
    monkeypatch.setattr(config, "SVR_SHOT_SEND_OFFSET_SEC", -2.3, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_SEND_OFFSET_DENIM_SEC", -0.15, raising=False)
    assert svr_shot.send_offset(nd - 1) == -2.3
    assert svr_shot.send_offset(nd) == -0.15


def test_moonwell_eta_block_after_denim():
    nd = bt.denim_block()
    assert mgs.eta_block(1793901599) == (nd - 1, 1793901599)
    n, ts = mgs.eta_block(1793901700)
    assert ts == 1793901700 and bt.ts(n - 1) == 1793901699
    # до Denim — как было: ceil((eta − g)/2)
    assert mgs.eta_block(1792707623) == (52959138, 1792707623)
    assert mgs.eta_block(1792707624) == (52959139, 1792707625)


def test_fx_rel_and_stream_updated_at():
    from services import flashblocks_feed as fb
    # до Denim: от начала блока (ts(n) − 2 с), как было
    assert fb._fx_rel(51347148, 1789483643.0) == pytest.approx(2000.0)
    nd = bt.denim_block()
    # после: от начала 200-мс блока
    assert fb._fx_rel(nd + 10, bt.t(nd + 10)) == pytest.approx(200.0)


def test_moonwell_first_block_and_offsets(monkeypatch):
    from workers import moonwell_worker as mw
    g = config.BASE_GENESIS_TS
    nd = bt.denim_block()
    # до Denim — от начала слотов книги, как было (n_star из moonwell_feeds)
    assert mw._first_block(1792707623, g) == 52959138
    assert mw._block_ts(52959138, g) == 1792707623
    # после Denim начало слотов книги (head_ts − 2·head) — мусор, считает base_time
    head, head_ts = nd + 5000, bt.ts(nd + 5000)
    origin = head_ts - 2 * head
    n = mw._first_block(head_ts + 11, origin)
    assert bt.ts(n) == head_ts + 11 and bt.ts(n - 1) == head_ts + 10
    assert mw._block_ts(n, origin) == head_ts + 11
    monkeypatch.setattr(config, "MOONWELL_SEND_OFFSET_SEC", -2.15, raising=False)
    monkeypatch.setattr(config, "MOONWELL_SEND_OFFSET_DENIM_SEC", -0.15, raising=False)
    assert mw._send_offset(nd - 1) == -2.15 and mw._send_offset(nd) == -0.15


def test_moonwell_reactive_target_drift(monkeypatch):
    import time as _t
    from workers import moonwell_worker as mw
    monkeypatch.setattr(config, "MOONWELL_REACTIVE_TARGET_DRIFT", True, raising=False)
    nd = bt.denim_block()
    t0 = _t.monotonic() - 0.5                                    # проход идёт 0.5 с
    assert mw._reactive_target(100, 5000, t0) == (101, 5000)     # до Denim: 0.5 // 2 = 0
    n, ts = mw._reactive_target(nd + 100, bt.ts(nd + 101), t0)  # после: 0.5 // 0.2 = 2 блока
    assert n == nd + 103 and ts == bt.ts(nd + 103)
