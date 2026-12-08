"""VTC (06.11, cbXRP 2301 блок 53791459): VT6 цепочкой на одной полосе — крупные остатки Atlas отдельными условными
tx со ставкой от своего приза, хвост пачкой последним nonce. Проба VTC: секвенсер проверяет баланс каждой tx отдельно
(3 × 60% баланса приняты), цепочка ложится в один блок подряд."""
import time

import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)


def _c(i, prize):
    return (f"0x{i:040x}", {}, 0.99, 0.99, prize)


def test_singles_pick_largest_above_threshold(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_SINGLE_MIN_USD", 30.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_MAX", 2, raising=False)
    left = [_c(1, 95.0), _c(2, 64.8), _c(3, 60.1), _c(4, 25.0)]       # уже крупнейшие вперёд (vt_leftover)
    assert [c[4] for c in v6.vt_singles_pick(left)] == [95.0, 64.8]
    monkeypatch.setattr(config, "V6_VT_SINGLE_MAX", 0, raising=False)
    assert v6.vt_singles_pick(left) == []


@pytest.fixture
def chain(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.04e18))
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GWEI", 150.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 25.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_BALANCE_USE", 0.9, raising=False)
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 13_106.0
    st["vt_singles"] = [{"calldata": b"\x05", "gas": 1_000_000, "pair": "x", "prize": 60.0},
                        {"calldata": b"\x06", "gas": 1_000_000, "pair": "x", "prize": 311.0}]
    st["vt_plans"] = [{"calldata": b"\x07", "gas": 1_400_000, "pair": "x", "prize": 40.0}]
    st["vt_prize"] = 411.0
    return st


def test_chain_orders_singles_by_tip_then_tail(env, chain):
    assert v6._vt_start(chain) == "sent"
    tips = [tx["maxPriorityFeePerGas"] for tx in _Acct.signed]
    nonces = [tx["nonce"] for tx in _Acct.signed]
    assert nonces == [50, 51, 52]
    # $311: 35% → 49.5 gwei, режет баланс одной tx: 0.04 × 0.9 / 1M − base×4 ≈ 35.98; $60 → 9.5; хвост $40 / 1.4M → 4.5
    assert tips[0] == pytest.approx(35.98e9, rel=1e-3)
    assert tips[1] == pytest.approx(9.545e9, rel=1e-2)
    assert tips[2] == pytest.approx(4.545e9, rel=1e-2)
    assert [e["kind"] for e in env["watch"][0][0]] == ["single", "single", "tail"]


def test_chain_balance_is_per_tx_not_sum(env, chain):
    # Σ лимит × maxFee цепочки ≈ 0.052 ETH > баланса 0.04 — всё равно ставим все (проба VTC: проверка по каждой tx)
    assert v6._vt_start(chain) == "sent"
    commit = sum(tx["gas"] * tx["maxFeePerGas"] for tx in _Acct.signed) / 1e18
    assert commit > 0.04 and len(env["sent"]) == 3
    for tx in _Acct.signed:
        assert tx["gas"] * tx["maxFeePerGas"] <= 0.04e18 * 0.9 + 1


def test_chain_renew_scales_each_tip(env, chain, monkeypatch):
    assert v6._vt_start(chain) == "sent"
    entries, ctx = env["watch"][0]
    _Acct.signed.clear()
    monkeypatch.setattr(v6, "_base_wei", lambda: 5_000_000)
    new_ref = int(ctx["tip"] * 1.2) + 1
    v6._resend(chain, _Acct(), entries, [], new_ref, "renew", replace=True)
    for e, tx in zip(entries, _Acct.signed):
        assert tx["maxPriorityFeePerGas"] >= int(e["tip0"] * 1.2)          # каждая — ×bump от своей
    tips = [tx["maxPriorityFeePerGas"] for tx in _Acct.signed]
    assert tips == sorted(tips, reverse=True)
    assert ctx["gas_total"] == 1_000_000                                   # тяжёлая tx — опорная одиночная


def test_on_round_builds_singles_and_tail_apart(monkeypatch):
    built = []
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(config, "V6_SIBLING_DEDUP", False, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFTOVER_MAX_USD", 100.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_MIN_USD", 30.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_MAX", 4, raising=False)
    monkeypatch.setattr(config, "V6_VT_DUST_MAX_USD", 0.0, raising=False)    # VTD — свой тест
    monkeypatch.setattr(v6, "enabled", lambda: True)
    monkeypatch.setattr(v6, "vt_enabled", lambda: True)
    monkeypatch.setattr(v6, "standing_enabled", lambda: False)
    monkeypatch.setattr(v6, "_skip_top", lambda: 0)

    def build(asset, round_, groups, syms, mult, deadline, **kw):
        bs = [b for recs in groups.values() for b, _ in recs]
        built.append(bs)
        return [{"calldata": b"\x01", "gas": 500_000, "pair": "X/USDC", "mid": "m" * 10, "n": len(bs),
                 "gate": False, "legs": 1, "borrowers": bs}]
    monkeypatch.setattr(v6, "_build_plans", build)
    seen = {}
    monkeypatch.setattr(v6, "_vt_start", lambda st: seen.update(st) or "sent")
    monkeypatch.setattr(v6, "_arm_summary", lambda st: None)
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_applied_oracle_price", lambda a, max_age_s=0: 1.0)
    recs = [(f"0x{i:040x}", {"market_id": "m", "market_params": {"lltv_wad": 1}}, 0.99, 0.99, p)
            for i, p in enumerate([5000.0, 64.8, 60.1, 20.0, 9.0])]
    v6._on_round({"asset": "cbXRP", "round": 2302, "n_star": 100, "t_star": time.time() + 30, "price": 1.0,
                  "ev_block": 0}, recs)
    assert [p["prize"] for p in seen["vt_singles"]] == [64.8, 60.1]
    assert seen["vt_plans"][0]["borrowers"] == [recs[3][0], recs[4][0]]   # хвост — без одиночных
    assert seen["vt_plans"][0]["prize"] == pytest.approx(29.0)
    assert seen["vt_prize"] == pytest.approx(153.9)


def test_vt_budget_is_net_loss_not_spend(env, monkeypatch):
    # VTB: пролив — газ $300 при профите $900 → не стоп (старый потолок $80 убыли баланса заморозил бы VT6)
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0, raising=False)
    monkeypatch.setattr(v6, "_budget_ok", lambda: False)                 # потолок «стоящих» VT6 больше не касается
    v6.vt_day_add(300.0, 900.0)
    assert v6.vt_budget_ok()
    assert v6._vt_start(_st(plans=1)) == "sent"


def test_vt_budget_stops_on_series_of_empty_landings(env, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 60.0, raising=False)
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda t, chat_id=None: None)
    for _ in range(25):
        v6.vt_day_add(2.5, 0.0)                                          # 25 пустых посадок × $2.50
    assert not v6.vt_budget_ok()
    assert v6._vt_start(_st(plans=1)) == "skip" and env["sent"] == []
    monkeypatch.setattr(config, "V6_VT_DAILY_NET_LOSS_USD", 0.0, raising=False)
    assert v6.vt_budget_ok()                                             # 0 — без стопа


def test_tg_result_books_vt_day(monkeypatch):
    from services import liq_attribution as la
    from tg import notifier
    from services import owner_sweep_trigger as ost
    v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0, rounds=0, capped=False)
    monkeypatch.setattr(notifier, "send_direct", lambda t, chat_id=None: None)
    monkeypatch.setattr(ost, "kick", lambda why="": None)
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: {"gasUsed": hex(1_000_000), "effectiveGasPrice": hex(10 ** 10)})
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 10.0})
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: {})
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2000.0)
    from web3 import Web3
    t = "0x" + Web3.keccak(text=v6._T_LIQ).hex().removeprefix("0x")
    data = bytes(32) + (3).to_bytes(32, "big") + bytes(64) + (50_000_000).to_bytes(32, "big") + bytes(32)
    lg = {"topics": [t], "data": "0x" + data.hex(), "transactionHash": "0xours", "blockNumber": hex(1),
          "transactionIndex": hex(5)}
    st = {"asset": "cbXRP", "round": 1, "ev_block": 1, "plans": [{"mid": "0x" + "00" * 32, "usd_raw": 10 ** 6,
                                                                  "borrowers": []}],
          "sent": [("0xours", "vt", 0.0)]}
    v6._tg_result(st, [lg], 1, 3, {}, None)
    d = v6.vt_day()
    assert d["gas_usd"] == pytest.approx(20.0) and d["profit_usd"] == pytest.approx(50.0) and d["rounds"] == 1
