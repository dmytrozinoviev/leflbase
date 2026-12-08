"""VT2G (16.11): гонка transmit cbETH/AERO — одна цель на стоящую tx, стражи цели и пулов, проигрыш бесплатный."""
import json
import os
import time

import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6
from workers import vt2_transmit as v2

CBETH_AGG = "0x71e021bc2e8a709b72ac7b6036e5b2bf30f263d0"
MID = "0x" + "11" * 32
BOR = "0x" + "22" * 20


# ── страж цели ────────────────────────────────────────────────────────────────

def test_guard_preds_debt_not_less_collateral_not_more():
    shares, coll = 123_456, 789_000
    gp = v2.guard_preds(MID, BOR, (coll << 128) | shares)
    slot = vt.h32(v6.morpho_position_slot(MID, BOR))
    assert [g["params"]["slot"] for g in gp] == [slot, slot]
    assert gp[0]["params"]["address"].lower() == config.MORPHO_BLUE_ADDRESS.lower()
    assert gp[0]["params"]["op"] == ">=" and int(gp[0]["params"]["value"], 16) == shares
    assert int(gp[0]["params"]["mask"], 16) == (1 << 128) - 1
    assert gp[1]["params"]["op"] == "<=" and int(gp[1]["params"]["value"], 16) == coll << 128
    assert int(gp[1]["params"]["mask"], 16) == ((1 << 256) - 1) ^ ((1 << 128) - 1)


def test_guard_preds_no_debt_is_none():
    assert v2.guard_preds(MID, BOR, 5 << 128) is None


# ── ставка и допуск пулов ────────────────────────────────────────────────────

def _plan(need=1000.0, got=1100.0, ur=1.0):
    return {"route_need": need, "route_out": got, "usd_raw": ur, "route_hops": [[("0xp", "0xt")]], "cap_frac": 1.0,
            "gas": 500_000, "gas_formula": 500_000}


def test_tip_not_paying_back_is_zero(monkeypatch):
    monkeypatch.setattr(config, "VT2G_MIN_MOVE", 0.01, raising=False)
    w, x, prof = v2.g_tip_and_move(_plan(), 2000.0, 5_000_000, tol_fn=lambda g: 0.0)
    assert w == 0 and x == 0 and prof == pytest.approx(100.0)


def test_tip_full_share_when_tolerance_allows(monkeypatch):
    monkeypatch.setattr(config, "VT2G_MIN_MOVE", 0.01, raising=False)
    monkeypatch.setattr(config, "VT2G_PROFIT_PCT", 0.6, raising=False)
    w, x, prof = v2.g_tip_and_move(_plan(), 2000.0, 5_000_000, tol_fn=lambda g: 0.05)
    exp_gas = v6._tip_gas(v6.eff_gas(_plan()), "V6_VT_SAFE_TIP_GAS_FRAC")
    want = 0.6 * 100.0 / 2000.0 * 1e18 / exp_gas / 1e9
    assert w == pytest.approx(want) and x == 0.05


def test_tip_bisects_down_to_keep_pool_tolerance(monkeypatch):
    monkeypatch.setattr(config, "VT2G_MIN_MOVE", 0.01, raising=False)
    # допуск падает со ставкой: ≥1% только до 20 gwei
    w, x, _ = v2.g_tip_and_move(_plan(), 2000.0, 5_000_000, tol_fn=lambda g: 0.02 if g <= 20 else 0.0)
    assert 15 < w <= 20 and x == 0.02


def test_tip_partial_route_is_zero():
    p = _plan()
    p["cap_frac"] = 0.7                    # маршрут не продаёт залог целиком — не ставим
    assert v2.g_tip_and_move(p, 2000.0, 5_000_000, tol_fn=lambda g: 1.0)[0] == 0


# ── выбор целей ──────────────────────────────────────────────────────────────

def _w(b, hf, debt=1000.0, mid=MID, asset="cbETH"):
    rec = {"market_id": mid, "market_params": {"lltv_wad": 860000000000000000}, "oracle": "0xO",
           "debt_usd": debt, "liq_bonus": 0.05, "collateral_symbol": asset, "debt_symbol": "USDC"}
    return {"asset": asset, "borrower": b, "record": rec, "state": {"hf": hf}, "price": 2500.0, "round": 1,
            "ts": time.time()}


def test_candidates_reach_prize_and_order(monkeypatch):
    from workers import svr_shot
    monkeypatch.setattr(svr_shot, "feed_exponent", lambda o, s, fetch=True: 1)
    warm = [_w("0xa", 1.010, 1000.0), _w("0xb", 1.005, 4000.0), _w("0xc", 1.002, 100.0), _w("0xd", 1.20, 9e6),
            _w("0xe", 0.99, 9e6)]
    c = v2.g_candidates(warm, 0.03, 30.0)
    assert [x[3]["borrower"] for x in c] == ["0xb", "0xa"]      # 0xc приз $5 < $30; 0xd вне 3%; 0xe уже < 1
    assert c[0][0] == pytest.approx(200.0) and c[0][2] == -1


# ── постановка / цикл ────────────────────────────────────────────────────────

@pytest.fixture
def genv(monkeypatch, tmp_path):
    import core.kill_switch as ks
    from cache import operator_pool as op
    from services import base_time as bt
    st = {"next": 7, "reset": [], "sent": [], "round": 40000, "receipt": None, "head": 100, "chain_nonce": 7,
          "bal_tip": None}
    monkeypatch.setattr(config, "VT2G_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "VT2G_STOP_FILE", str(tmp_path / "vt2g_stop.json"), raising=False)
    monkeypatch.setattr(config, "VT2G_LIFETIME_BLOCKS", 30, raising=False)
    monkeypatch.setattr(op, "allocate_nonce_for", lambda a: st.__setitem__("next", st["next"] + 1) or st["next"] - 1)
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: st["reset"].append(n) or st.__setitem__("next", n))
    monkeypatch.setattr(bt, "first_block_at", lambda t: st["head"])
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", 0.0)
    ks.KILL_EVENT.clear()
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)

    class _L:
        address = "0x16a8bF8cE317974ab660082E82283319321b91B2"
    monkeypatch.setattr(v2, "_lane", lambda: _L())
    monkeypatch.setattr(vt, "chain_nonce", lambda a: st["chain_nonce"])
    guard = [{"type": "storage", "params": {"slot": "g1"}}, {"type": "storage", "params": {"slot": "g2"}},
             {"type": "storage", "params": {"slot": "pool"}}]
    opp = {"calldata": b"x", "gas": 450_000, "thr": 2475_00000000, "n": 1, "pair": "cbETH/USDC", "borrowers": [BOR],
           "usd_raw": 10 ** 6, "src": "vt2g", "path": "vt2g", "asset": "cbETH", "agg": CBETH_AGG, "direction": -1,
           "value": 400.0, "prize": 500.0, "market": MID, "ratio": 0.99, "tip_gwei": 300.0, "move": 0.02,
           "extra_preds": guard, "desc": "VT2G test"}
    monkeypatch.setattr(v2, "_morpho_opp_guarded", lambda: dict(opp))
    monkeypatch.setattr(v2, "_morpho_opp", lambda: (_ for _ in ()).throw(AssertionError("VT2 пачка в режиме VT2G")))
    monkeypatch.setattr(v2, "_mw_opp", lambda: (_ for _ in ()).throw(AssertionError("Moonwell в режиме VT2G")))
    monkeypatch.setattr(v2, "layout_ok", lambda a: True)
    monkeypatch.setattr(v2, "read_round", lambda a: st["round"])

    def tip_for(acct, gas, want, mn=None):
        st["tip_min"] = mn
        return int(want * 1e9) if st["bal_tip"] is None else st["bal_tip"]
    monkeypatch.setattr(v2, "_tip_for", tip_for)

    def send(acct, nonce, plan, preds, tip, fee_floor=0):
        st["sent"].append((nonce, preds, tip))
        return True, f"0xh{len(st['sent'])}", tip + 1
    monkeypatch.setattr(v2, "_send", send)
    monkeypatch.setattr(v2, "_receipt", lambda hs: st["receipt"])
    monkeypatch.setattr(v2, "_rpc", lambda m, p: hex(st["head"]) if m == "eth_blockNumber" else (_ for _ in ()).throw(
        AssertionError(m)))
    v2._pending.clear()
    v2._stale.clear()
    v2._scan_at[0] = 0.0
    monkeypatch.setattr(config, "VT2_SCAN_SEC", 0.0, raising=False)
    yield st
    v2._pending.clear()
    v2._stale.clear()


def test_place_guarded_preds_lifetime_and_tip(genv):
    v2.tick()
    nonce, preds, tip = genv["sent"][0]
    assert nonce == 7 and tip == int(300.0 * 1e9)
    assert genv["tip_min"] == pytest.approx(config.VT2G_TIP_MIN_GWEI)
    assert preds[0]["params"]["slot"] == vt.h32(v2.tx_slot(40001))           # answer(R+1) ≠ 0
    assert preds[1]["params"]["op"] == "<"                                   # пересёк порог
    assert preds[2] == vt.pred_block("<=", 100 + 30)                         # короткое окно VT2G
    assert [p["params"]["slot"] for p in preds[3:]] == ["g1", "g2", "pool"]  # стражи цели и пулов
    assert v2._pending["src"] == "vt2g" and v2._pending["ub"] == 130


def test_balance_cap_never_raises_tip(genv):
    genv["bal_tip"] = int(350e9)                                             # снап/баланс не поднимает ставку
    v2.tick()
    assert genv["sent"][0][2] == int(300e9)
    v2._pending.clear()
    genv["bal_tip"] = int(120e9)                                             # баланс режет — ставим ниже (условие
    v2.tick()                                                                # пулов посчитано на 300: консервативно)
    assert genv["sent"][1][2] == int(120e9)


def test_round_without_cross_no_replace_then_reschedule_after_expiry(genv):
    v2.tick()
    genv["round"] = 40001                                                    # R+1 пришёл, порог не пересёк
    v2.on_transmit("cbETH", 40001)
    v2.tick()
    assert len(genv["sent"]) == 1                                            # без замены ×1.2
    genv["head"] = 100 + 30 + 3                                              # окно истекло, nonce не израсходован
    v2.tick()
    assert genv["reset"] == [7] and len(genv["sent"]) == 2
    nonce2, preds2, tip2 = genv["sent"][1]
    assert nonce2 == 7 and tip2 == int(300e9)                                # тот же nonce, та же ставка, R+2
    assert preds2[0]["params"]["slot"] == vt.h32(v2.tx_slot(40002))


def test_renew_window_does_not_bump(genv):
    v2.tick()
    genv["head"] = 100 + 30 - 2                                              # в окне продления
    v2.tick()
    assert len(genv["sent"]) == 1


def test_empty_landing_stops_vt2g(genv, monkeypatch):
    from tg import notifier
    sent_tg = []
    monkeypatch.setattr(notifier, "send_direct", lambda t: sent_tg.append(t))
    from services import liq_attribution as la
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 300.0})
    monkeypatch.setattr(la, "morpho_takers", lambda b, a, z: {})
    monkeypatch.setattr(v2, "_record_result", lambda *a, **k: None)
    rpc0 = v2._rpc
    monkeypatch.setattr(v2, "_rpc", lambda m, p: {} if m == "eth_getBlockByNumber" else rpc0(m, p))
    v2.tick()
    genv["receipt"] = {"blockNumber": hex(120), "transactionIndex": "0x5", "status": "0x1", "transactionHash": "0xh1",
                       "gasUsed": hex(90_000), "effectiveGasPrice": hex(int(300e9)), "logs": []}
    genv["chain_nonce"] = 8
    genv["round"] = 40001
    v2.tick()
    assert v2.g_stopped() and "пустая посадка" in v2.g_stopped()["why"]
    assert not v2.enabled()
    assert any("VT2G остановлен" in t for t in sent_tg)
    os.remove(config.VT2G_STOP_FILE)                                         # ручное снятие
    assert v2.g_stopped() is None


def test_reverted_landing_stops_vt2g(genv, monkeypatch):
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda t: None)
    from services import liq_attribution as la
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 300.0})
    monkeypatch.setattr(v2, "_record_result", lambda *a, **k: None)
    rpc0 = v2._rpc
    monkeypatch.setattr(v2, "_rpc", lambda m, p: {} if m == "eth_getBlockByNumber" else rpc0(m, p))
    v2.tick()
    genv["receipt"] = {"blockNumber": hex(120), "transactionIndex": "0x5", "status": "0x0", "transactionHash": "0xh1",
                       "gasUsed": hex(90_000), "effectiveGasPrice": hex(int(300e9)), "logs": []}
    genv["chain_nonce"] = 8
    v2.on_transmit("cbETH", 40001)
    genv["round"] = 40001
    v2.tick()
    assert "ревёрт" in v2.g_stopped()["why"]


def test_successful_landing_does_not_stop(genv, monkeypatch):
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda t: None)
    from services import liq_attribution as la
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 300.0})
    monkeypatch.setattr(v2, "_record_result", lambda *a, **k: None)
    from services import owner_sweep_trigger
    monkeypatch.setattr(owner_sweep_trigger, "kick", lambda why: None)
    rpc0 = v2._rpc
    monkeypatch.setattr(v2, "_rpc", lambda m, p: {} if m == "eth_getBlockByNumber" else rpc0(m, p))
    from web3 import Web3
    t_bl = "0x" + Web3.keccak(text="BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)").hex() \
        .removeprefix("0x")
    data = "0x" + (0).to_bytes(32, "big").hex() + (1).to_bytes(32, "big").hex() + (0).to_bytes(64, "big").hex() \
        + (150 * 10 ** 6).to_bytes(32, "big").hex()
    v2.tick()
    genv["receipt"] = {"blockNumber": hex(120), "transactionIndex": "0x5", "status": "0x1", "transactionHash": "0xh1",
                       "gasUsed": hex(300_000), "effectiveGasPrice": hex(int(300e9)),
                       "logs": [{"topics": [t_bl], "data": data}]}
    genv["chain_nonce"] = 8
    genv["round"] = 40001
    v2.tick()
    assert v2.g_stopped() is None


def test_stop_file_disables_and_status_shows(genv):
    with open(config.VT2G_STOP_FILE, "w") as f:
        json.dump({"why": "тест"}, f)
    assert v2.g_stopped()["why"] == "тест"
    assert "mode=VT2G STOP" in v2.status_line()


def test_vt2g_off_keeps_old_sources(monkeypatch):
    monkeypatch.setattr(config, "VT2G_ENABLED", False, raising=False)
    called = []
    monkeypatch.setattr(v2, "_morpho_opp", lambda: called.append("v6") or None)
    monkeypatch.setattr(v2, "_mw_opp", lambda: called.append("mw") or None)
    monkeypatch.setattr(v2, "_morpho_opp_guarded", lambda: called.append("g") or None)
    v2._opportunities()
    assert called == ["v6", "mw"]
