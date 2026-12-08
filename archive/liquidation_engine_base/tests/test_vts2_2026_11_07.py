"""VTS2 (07.11): провалы Atlas — пачка V6 на топ-K раунда последней tx цепочки VT6 с условием validity tx на долг цели
№RANK в Morpho (borrowShares ≥ доли от плана). Невключённая tx газа не стоит (проба 85ffcd2a, 4/4)."""
import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6

from test_v6_vt_2026_11_05 import _Acct, _st, env  # noqa: F401  (фикстура)

MID = "0x" + "d4a903dc6d" + "00" * 27
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"


def _c(i, prize, mid=MID, shares=10**16):
    return (f"0x{i:040x}", {"market_id": mid, "borrow_shares": shares, "market_params": {"lltv_wad": int(0.86e18)}},
            0.99, 0.99, prize)


@pytest.fixture
def vts2_cfg(monkeypatch):
    monkeypatch.setattr(config, "V6_VTS2_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_TOP_K", 5, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_RANK", 2, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_MIN_USD", 500.0, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_TIP_GWEI", 300.0, raising=False)
    monkeypatch.setattr(config, "V6_VTS2_SHARE_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "MORPHO_BLUE_ADDRESS", MORPHO, raising=False)


def test_position_slot_matches_morpho_layout():
    # keccak(borrower · keccak(id · 2)) + 1 — та же формула, что сверена с position() на цепи 8/8 (ALS 07.11)
    from web3 import Web3
    bor = "0xe7D4dd17176771501A30016173430070d1E3267d"
    inner = Web3.keccak(bytes.fromhex(MID[2:]) + (2).to_bytes(32, "big"))
    want = int.from_bytes(Web3.keccak(bytes(12) + bytes.fromhex(bor[2:]) + inner), "big") + 1
    assert v6.morpho_position_slot(MID, bor) == want
    assert v6.morpho_position_slot(MID[2:], bor.lower()) == want            # без 0x / регистр — тот же слот


def test_pick_rank2_same_market_prize_from_rank(vts2_cfg):
    other = "0x" + "aa" * 32
    cands = [_c(1, 8096), _c(2, 6877), _c(3, 6554, mid=other), _c(4, 3334), _c(5, 50), _c(6, 9000.0, shares=0)]
    same, tgt, prize = v6.vts2_pick(cands)
    # топ-5 по призу: 9000 (без долей) 8096 6877 6554(другой рынок) 3334 → №2 = 8096
    assert tgt[0] == f"0x{1:040x}"
    assert [c[4] for c in same] == [9000.0, 8096, 6877, 3334]              # только рынок цели
    assert prize == pytest.approx(8096 + 6877 + 3334)                       # верх (№1) не в счёт


def test_pick_none_small_or_no_shares(vts2_cfg, monkeypatch):
    assert v6.vts2_pick([_c(1, 8000), _c(2, 400)]) is None                  # №2 < $500
    assert v6.vts2_pick([_c(1, 8000)]) is None                              # одна цель
    assert v6.vts2_pick([_c(1, 8000), _c(2, 900, shares=0)]) is None        # долей нет — условие не построить
    monkeypatch.setattr(config, "V6_VTS2_RANK", 6, raising=False)
    assert v6.vts2_pick([_c(i, 1000.0 * i) for i in range(1, 8)]) is None  # RANK > K


def test_predicate_storage_half_shares(vts2_cfg):
    p = v6.vts2_predicate(MID, "0x" + "01" * 20, 10**16)
    assert p["type"] == "storage"
    prm = p["params"]
    assert prm["address"] == MORPHO and prm["op"] == ">="
    assert int(prm["value"], 16) == 5 * 10**15 and int(prm["mask"], 16) == (1 << 128) - 1
    assert int(prm["slot"], 16) == v6.morpho_position_slot(MID, "0x" + "01" * 20)


def _vts2_plan(prize=20_000.0, gas=2_000_000):
    return {"calldata": b"\x22" * 8, "gas": gas, "pair": "cbXRP/USDC", "prize": prize, "n": 4,
            "extra_preds": [v6.vts2_predicate(MID, "0x" + "01" * 20, 10**16)],
            "vts2_target": ("0x" + "01" * 20, 6877.0)}


def test_vts2_last_nonce_with_own_predicate(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(config, "V6_VTS2_HEAD", False, raising=False)     # VTH (09.11) выкл. — прежний порядок
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.25e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 30_000.0
    st["vt_singles"] = []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 2_000_000, "pair": "cbXRP", "prize": 300.0, "n": 10}]
    st["vt_dust"] = []
    st["vt_prize"] = 300.0
    st["vt_vts2"] = _vts2_plan()
    assert v6._vt_start(st) == "sent"
    sent = [(tx["data"], tx["nonce"], tx["maxPriorityFeePerGas"] / 1e9) for tx in _Acct.signed]
    assert [x[0] for x in sent] == [b"\x09", b"\x22" * 8]                    # VTS2 — последней по nonce
    assert sent[0][1] < sent[1][1]
    assert sent[1][2] > sent[0][2]                                          # её ставка выше хвоста — но она последняя
    assert sent[1][2] <= 0.25e18 * 0.9 / 2_000_000 / 1e9                    # потолок — баланс полосы
    hd, vts2_preds = env["sent"][0], env["sent"][1]
    assert all(p["type"] != "storage" or p["params"]["address"] != MORPHO for p in hd)   # хвост — без условия на долг
    assert any(p["type"] == "storage" and p["params"]["address"] == MORPHO for p in vts2_preds)
    assert vts2_preds[0] == vt.unlock_predicate(v6._agg_for({"WETH"}), 12071)           # и разлок, и срок
    assert any(p["type"] == "block_number" for p in vts2_preds)


def test_vts2_alone_when_no_leftovers(env, vts2_cfg, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.25e18))
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 30_000.0
    st["vt_singles"], st["vt_plans"], st["vt_dust"], st["vt_prize"] = [], [], [], 0.0
    st["vt_vts2"] = _vts2_plan()
    assert v6._vt_start(st) == "sent"                                       # без VTS2 был бы vt_no_leftover
    assert [tx["data"] for tx in _Acct.signed] == [b"\x22" * 8]


def test_weak_lane_drops_tail_keeps_vts2(env, vts2_cfg, monkeypatch, capsys):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2240.0)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.5, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 25.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.35, raising=False)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.03e18))
    monkeypatch.setattr(config, "V6_VTS2_WEAK_SKIP", False, raising=False)   # VTW3 (08.11) выкл. — прежнее поведение
    _Acct.signed.clear()
    st = _st(plans=0)
    st["prize"] = 30_000.0
    st["vt_singles"], st["vt_dust"] = [], []
    st["vt_plans"] = [{"calldata": b"\x09", "gas": 3_880_000, "pair": "cbXRP", "prize": 1086.0, "n": 24}]
    st["vt_prize"] = 1086.0
    st["vt_vts2"] = _vts2_plan()
    assert v6._vt_start(st) == "sent"
    assert [tx["data"] for tx in _Acct.signed] == [b"\x22" * 8]             # хвост — слабая полоса, VTS2 — бесплатна
    assert "пачку остатков не ставлю" in capsys.readouterr().out


def test_resend_replace_skips_vts2(env, vts2_cfg):
    acct = _Acct()
    e_tail = {"nonce": 50, "plan": {"calldata": b"\x09", "gas": 1_000_000}, "hs": ["0x1"], "landed": False,
              "tip0": int(10e9), "kind": "tail", "max_fee": int(11e9)}
    e_v2 = {"nonce": 51, "plan": _vts2_plan(), "hs": ["0x2"], "landed": False, "tip0": int(80e9), "kind": "vts2",
            "max_fee": int(81e9)}
    st = {"asset": "WETH", "round": 12071, "sent": [], "vt_tip_ref": int(10e9)}
    _Acct.signed.clear()
    v6._resend(st, acct, [e_tail, e_v2], [vt.pred_block("<=", 1100)], int(12e9), "renew", replace=True)
    assert [tx["nonce"] for tx in _Acct.signed] == [50]                    # VTS2 не заменяется (ставку не поднять)
    _Acct.signed.clear()
    v6._resend(st, acct, [e_tail, e_v2], [vt.pred_block("<=", 1200)], int(10e9), "renew")
    assert [tx["nonce"] for tx in _Acct.signed] == [50, 51]                # после истечения — заново
    assert _Acct.signed[1]["maxPriorityFeePerGas"] == int(80e9)            # своей исходной ставкой
    assert any(p["type"] == "storage" for p in env["sent"][-1])            # и со своим условием на долг


def test_off_by_default_no_plan(monkeypatch):
    monkeypatch.delattr(config, "V6_VTS2_ENABLED", raising=False)
    assert not bool(getattr(config, "V6_VTS2_ENABLED", False))
