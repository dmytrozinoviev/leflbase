"""V6 (30.10): пачка MorphoBatchLiquidatorV6 по отрезанным целям раунда (хвост после разлока Atlas)."""
import json
import os
import time

import pytest

import config
from workers import v6_batch as v6

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBBTC = "0xcbB7C0000aB88B473b1f5aFd9ef808440eed33Bf"
ORACLE = "0x663BECd10daE6C4A3Dcd89F1d76c1174199639B9"
IRM = "0x46415998764C29aB2a25CbeA6254146D50D22687"
POOL = "0x160D7E9d948B16c163332a277b393c288408eb12"
P_OLD = 764534935580000000000000000000000000000      # 53298518
P_NEW = 762164200000000000000000000000000000000      # после разлока 53298519


def _rec(mid="0x9103c3b4", coll="cbBTC", debt="USDC"):
    return {"market_id": mid, "collateral_symbol": coll, "debt_symbol": debt, "loan_decimals": 6,
            "oracle_price": P_OLD, "borrow_raw": 1_000_000_000, "collateral_raw": 1_400_000,
            "market_params": {"loanToken": USDC, "collateralToken": CBBTC, "oracle": ORACLE, "irm": IRM,
                              "lltv_wad": 860000000000000000}}


def test_encode_matches_forge_abi():
    path = os.path.join(os.path.dirname(__file__), "..", "contracts", "out_forge",
                        "MorphoBatchLiquidatorV6.sol", "MorphoBatchLiquidatorV6.json")
    if not os.path.exists(path):
        pytest.skip("forge build не запускался")
    ids = json.load(open(path))["methodIdentifiers"]
    sel = next(v for k, v in ids.items() if k.startswith("batch("))
    data = v6.encode_batch((USDC, CBBTC, ORACLE, IRM, 860000000000000000), ["0x" + "11" * 20, "0x" + "22" * 20],
                           1, 2, 3, 4, 5, [(6000, [(0, POOL, USDC, b"")]), (0, [(0, POOL, USDC, b"")])])
    assert data[:4].hex() == sel
    from eth_abi import decode
    out = decode(["(address,address,address,address,uint256)", "address[]", "uint256", "uint256", "uint256",
                  "uint256", "uint256", "(uint256,(uint8,address,address,bytes)[])[]"], data[4:])
    assert [x.lower() for x in out[1]] == ["0x" + "11" * 20, "0x" + "22" * 20]
    assert out[2:7] == (1, 2, 3, 4, 5)
    assert out[7][0][0] == 6000 and out[7][1][0] == 0


def test_predicted_price_direction():
    mult = P_NEW / P_OLD
    assert v6.predicted_price(_rec(), {"cbBTC", "tBTC"}, mult) == pytest.approx(P_NEW, rel=1e-12)
    # актив раунда — заём: цена залога в займе растёт
    assert v6.predicted_price(_rec(coll="WETH", debt="cbBTC"), {"cbBTC"}, mult) > P_OLD


def test_gate_only_when_round_lowers_price():
    g = v6.gate_price(P_NEW, P_OLD)
    assert P_NEW < g < P_OLD
    assert v6.gate_price(P_OLD, P_OLD) == 0          # раунд цену не роняет — стоящим не стрелять
    assert v6.gate_price(0, P_OLD) == 0


def test_select_skips_v5_top_and_groups_markets():
    cands = [(f"0x{i:040x}", _rec("0xA" if i % 2 else "0xB"), None, 0.99, 100 - i) for i in range(20)]
    g = v6.select(cands, 12, 3)
    assert set(g) == {"0xA", "0xB"}
    assert all(len(v) <= 3 for v in g.values())
    picked = {b for v in g.values() for b, _ in v}
    assert not picked & {c[0] for c in cands[:12]}


def test_pool_operators_exclude_v6_lane(monkeypatch):
    from core.adapters.registry import get_adapter
    ad = get_adapter("morpho")
    ops = ad._operators
    if not ops:
        pytest.skip("нет ключей Morpho в окружении теста")
    lane = ops[-1].address
    monkeypatch.setattr(config, "V6_LANE", lane, raising=False)
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", True, raising=False)
    assert lane not in [a.address for a in ad.pool_operators]
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", False, raising=False)
    assert lane in [a.address for a in ad.pool_operators] or ad.primary_account.address == lane


def _st(t_star, unlocked=0.0):
    return {"asset": "cbBTC", "syms": {"cbBTC", "tBTC"}, "round": 1, "n_star": 10, "t_star": t_star,
            "ev_block": 1, "plans": [{"gate": 1, "calldata": b"", "gas": 1}, {"gate": 0, "calldata": b"", "gas": 1}],
            "unlocked_at": unlocked, "post": 0, "sent": [], "planned_at": time.time()}


def test_spray_standing_then_race(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append((p["gate"], kind)) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 2, raising=False)
    st = _st(time.time() + 0.6)

    def unlock_later():
        time.sleep(0.3)
        st["unlocked_at"] = time.time()
    import threading
    threading.Thread(target=unlock_later, daemon=True).start()
    v6._spray(st, standing=True)
    standing = [s for s in sent if s[1] == "standing"]
    race = [s for s in sent if s[1] == "race"]
    assert standing and all(g == 1 for g, _ in standing)        # без порога цены — не стоим
    assert len(race) == 2 * 2                                     # 2 выстрела гонки × 2 плана


def test_spray_without_standing_only_race(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda st, p, tip, kind: sent.append(kind) or True)
    monkeypatch.setattr(config, "V6_POST_UNLOCK_SHOTS", 1, raising=False)
    st = _st(time.time() + 0.4, unlocked=time.time())
    v6._spray(st, standing=False)
    assert sent == ["race", "race"]


def test_spray_stops_after_nstar(monkeypatch):
    sent = []
    monkeypatch.setattr(v6, "_send", lambda *a: sent.append(1) or True)
    monkeypatch.setattr(config, "V6_SPRAY_AFTER_NSTAR_SEC", 0.0, raising=False)
    t0 = time.time()
    v6._spray(_st(time.time() - 1), standing=True)
    assert time.time() - t0 < 0.1 and not sent


def test_budget_cap(monkeypatch):
    class A:
        address = "0x" + "ab" * 20
    monkeypatch.setattr(v6, "_lane", lambda: A())
    monkeypatch.setattr(v6, "_day", {"date": "", "start_wei": 0, "spent_wei": 0, "capped": False})
    monkeypatch.setattr(config, "V6_DAILY_CAP_USD", 1.0, raising=False)
    import cache.price_cache as pc
    monkeypatch.setattr(pc, "get_price", lambda s: 2500.0)
    bal = [10 ** 15]
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: bal[0])
    assert v6._budget_ok()
    bal[0] -= int(0.5 / 2500 * 1e18)                              # $0.50 потрачено
    assert v6._budget_ok()
    bal[0] -= int(0.6 / 2500 * 1e18)                              # $1.10
    assert not v6._budget_ok()
    assert not v6._budget_ok()                                    # до конца суток


def test_on_round_disabled_prints_plan_no_spray(monkeypatch, capsys):
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA3137E5225905E9Ab76EcAa912Afd2F0652",
                        raising=False)
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", False, raising=False)
    monkeypatch.setattr(v6, "_legs_for", lambda rec, s, p: ([(0, [(0, POOL, USDC, b"")])], 150_000))
    monkeypatch.setattr(v6, "_v5_live", lambda: True)
    import cache.price_cache as pc
    monkeypatch.setattr(pc, "get_applied_oracle_price", lambda s, max_age_s=0: 76453.4936)
    started = []
    monkeypatch.setattr(v6.threading, "Thread", lambda *a, **k: started.append(k) or type("T", (), {"start": lambda s: None})())
    cands = [(f"0x{i:040x}", _rec(), None, 0.99, 100 - i) for i in range(20)]
    shot = {"asset": "cbBTC", "syms": ["cbBTC", "tBTC"], "price": 76216.42, "round": 12705, "n_star": 53298523,
            "t_star": time.time() + 10, "ev_block": 53298517}
    v6._on_round(shot, cands)
    out = capsys.readouterr().out
    assert "[V6] plan cbBTC round=12705" in out and "cands=8 (из 20, top 12" in out
    assert "gate=on" in out and "live=off" in out
    assert not started
