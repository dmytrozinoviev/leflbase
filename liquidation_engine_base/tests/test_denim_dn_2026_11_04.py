"""DN (04.11): хвосты Denim — блоковые окна во времени, ETA governance, ts строящегося блока Moonwell,
путь 1 после Denim (ставка хвоста — гонка RT/BL с потолком; раунд без разлока — в N*)."""
import pytest

import config
from services import base_time as bt

MAIN_G = 1686789347
MAIN_ACT = 1793901600
ND = 53556127


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    bt.reset()
    monkeypatch.setattr(config, "BASE_GENESIS_TS", MAIN_G, raising=False)
    monkeypatch.setattr(config, "BASE_BLOCK_TIME_SEC", 2, raising=False)
    monkeypatch.setattr(config, "DENIM_ACTIVATION_TS", MAIN_ACT, raising=False)
    monkeypatch.setattr(config, "BASE_DENIM_BLOCK_MS", 200, raising=False)
    yield
    bt.reset()


def _confirm():
    bt.observe_head(ND - 1, (MAIN_G + 2 * (ND - 1)) * 1000)
    assert bt.observe_head(ND, 1793901600400) == "confirmed"
    assert bt.denim_on()


# ── base_time.scale_blocks ───────────────────────────────────────────────────

def test_scale_blocks_before_and_after():
    assert bt.scale_blocks(30) == 30                       # planned — как было
    assert bt.scale_blocks(30, ND - 1) == 30
    _confirm()
    assert bt.scale_blocks(30) == 300                      # те же 60 с
    assert bt.scale_blocks(1, ND + 5) == 10
    assert bt.scale_blocks(30, ND - 100) == 30             # окно у блока до Denim
    assert bt.scale_blocks(0) == 0


# ── moonwell_gov: время блока очереди ────────────────────────────────────────

def test_gov_queue_ts_after_denim():
    from workers import moonwell_gov as g
    assert g._blocks_span_sec(ND - 10, ND - 5) == 10       # до Denim 2·Δn
    _confirm()
    head = ND + 1000
    assert g._blocks_span_sec(head - 5, head) == 1         # 5 блоков = 1 с (было 10 с → ETA на 9 с раньше)
    assert g._blocks_span_sec(head, head) == 0
    assert g._blocks_span_sec(head + 3, head) == 0


# ── moonwell_worker: ts строящегося блока ────────────────────────────────────

def test_mw_next_block_ts():
    from workers import moonwell_worker as mw
    assert mw._next_block_ts(1000, 5000) == 5002           # до Denim (малые номера тестов) — +2
    _confirm()
    n = ND + 7
    assert mw._next_block_ts(n, bt.ts(n)) == bt.ts(n + 1)
    assert bt.ts(n + 1) - bt.ts(n) in (0, 1)


# ── svr_shot: путь 1 после Denim ─────────────────────────────────────────────

def _fees(tip_gwei=0.15, base_gwei=0.02):
    tip = int(tip_gwei * 1e9)
    return {"maxFeePerGas": int(base_gwei * 3 * 1e9) + tip, "maxPriorityFeePerGas": tip}


def test_denim_shot_gating(monkeypatch):
    from workers import svr_shot as s
    monkeypatch.setattr(config, "SVR_NO_UNLOCK_NSTAR", True, raising=False)
    shot = {"n_star": ND + 50, "kind": "round"}
    assert not s._denim_shot(shot) and not s._nstar_no_unlock(shot)   # цепь ещё не подтвердила
    _confirm()
    assert s._denim_shot(shot) and s._nstar_no_unlock(shot)
    assert not s._nstar_no_unlock({"n_star": ND + 50, "kind": "transmit"})
    assert not s._nstar_no_unlock({"n_star": ND - 3, "kind": "round"})
    assert not s._nstar_no_unlock(None)
    monkeypatch.setattr(config, "SVR_NO_UNLOCK_NSTAR", False, raising=False)
    assert not s._nstar_no_unlock(shot)
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_RACE", True, raising=False)
    assert s._denim_tail_race(shot) and not s._denim_tail_race({"n_star": ND + 50, "kind": "transmit"})
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_RACE", False, raising=False)
    assert not s._denim_tail_race(shot)


def _eth(monkeypatch, price=3500.0):
    import cache.price_cache as pc
    monkeypatch.setattr(pc, "get_price", lambda sym: price if sym == "WETH" else 0.0)


def test_denim_tail_fees_race_capped(monkeypatch):
    from workers import svr_shot as s
    _eth(monkeypatch)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_LOSS_MAX_PCT", 0.10, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_GAS", 90_000, raising=False)
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_TIP_MAX_GWEI", 15.0, raising=False)
    tail = int(0.15e9)
    # крупная позиция: 35% от $200 на 600k газа ≈ 33 gwei → потолок 15; баланс 0.05 ETH держит
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(0.05e18), None, tail)
    assert f["maxPriorityFeePerGas"] == int(15e9)
    assert f["maxFeePerGas"] - f["maxPriorityFeePerGas"] == _fees()["maxFeePerGas"] - _fees()["maxPriorityFeePerGas"]
    # мелочь: 35% от $0.5 на 600k ≈ 0.08 gwei → пол tail 0.15
    f = s._denim_tail_fees(_fees(), 0.5, 600_000, 800_000, int(0.05e18), None, tail)
    assert f["maxPriorityFeePerGas"] == tail
    # бедная полоса: проигрыш ≤ 10% баланса на 90k газа → 0.004 ETH·0.1/90k ≈ 4.4 gwei
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(0.004e18), None, tail)
    assert tail <= f["maxPriorityFeePerGas"] <= int(0.1 * 0.004e18 / 90_000) + 1
    assert 800_000 * f["maxFeePerGas"] <= int(0.004e18)
    # потолок совместного плана ниже потолка Denim
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(0.05e18), int(3e9), tail)
    assert f["maxPriorityFeePerGas"] == int(3e9)


def test_denim_tail_fees_pct_no_fixed_cap(monkeypatch):
    """PCT (05.11): без фикс. потолка ставка = доля оценки; держат её только бюджет полосы, BL и GAS_TIP_MAX_WEI."""
    from workers import svr_shot as s
    _eth(monkeypatch, 2400.0)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_LOSS_MAX_PCT", 0.10, raising=False)
    monkeypatch.setattr(config, "SVR_SKIP_GAS", 90_000, raising=False)
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_TIP_MAX_GWEI", 0.0, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", int(300e9), raising=False)
    tail = int(0.15e9)
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_TIP_PCT", 0.20, raising=False)
    # $200 на 600k газа: 20% (не общие 35%) → 0.2·200/2400/600k ≈ 27.8 gwei; полоса 1 ETH держит, BL ≈ 1111 gwei
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(1e18), None, tail)
    want = int(0.20 * 200.0 / 2400.0 * 1e18 / 600_000)
    assert abs(f["maxPriorityFeePerGas"] - want) <= 1 and f["maxPriorityFeePerGas"] > int(15e9)
    # крупный приз упирается в общий GAS_TIP_MAX_WEI
    f = s._denim_tail_fees(_fees(), 20_000.0, 600_000, 800_000, int(10e18), None, tail)
    assert f["maxPriorityFeePerGas"] == int(300e9)
    # бедная полоса — режет BL, как раньше (проигрыш ≤ 10% баланса)
    f = s._denim_tail_fees(_fees(), 20_000.0, 600_000, 800_000, int(0.0114e18), None, tail)
    assert f["maxPriorityFeePerGas"] * 90_000 <= int(0.1 * 0.0114e18) + 90_000
    assert 800_000 * f["maxFeePerGas"] <= int(0.0114e18)
    # потолок совместного плана по-прежнему действует
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(1e18), int(3e9), tail)
    assert f["maxPriorityFeePerGas"] == int(3e9)
    # явный фикс. потолок из .env — работает как раньше
    monkeypatch.setattr(config, "SVR_DENIM_TAIL_TIP_MAX_GWEI", 15.0, raising=False)
    f = s._denim_tail_fees(_fees(), 200.0, 600_000, 800_000, int(1e18), None, tail)
    assert f["maxPriorityFeePerGas"] == int(15e9)
