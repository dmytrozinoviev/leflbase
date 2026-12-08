"""LTG (06.11): пуши TG по ликвидациям — «Ликвидация исполнена» по каждому взятию (пачки V6, VT2, одиночные),
а где не взяли — явно Atlas / конкурент вне Atlas (место, tip) / никто (модель), без кодов-загадок."""
import pytest

import config
from services import liq_attribution as la
from workers import v6_batch as v6
from workers import vt2_transmit as v2

ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"


@pytest.fixture
def sent(monkeypatch):
    from tg import notifier
    out = []
    monkeypatch.setattr(notifier, "send_direct", lambda text, chat_id=None: out.append(text))
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    return out


# ── формулировки ───────────────────────────────────────────────────────────────

def test_explain_single_atlas_vs_outside():
    atlas = {"liquidator": "0x689e", "block_diff": 2, "info": {"atlas": True, "idx": 2, "tip_gwei": 15.0}}
    t = la.explain_single("competitor", "MorphoSkipped(2)", atlas)
    assert "Atlas (tx разлока, idx 2)" in t and "на 2 блок(а) раньше" in t and "недостижимо" in t
    out = {"liquidator": "0x4b5f", "block_diff": 0,
           "info": {"atlas": False, "idx": 8, "tip_gwei": 5.27, "from": "0xdd234925aa"}}
    t = la.explain_single("competitor", "", out)
    assert "вне Atlas 0xdd234925" in t and "tip 5.27" in t and "в нашем блоке перед нами" in t and "по tip" in t


def test_explain_single_no_competitor_is_model():
    t = la.explain_single("not_liquidatable", "MorphoSkipped(1)", None)
    assert "чужой ликвидации не найдено" in t
    assert "не установлена" in la.explain_single("rpc_error", "", None)


def test_takers_lines_groups_atlas_and_outside():
    tk = {"0xa": {"atlas": True, "idx": 2, "block": 100},
          "0xb": {"atlas": True, "idx": 2, "block": 100},
          "0xc": {"atlas": False, "idx": 4, "block": 100, "tip_gwei": 1.4, "sender": "0xbc89cf4e00"}}
    lines = la.takers_lines(tk, our_block=100, our_idx=6, our_tip=1.0)
    assert lines[0].startswith("• Atlas") and "2 поз." in lines[0]
    assert "0xbc89cf4e" in lines[1] and "перед нами (наш idx 6)" in lines[1] and "1.40 > нашего 1.00" in lines[1]


def test_path_labels():
    assert la.path_label("svr_unlock").startswith("путь 1")
    assert la.path_label("mw_paid").startswith("Moonwell 2")
    assert la.path_label("v6_vt").startswith("путь 6")
    assert la.path_label("weird") == "weird"


# ── пачка V6 ───────────────────────────────────────────────────────────────────

def _st():
    return {"asset": "cbADA", "round": 3709, "ev_block": 53648700,
            "plans": [{"mid": "0x" + "d7" * 32, "usd_raw": 10 ** 6, "borrowers": ["0xa", "0xb", "0xc", "0xd"]}],
            "sent": [("0xours", "vt", 0.0)]}


def _log(kind, n=0, profit=0, reason=1):
    from web3 import Web3
    if kind == "liq":
        t = "0x" + Web3.keccak(text=v6._T_LIQ).hex().removeprefix("0x")
        data = bytes.fromhex("d7" * 32) + n.to_bytes(32, "big") + bytes(64) + profit.to_bytes(32, "big") + bytes(32)
    else:
        t = "0x" + Web3.keccak(text=v6._T_SKIP).hex().removeprefix("0x")
        data = reason.to_bytes(32, "big") + bytes(96)
    return {"topics": [t], "data": "0x" + data.hex(), "transactionHash": "0xours",
            "blockNumber": hex(53648724), "transactionIndex": hex(6)}


def _v6_env(monkeypatch, takers):
    monkeypatch.setattr(v6, "_rpc", lambda url, m, p: {"gasUsed": hex(100_000), "effectiveGasPrice": hex(10 ** 9)})
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 1.0})
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: takers)


def test_v6_success_is_liquidation_executed_in_usd(monkeypatch, sent):
    _v6_env(monkeypatch, {"0xa": {"atlas": True, "idx": 2, "block": 53648724, "tx": "0xmeta"}})
    v6._tg_result(_st(), [_log("liq", n=3, profit=4_180_000)], 1, 3, {}, {"meta": 2})
    t = sent[-1]
    assert "Ликвидация исполнена" in t and "путь 6 · пачка V6 за metacall" in t
    assert "ликвидаций 3" in t and "профит ≈$4.18" in t and "газ $0.22" in t
    assert "idx 6 (metacall idx 2)" in t and "Atlas" in t


def test_v6_empty_landing_names_atlas_and_outside_and_nobody(monkeypatch, sent):
    # ночь 05.11 23:09 cbADA 3709: Atlas 3 в metacall, 0xd926 idx 4 tip 1.4 перед нами (idx 6, tip 1.0)
    tk = {"0xa": {"atlas": True, "idx": 2, "block": 53648724, "tx": "0xm"},
          "0xb": {"atlas": True, "idx": 2, "block": 53648724, "tx": "0xm"},
          "0xc": {"atlas": False, "idx": 4, "block": 53648724, "tip_gwei": 1.4, "sender": "0xbc89cf4e01", "tx": "0xd"}}
    _v6_env(monkeypatch, tk)
    v6._tg_result(_st(), [_log("skip")], 0, 0, {"none": 1}, {"meta": 2})
    t = sent[-1]
    assert "Не взяли" in t and "пачка легла пустой" in t
    assert "• Atlas (tx разлока, idx 2): 2 поз." in t
    assert "вне Atlas 0xbc89cf4e" in t and "1.40 > нашего 1.00" in t
    assert "никто не взял: 1 поз." in t


def test_v6_rpc_failure_not_guessed(monkeypatch, sent):
    _v6_env(monkeypatch, None)
    v6._tg_result(_st(), [_log("skip")], 0, 0, {"none": 1}, None)
    assert "не установлено (сбой RPC)" in sent[-1]


# ── VT2 ────────────────────────────────────────────────────────────────────────

def _p(src="v6"):
    return {"asset": "cbETH", "pair": "cbETH/USDC", "round": 38147, "nonce": 139, "h": "0xh", "hs": ["0xh"],
            "agg": "0x71e021bc", "src": src, "borrowers": ["0xa", "0xb"], "usd_raw": 10 ** 6}


def _rc(logs, status="0x1"):
    return {"status": status, "transactionHash": "0xd8ec64883d", "blockNumber": hex(53649398),
            "transactionIndex": hex(19), "gasUsed": hex(143_369), "effectiveGasPrice": hex(1_005_894_547),
            "logs": logs}


def _vt2_env(monkeypatch, takers=None):
    block = {"transactions": [{"to": "0x71E021BC", "transactionIndex": hex(18)}]}
    monkeypatch.setattr(v2, "_rpc", lambda m, p: block)
    monkeypatch.setattr(la, "tx_info", lambda h: {"tip_gwei": 1.0})
    monkeypatch.setattr(la, "morpho_takers", lambda bs, f, t: takers if takers is not None else {})


def test_vt2_empty_landing_is_not_a_success(monkeypatch, sent):
    # 05.11 23:10:55: легла idx 19 сразу за transmit idx 18, BatchSkipped(none) — пуш был «🎯 легла»
    _vt2_env(monkeypatch)
    sk = _log("skip")
    v2._tg_landed(_p(), _rc([{"topics": sk["topics"], "data": sk["data"]}]), 53649398, 19)
    t = sent[-1]
    assert "Не взяли" in t and "Ликвидация исполнена" not in t
    assert "idx 19 (transmit idx 18)" in t and "никто не взял: 2 поз." in t and "ошибка порога модели" in t


def test_vt2_success_pushes_executed(monkeypatch, sent):
    _vt2_env(monkeypatch)
    lq = _log("liq", n=2, profit=7_500_000)
    v2._tg_landed(_p(), _rc([{"topics": lq["topics"], "data": lq["data"]}]), 53649398, 19)
    t = sent[-1]
    assert "Ликвидация исполнена" in t and "путь 2 · стоящая validity tx" in t and "профит ≈$7.50" in t


def test_vt2_moonwell_skip_reason_from_contract(monkeypatch, sent):
    from web3 import Web3
    _vt2_env(monkeypatch)
    t0 = "0x" + Web3.keccak(text="MoonwellSkipped(address,address,address,uint8)").hex().removeprefix("0x")
    v2._tg_landed(_p("mw"), _rc([{"topics": [t0], "data": "0x" + (8).to_bytes(32, "big").hex()}]), 53649398, 19)
    assert "[MOONWELL] Не взяли" in sent[-1] and "платный разлок не прошёл" in sent[-1]


def test_vt2_revert(monkeypatch, sent):
    _vt2_env(monkeypatch)
    v2._tg_landed(_p(), _rc([], status="0x0"), 53649398, 19)
    assert "ревёрт" in sent[-1]


# ── одиночный выстрел ──────────────────────────────────────────────────────────

def test_sniper_revert_push_has_why(monkeypatch):
    from tg import notifier
    out = []
    monkeypatch.setattr(notifier, "_enqueue", lambda text, chat_id=None: out.append(text))
    notifier._revert_per_borrower.clear()
    notifier.notify_sniper_revert("0x" + "ab" * 20, "cbBTC", "USDC", 7.0, "competitor", 1, 90_000,
                                  trigger_reason="svr_unlock", exec_path="protocol_morpho",
                                  explain="позицию взял Atlas (tx разлока, idx 2)")
    t = out[-1]
    assert "Не взяли" in t and "путь 1 · по разлоку" in t and "Почему: позицию взял Atlas" in t


def test_executed_push_has_path(monkeypatch):
    from tg import notifier
    out = []
    monkeypatch.setattr(notifier, "_enqueue", lambda text, chat_id=None: out.append(text))
    notifier.notify_liquidation_executed("0x" + "ab" * 20, 0.70, 0.02, "cbBTC", "USDC", tx_hash="0x1",
                                         protocol="morpho", path_label=la.path_label("morpho_oracle"))
    assert "Ликвидация исполнена" in out[-1] and "Путь: путь 4" in out[-1]


def test_atlas_detected_by_entrypoint(monkeypatch):
    monkeypatch.setattr(config, "ATLAS_ENTRYPOINT_BASE", ATLAS, raising=False)
    la._tx_cache.clear()
    monkeypatch.setattr(la, "_rpc", lambda m, p: {"from": "0x01f97338", "to": ATLAS, "transactionIndex": "0x2",
                                                  "blockNumber": "0x10", "maxPriorityFeePerGas": hex(15 * 10 ** 9)})
    i = la.tx_info("0xabc")
    assert i["atlas"] is True and i["idx"] == 2 and i["tip_gwei"] == 15.0


def test_v6_profit_and_kick_when_full_round_plan_has_no_route(monkeypatch, sent):
    # PSW3 (cbXRP 2302): полный план раунда «нет маршрута» → st["plans"] пуст; профит — по плану пачки VT6,
    # перевод owner → полосы запускается по факту взятия
    from services import owner_sweep_trigger as ost
    kicks = []
    monkeypatch.setattr(ost, "kick", lambda why="": kicks.append(why))
    _v6_env(monkeypatch, {})
    st = _st()
    st["vt_plans"], st["plans"] = st["plans"], []
    v6._tg_result(st, [_log("liq", n=6, profit=195_988_219)], 1, 6, {}, {"meta": 2})
    assert "профит ≈$195.99" in sent[-1]
    assert len(kicks) == 1 and "195.99" in kicks[0]
