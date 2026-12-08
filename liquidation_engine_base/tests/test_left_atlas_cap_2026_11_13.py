"""LEFT (13.11, ревью ночи 12→13.11): Atlas берёт ≤ 30 ликвидаций за metacall — цели ниже потолка своей цепочкой на
отдельной полосе V6_VT_LEFT_LANE (голова VTS2 главной полосы их не держит)."""
import pytest

import config
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)

LEFT_LANE = "0xedbd00e52545161e682f92bf1d0c81355f533c19"
MID = "0x9103c3b4e834476c9a62ea009ba2c884ee42e94e6e314a26f04d312434191836"


def _cands(prizes):
    return [(f"0x{i + 1:040x}", {"market_id": MID, "borrow_shares": 10 ** 12 + i}, 0.99, 0.99, p)
            for i, p in enumerate(prizes)]


# блок 56699199 (13.11 00:37): Atlas 30 целей (мин. долг $4.36k), вне — $185, $175, $153, $113 … (65 целей)
ATLAS = [31984.5, 19551.4, 9799.8, 8653.0, 6475.3] + [400.0 - i for i in range(25)]
LEFT = [184.9, 175.3, 153.5, 113.4, 102.6, 99.9, 95.8, 90.3, 88.3, 79.3, 30.0, 12.0, 4.0, 1.0]


@pytest.fixture
def left_cfg(monkeypatch):
    monkeypatch.setattr(config, "V6_ATLAS_CAP", 30, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_LANE", LEFT_LANE, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_CHUNK", 8, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_MAX_ITEMS", 40, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_MIN_USD", 5.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_TIP_GAS_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_TIP_GWEI", 3000.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", (), raising=False)
    # LS1 (16.11) выключен: тесты LEFT 13.11 — куски, общий лимит газа, одна доля ставки, без резерва полосы
    monkeypatch.setattr(config, "V6_VT_LEFT_SINGLE_MAX", 0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_GAS_BASE", 0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_BIG_USD", 0.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_LEFT_RESERVE_USD", 0.0, raising=False)


def test_left_pick_ranks_below_atlas_cap(left_cfg):
    chunks = v6.left_pick(_cands(ATLAS + LEFT))
    got = [c[4] for ch in chunks for c in ch]
    assert got == [p for p in LEFT if p >= 5.0]                 # ровно ранги 31+ с призом ≥ $5, крупнейшие первыми
    assert [len(ch) for ch in chunks] == [8, 4]


def test_left_pick_empty_when_atlas_takes_all(left_cfg, monkeypatch):
    assert v6.left_pick(_cands(ATLAS)) == []                    # 30 целей — Atlas возьмёт все
    monkeypatch.setattr(config, "V6_ATLAS_CAP", 0, raising=False)
    assert v6.left_pick(_cands(ATLAS + LEFT)) == []
    assert not v6.left_enabled()


def test_left_pick_caps_items(left_cfg, monkeypatch):
    monkeypatch.setattr(config, "V6_VT_LEFT_MAX_ITEMS", 5, raising=False)
    chunks = v6.left_pick(_cands(ATLAS + LEFT))
    assert [c[4] for ch in chunks for c in ch] == LEFT[:5]


def test_left_guard_on_smallest_target():
    chunk = _cands([184.9, 175.3, 30.0])
    plan = {"borrowers": [c[0] for c in chunk]}
    v6.left_guard(plan, chunk)
    assert plan["guard"] == chunk[2][0]                         # самая мелкая — её реже берут раньше нас
    # LGT (20.11): + страж на крупнейшей (верх транша взят → tx не включается)
    assert plan["extra_preds"] == [v6.vts2_predicate(MID, chunk[2][0], int(chunk[2][1]["borrow_shares"])),
                                   v6.vts2_predicate(MID, chunk[0][0], int(chunk[0][1]["borrow_shares"]))]
    assert plan["guard_top"] == chunk[0][0]
    plan2 = {"borrowers": ["0xdead"]}
    v6.left_guard(plan2, chunk)
    assert plan2["extra_preds"] == [] and "guard" not in plan2


def test_pool_operators_skip_left_lane(left_cfg, monkeypatch):
    from core.adapters.base import ProtocolAdapter

    class A:
        def __init__(self, a):
            self.address = a

    monkeypatch.setattr(config, "V6_BATCH_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_VT_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_LANE", "", raising=False)
    class Fake:
        _operators = [A(LEFT_LANE), A("0x1c1370931b3e893e13e03f3a50907db7c5024a64")]
        _primary_account = None

    ops = ProtocolAdapter.pool_operators.fget(Fake())
    assert [a.address for a in ops] == ["0x1c1370931b3e893e13e03f3a50907db7c5024a64"]


def _left_st(n_plans=2):
    st = _st(plans=1)
    st["prize"] = 104_219.0
    st["vt_left"] = [{"calldata": b"\x03" * 8, "gas": 1_200_000, "gas_formula": 1_400_000, "pair": "cbBTC/USDC",
                      "prize": 300.0 - 200.0 * i, "borrowers": [f"0x{i:040x}"],
                      "extra_preds": [{"type": "storage", "params": {"guard": i}}]} for i in range(n_plans)]
    return st


@pytest.fixture
def left_env(env, left_cfg, monkeypatch):  # noqa: F811
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(v6, "_left_lane", lambda: _Acct(LEFT_LANE))
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.10e18))
    v6._rounds.clear()
    yield env
    v6._rounds.clear()


def test_left_chain_on_own_lane_descending_tips_with_guard(left_env):
    st = _left_st()
    assert v6._vt_left_start(st) == "sent"
    s, ctx = left_env["watch"][0]
    assert ctx["lane"] == LEFT_LANE                              # не главная полоса
    assert [e["kind"] for e in s] == ["left", "left"]
    assert s[0]["tip0"] > s[1]["tip0"]                           # крупный кусок — первым, ставкой выше
    assert s[0]["tip0"] / 1e9 == pytest.approx(0.35 * 300 / 2200 * 1e9 / (0.8 * 1_400_000 * 0.625), rel=0.01)
    assert left_env["sent"][0][-1] == {"type": "storage", "params": {"guard": 0}}   # страж куска — в условиях tx
    assert [k for _h, k, _t in st["sent"]] == ["vt", "vt"]       # общий список: сводка раунда видит посадки LEFT
    assert st.get("summary_armed")


def test_left_state_sees_unlock(left_env):
    st = _left_st()
    assert v6._vt_left_start(st) == "sent"
    sl = v6._rounds[(st["asset"], int(st["round"]), "left")]
    assert sl["left_lane"] and sl["cands"] == [] and sl["vt_vts2"] is None
    v6.on_unlock("WETH")
    assert sl["unlocked_at"] > 0                                 # разлок виден — не уйдёт в N* без стражей


def test_left_lane_busy_skips(left_env):
    v6._vt_pending["0xbb"] = {"nonce": 7, "ub": 1100, "key": ("cbBTC", 1), "lane": LEFT_LANE}
    assert v6._vt_left_start(_left_st()) == "skip"
    assert left_env["sent"] == []


def test_left_lane_must_not_be_main_or_extra(left_cfg, monkeypatch):
    monkeypatch.setattr(v6, "_lane", lambda: _Acct(LEFT_LANE))
    assert v6._left_lane() is None
    monkeypatch.setattr(v6, "_lane", lambda: _Acct())
    monkeypatch.setattr(config, "V6_VT_EXTRA_LANES", (LEFT_LANE,), raising=False)
    assert v6._left_lane() is None


def test_parked_left_chain_does_not_reenter_main(monkeypatch):
    called = []
    monkeypatch.setattr(v6, "_vt_cycle", lambda st, acct, e, ctx: ctx.update(parked=True))
    monkeypatch.setattr(v6, "_vt_finish", lambda *a: None)
    monkeypatch.setattr(v6, "_vt_nstar_reenter", lambda st: called.append(st))
    v6._vt_watch({"asset": "WETH", "left_lane": True}, _Acct(LEFT_LANE), [], {})
    assert called == []
    v6._vt_watch({"asset": "WETH"}, _Acct(), [], {})
    assert len(called) == 1


def test_on_round_builds_left_apart_from_main_tail(left_cfg, monkeypatch):
    # раунд 34 целей: ранги 31–34 ($500, $60, $40, $20) — LEFT; хвост главной цепочки (< $100) их больше не берёт
    from test_review_p1p3_2026_11_10 import _p4_round
    started = []
    monkeypatch.setattr(v6, "_vt_left_start_safe", lambda st: started.append(st))
    monkeypatch.setattr(v6.threading, "Thread",
                        lambda target, args, **kw: type("T", (), {"start": lambda self: target(*args)})())
    seen, recs = _p4_round(monkeypatch, p4=False)
    left_b = {b for p in seen["vt_left"] for b in p["borrowers"]}
    assert left_b == {r[0] for r in sorted(recs, key=lambda r: -r[4])[30:]}
    assert all(p.get("extra_preds") for p in seen["vt_left"])    # свой страж у каждого куска
    tail_b = {b for p in (seen["vt_plans"] or []) for b in p["borrowers"]}
    assert not (tail_b & left_b)
    assert started and started[0]["vt_left"] is seen["vt_left"]


def test_left_chain_ordered_by_value_tip_non_increasing(left_env):
    # 15877: мелкая пачка с малым лимитом получала 125 gwei и шла первой, крупная ($4k) — 79 gwei за ней
    st = _st(plans=1)
    st["prize"] = 203_453.0
    st["vt_left"] = [
        {"calldata": b"\x03" * 8, "gas": 1_439_000, "gas_formula": 1_400_000, "pair": "cbBTC/USDC", "prize": 826.0,
         "borrowers": ["0xa"], "extra_preds": []},
        {"calldata": b"\x03" * 8, "gas": 2_288_000, "gas_formula": 2_300_000, "pair": "cbBTC/USDC", "prize": 4053.0,
         "borrowers": ["0xb"], "extra_preds": []},
        {"calldata": b"\x03" * 8, "gas": 2_406_000, "gas_formula": 2_400_000, "pair": "cbBTC/USDC", "prize": 3040.0,
         "borrowers": ["0xc"], "extra_preds": []},
    ]
    assert v6._vt_left_start(st) == "sent"
    s, _ctx = left_env["watch"][0]
    assert [e["plan"]["prize"] for e in s] == [4053.0, 3040.0, 826.0]       # по ценности
    tips = [e["tip0"] for e in s]
    assert tips == sorted(tips, reverse=True)                               # ставка следующей ≤ предыдущей


def test_left_guard_top_off_and_single(monkeypatch):
    chunk = _cands([184.9, 30.0])
    monkeypatch.setattr(config, "V6_VT_LEFT_GUARD_TOP", False, raising=False)
    plan = {"borrowers": [c[0] for c in chunk]}
    v6.left_guard(plan, chunk)
    assert len(plan["extra_preds"]) == 1 and "guard_top" not in plan
    monkeypatch.setattr(config, "V6_VT_LEFT_GUARD_TOP", True, raising=False)
    one = _cands([50.0])
    plan1 = {"borrowers": [one[0][0]]}
    v6.left_guard(plan1, one)
    assert len(plan1["extra_preds"]) == 1                       # одна цель — один страж
