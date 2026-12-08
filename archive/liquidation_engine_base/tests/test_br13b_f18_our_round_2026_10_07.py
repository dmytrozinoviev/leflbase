"""
BR13b + F18 (BR0 §5.12, 07.10).

F18: 07.10 10:32:59 после ликвидации Atlas 0xB3d1f266 (блок 52289916) confirm писал «confirm RPC error/timeout
… src=none». По цепи: в позиции остались пылевые доли долга — borrowShares=702287 при totalBorrowAssets
57402640234069 / totalBorrowShares 54859228565894942352 → долг 0 при целочисленном делении; метрики отдавали
None = «не смогли рассудить». Теперь это «позиция закрыта» (False без state) — тот же исход, что у пустой позиции.

BR13b: TG «наш раунд» — раунд с целями, который Atlas не разлочил до момента отправки. Строка журнала
`[SVR_SHOT] our_round` — в обоих состояниях флага SVR_SHOT_TG_ROUND, сообщение — только при on.
"""
import pytest
from eth_abi import encode

import config
import services.morpho_positions_fetcher as mpf
from tests.test_b4a_svr_shot_shadow_2026_09_28 import _clean, _fake_chain, _put  # noqa: F401
from tests.test_br3_confirm_verdict_2026_10_05 import BORROWER, _record
from workers import svr_shot


# ── F18 ──────────────────────────────────────────────────────────────────────
def _fetcher(monkeypatch, *, borrow_shares, collateral):
    def _dec(raw):
        # market(id) в блоке 52289916: totalSupplyAssets, totalSupplyShares, totalBorrowAssets,
        # totalBorrowShares, lastUpdate, fee — числа с цепи
        market = encode(["uint128"] * 6, [63483092943921, 60978962634300737423, 57402640234069,
                                          54859228565894942352, 1791369179, 0])
        price = encode(["uint256"], [1445355 * 10 ** 24])
        pos = encode(["uint256", "uint128", "uint128"], [0, borrow_shares, collateral])
        return [(True, market), (True, price), (True, pos), (True, encode(["uint256"], [52289917]))]

    class _Eth:
        def call(self, tx, block_identifier=None):
            return b"raw"

    class _W3:
        eth = _Eth()

    monkeypatch.setattr(mpf, "decode_aggregate3", _dec)
    f = mpf.MorphoPositionsFetcher.__new__(mpf.MorphoPositionsFetcher)
    f.w3 = _W3()
    f.morpho_address = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
    f.multicall_address = "0xcA11bde05977b3631167028862bE2a173976CA11"
    f._slot = lambda: None
    return f


def test_f18_dust_debt_after_liquidation_is_closed_not_rpc_error(monkeypatch):
    f = _fetcher(monkeypatch, borrow_shares=702287, collateral=5785912)
    v, price, state = f.confirm_liquidatable(BORROWER, _record())
    assert v is False and state is None and price > 0                 # было (None, None, None)


def test_f18_live_position_still_judged(monkeypatch):
    # та же позиция в 52289915: 16919464835519 shares ≈ $17.7 долга
    f = _fetcher(monkeypatch, borrow_shares=16919464835519, collateral=19587403)
    v, _p, state = f.confirm_liquidatable(BORROWER, _record())
    assert v is not None and isinstance(state, dict) and state["borrow_raw"] > 0


def test_f18_svr_shot_labels_closed_position(monkeypatch):
    from workers import morpho_gate
    monkeypatch.setattr(morpho_gate, "_confirm_sync", lambda b, r: (False, 1, None, "dRPC"))
    monkeypatch.setattr(svr_shot, "feed_exponent", lambda o, s: 1)
    from cache import execution_state, morpho_record_cache
    monkeypatch.setattr(morpho_record_cache, "get", lambda b: {"oracle": "0xaa"})
    monkeypatch.setattr(execution_state, "is_executing", lambda b: False)
    svr_shot._live_skips.clear()
    shot = {"syms": ["cbXRP"], "asset": "cbXRP"}
    assert svr_shot._confirm_one(shot, "0xb3", 1.0) is None
    assert svr_shot._live_skips == {"position_closed": 1}


# ── BR13b ────────────────────────────────────────────────────────────────────
class _Op:
    address = "0x1C137093" + "00" * 16


def _shot(t_star=1000.0, unlocked_at=None):
    sh = {"asset": "cbXRP", "round": 1599, "n_star": 52289920, "t_star": t_star,
          "borrowers": ["0xB3d1f26623Be04348854181f3bDf20c04AE8780b"],
          "cands": [("0xB3d1f26623Be04348854181f3bDf20c04AE8780b", 2.24)], "prize": 2.24,
          "unlocked": unlocked_at is not None, "live": [],
          "verify": {"winners": [(52289920, 3, "0xb3d1f26623be04348854181f3bdf20c04ae8780b")],
                     "winner_tx": ["0xw1"], "changed_at_star": True, "early": False}}
    if unlocked_at is not None:
        sh["unlocked_at"] = unlocked_at
    sh["live"].append({"borrower": sh["borrowers"][0], "est": 2.24, "tip_wei": 428_000_000,
                       "status": "sent", "landed": (0, 7, 0), "operator": _Op()})
    return sh


@pytest.fixture
def _tg(monkeypatch):
    sent = []
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda text, chat_id=None: sent.append(text))
    monkeypatch.setattr(svr_shot, "_rpc", lambda m, p: {
        "from": "0xaf89c132" + "00" * 16, "to": "0x" + "99" * 20, "maxPriorityFeePerGas": hex(42 * 10 ** 9)})
    monkeypatch.setattr(config, "SVR_SHOT_SEND_OFFSET_SEC", -2.3, raising=False)
    svr_shot._round_pushed.clear()
    return sent


def test_unlock_before_t_send_is_not_our_round(monkeypatch, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    assert svr_shot._our_round(_shot(unlocked_at=990.0)) is False     # 07.10 10:32:59 — Atlas до отправки
    assert _tg == [] and "our_round" not in capsys.readouterr().out


def test_no_targets_is_not_our_round(monkeypatch, _tg):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    sh = _shot()
    sh["borrowers"] = []
    assert svr_shot._our_round(sh) is False and _tg == []


def test_flag_off_logs_line_without_tg(monkeypatch, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", False, raising=False)
    assert svr_shot._our_round(_shot()) is True
    o = capsys.readouterr().out
    assert "[SVR_SHOT] our_round cbXRP round=1599" in o and "tg=off" in o and _tg == []


def test_flag_on_sends_prize_ours_and_winner(monkeypatch, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    assert svr_shot._our_round(_shot(unlocked_at=999.0)) is True       # разлок после t_send=997.7
    assert "tg=on" in capsys.readouterr().out
    (text,) = _tg
    assert "Наш раунд" in text and "(разлок позже)" in text and "приз≈$2" in text
    assert "tip=0.428gwei → N*+0/idx7/revert" in text                  # наш по квитанции
    assert "0xb3d1f266 N*+0/idx3 от 0xaf89c132 tip=42gwei" in text      # победитель и его ставка


def test_verify_triggers_our_round(monkeypatch, _clean, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    bor = "0x" + "11" * 20
    _put(_clean, bor, hf_anchor=1.0429, p_anchor=1.52, debt_usd=79_623)
    svr_shot.on_round("cbXRP", 21, 1.52 * 0.95, 51347148, 10.0, "sealed")
    _fake_chain(monkeypatch, change_block=51347154, winners=[(51347154, 1, bor)])
    v = svr_shot.verify(("cbXRP", 21))
    assert v["winner_tx"] == [""]                                      # фейковый узел без hash
    assert len(_tg) == 1 and "Ликвидации N*…N*+1: 1" in _tg[0]
    assert svr_shot.get_stats()["our_rounds"] == 1


# ── TGM (26.10): пуш без событий глушится ─────────────────────────────────────
def _quiet_shot(prize=1.0, hf_ok=True):
    sh = _shot()
    sh["live"], sh["prize"] = [], prize
    sh["verify"]["winners"], sh["verify"]["winner_tx"] = [], []
    if hf_ok:
        sh["hf_ok"] = {sh["borrowers"][0].lower()}
    return sh


def test_tgm_chain_rejected_small_prize_is_muted(monkeypatch, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 5.0, raising=False)
    assert svr_shot._our_round(_quiet_shot()) is True
    assert "tg=muted" in capsys.readouterr().out and _tg == []


@pytest.mark.parametrize("kw", [{"prize": 7.0}, {"hf_ok": False}])
def test_tgm_big_prize_or_other_skip_still_sent(monkeypatch, _tg, kw):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 5.0, raising=False)
    assert svr_shot._our_round(_quiet_shot(**kw)) is True and len(_tg) == 1


def test_tgm_winner_off_target_still_sent(monkeypatch, _tg):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 5.0, raising=False)
    sh = _quiet_shot()
    sh["verify"]["winners"] = [(52289920, 3, "0x" + "77" * 20)]          # не наша цель — книга её не видела
    assert svr_shot._our_round(sh) is True and len(_tg) == 1


# ── TGM2 (30.10): пыль у победителя и дубль соседей агрегатора ────────────────
def test_tgm2_winner_on_dust_target_is_muted(monkeypatch, _tg, capsys):
    # 20:04 0x07cbf8f7: книга $0, 0x7cd1dd01 взял в N*/idx7 за $0.08, мы не подписали
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 5.0, raising=False)
    sh = _quiet_shot(prize=0.0, hf_ok=False)
    sh["verify"]["winners"] = [(52289920, 7, sh["borrowers"][0].lower())]
    assert svr_shot._our_round(sh) is True
    assert "tg=muted" in capsys.readouterr().out and _tg == []


def test_tgm2_winner_big_prize_still_sent(monkeypatch, _tg):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND_MUTE_USD", 5.0, raising=False)
    sh = _quiet_shot(prize=40.0, hf_ok=False)
    sh["verify"]["winners"] = [(52289920, 7, sh["borrowers"][0].lower())]
    assert svr_shot._our_round(sh) is True and len(_tg) == 1


def test_tgm2_sibling_same_nstar_targets_pushed_once(monkeypatch, _tg, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_TG_ROUND", True, raising=False)
    a, b = _shot(unlocked_at=999.0), _shot(unlocked_at=999.0)
    a["asset"], a["round"], b["asset"], b["round"] = "cbBTC", 12734, "tBTC", 12735
    assert svr_shot._our_round(a) is True and svr_shot._our_round(b) is True
    o = capsys.readouterr().out
    assert len(_tg) == 1 and "cbBTC round=12734" in _tg[0]
    assert "tBTC round=12735" in o and "tg=dup" in o
    c = _shot(unlocked_at=999.0)
    c["n_star"] += 1                                                    # другой N* — новый пуш
    svr_shot._our_round(c)
    assert len(_tg) == 2


def test_tgm_confirm_marks_hf_ok(monkeypatch):
    from workers import morpho_gate
    from cache import execution_state, morpho_record_cache
    monkeypatch.setattr(morpho_gate, "_confirm_sync", lambda b, r: (False, 1, {"hf": 1.0104}, "dRPC"))
    monkeypatch.setattr(svr_shot, "feed_exponent", lambda o, s: 1)
    monkeypatch.setattr(svr_shot, "round_state", lambda st, rec, syms, ratio: {"hf": 1.0092})
    monkeypatch.setattr(morpho_record_cache, "get", lambda b: {"oracle": "0xaa"})
    monkeypatch.setattr(execution_state, "is_executing", lambda b: False)
    shot = {"syms": ["tBTC"], "asset": "tBTC"}
    assert svr_shot._confirm_one(shot, "0x771BB542", 1.0) is None
    assert shot["hf_ok"] == {"0x771bb542"}
