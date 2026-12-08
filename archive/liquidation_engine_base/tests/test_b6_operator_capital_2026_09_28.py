"""
B6 (ревью le-base 27.09 §4.4, §10.4) — капитал операторов.

1. Heartbeat [OPERATORS] печатал `≤$∞` для кошельков с 0.0013 ETH: потолок считался с
   мягким капом 0.05 gwei, а в честной гонке (H2-3) кап снят. `race=True` даёт честный
   потолок той же формулой, что и ставка.
2. `MORPHO_LANE_BY_BALANCE`: в параллельной пачке крупнейший приз получает самый
   богатый кошелёк. Выключено — выбор лейна байт-в-байт прежний.
"""
from types import SimpleNamespace

import pytest

import config
from cache import operator_pool as op_pool
from cache.gas_cache import get_fire_tip_wei, max_signable_profit_usd, update_base_fee_wei
from cache.price_cache import update_price
import workers.sniper_loop as sl

GWEI = 1_000_000_000
GAS_LIMIT = 1_400_000
ETH_USD = 2690.0


@pytest.fixture(autouse=True)
def _gas(monkeypatch):
    update_price("WETH", ETH_USD)
    update_base_fee_wei(int(0.005 * GWEI))
    monkeypatch.setattr(config, "GAS_TIP_SOFT_CAP_WEI", int(0.05 * GWEI), raising=False)
    monkeypatch.setattr(config, "GAS_TIP_RACE_UNCAPPED", True, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_MAX_WEI", int(50 * GWEI), raising=False)
    monkeypatch.setattr(config, "GAS_TIP_PROFIT_PCT", 0.15, raising=False)
    monkeypatch.setattr(config, "GAS_TIP_EXPECTED_GAS", 800_000, raising=False)


# ── 1. потолок подписуемого приза в гонке ────────────────────────────────────

def test_thin_operator_calm_is_infinite_but_race_is_finite():
    """Прод 27.09: KEY_1 = 0.00126 ETH. Вне гонки ставка капнута → ∞ верно; в гонке — нет."""
    bal = int(0.00126e18)
    assert max_signable_profit_usd(bal, GAS_LIMIT) == float("inf")
    race = max_signable_profit_usd(bal, GAS_LIMIT, race=True)
    assert 0.0 < race < 20.0, race          # ≈ $12 — порядок, записанный в ревью


def test_race_ceiling_is_the_inverse_of_the_race_tip():
    bal = int(0.05e18)
    ceiling = max_signable_profit_usd(bal, GAS_LIMIT, race=True)
    assert 0.0 < ceiling < float("inf")
    at = get_fire_tip_wei(est_profit_usd=ceiling, gas_limit=GAS_LIMIT, race=True)
    over = get_fire_tip_wei(est_profit_usd=ceiling * 2, gas_limit=GAS_LIMIT, race=True)
    assert at * GAS_LIMIT <= bal < over * GAS_LIMIT


def test_race_ceiling_respects_uncapped_flag(monkeypatch):
    """GAS_TIP_RACE_UNCAPPED=0 → гонка тоже капнута → потолок снова ∞, как у ставки."""
    monkeypatch.setattr(config, "GAS_TIP_RACE_UNCAPPED", False, raising=False)
    assert max_signable_profit_usd(int(0.00126e18), GAS_LIMIT, race=True) == float("inf")


# ── 2. лейн по балансу ────────────────────────────────────────────────────────

class _Acct(SimpleNamespace):
    pass


_OPS = [_Acct(address=f"0x{i:040x}") for i in (1, 2, 3, 4)]   # KEY_1..4 в порядке .env


@pytest.fixture
def _pool(monkeypatch):
    ad = SimpleNamespace(pool_operators=list(_OPS), primary_account=None, name="morpho")
    monkeypatch.setattr(sl._adapters, "get_adapter_for", lambda pos: ad)
    monkeypatch.setattr(sl._op_pool, "is_registered", lambda a: True)
    bals = {}
    monkeypatch.setattr(sl._op_pool, "get_balance_wei",
                        lambda addr, *a, **k: bals.get(addr, 0))
    return bals


def _cand(debt_usd):
    return ("0xborrower", SimpleNamespace(debt_amount=debt_usd, protocol="morpho"), 0.99)


def test_flag_off_is_the_old_round_robin(monkeypatch, _pool):
    monkeypatch.setattr(config, "MORPHO_LANE_BY_BALANCE", False, raising=False)
    _pool[_OPS[3].address] = int(0.05e18)                  # богатый KEY_4 — игнорируется
    batch = [_cand(10), _cand(80_000), _cand(30_000)]
    assert sl._morpho_batch_lanes(batch, 0) == [_OPS[0], _OPS[1], _OPS[2]]
    assert sl._morpho_batch_lanes(batch, 1) == [_OPS[1], _OPS[2], _OPS[3]]


def test_cascade_15_09_biggest_prize_gets_the_funded_wallet(monkeypatch, _pool):
    """Каскад 15.09 в одном тике: $10k-приз (долг $79.6k) не первый по срочности."""
    monkeypatch.setattr(config, "MORPHO_LANE_BY_BALANCE", True, raising=False)
    _pool.update({_OPS[0].address: int(0.00126e18), _OPS[1].address: int(0.00141e18),
                  _OPS[2].address: int(0.05e18), _OPS[3].address: int(0.00147e18)})
    batch = [_cand(38_570), _cand(79_623), _cand(37_965), _cand(33_488)]
    lanes = sl._morpho_batch_lanes(batch, 0)
    assert lanes[1] is _OPS[2]                              # $79.6k → пополненный KEY_3
    assert lanes[0] is _OPS[3]                              # второй приз → второй баланс
    assert len({a.address for a in lanes}) == 4             # nonce-лейны не делятся


def test_flag_on_unknown_balances_keep_key_order(monkeypatch, _pool):
    """Баланс ещё не прочитан (0) → порядок KEY_1..4, лейны всё равно раздаются по призу."""
    monkeypatch.setattr(config, "MORPHO_LANE_BY_BALANCE", True, raising=False)
    batch = [_cand(5), _cand(500)]
    assert sl._morpho_batch_lanes(batch, 0) == [_OPS[1], _OPS[0]]


def test_flag_on_empty_pool_falls_back(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_LANE_BY_BALANCE", True, raising=False)
    ad = SimpleNamespace(pool_operators=[], primary_account=None, name="morpho")
    monkeypatch.setattr(sl._adapters, "get_adapter_for", lambda pos: ad)
    monkeypatch.setattr(sl, "_pick_protocol_lane", lambda p, i: None)
    assert sl._morpho_batch_lanes([_cand(1)], 0) == [None]
    assert sl._morpho_batch_lanes([], 0) == []


def test_op_pool_cache_is_what_heartbeat_writes():
    """Ранжирование читает тот же кэш, куда heartbeat кладёт баланс (без лишних RPC)."""
    addr = "0x00000000000000000000000000000000000000b6"
    op_pool.set_balance_wei(addr, 123)
    assert op_pool.get_balance_wei(addr) == 123
