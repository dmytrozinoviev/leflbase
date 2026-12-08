"""
B4a (ревью le-base 27.09 §4.2, §10.4) — выстрел по времени, теневой режим.

apply-блок N* известен в момент AnswerUpdated: первый блок с ts > ts(transmit) + cutoff,
а время блока Base = genesis + 2·n. Проверено на двух прод-замерах (15.09 и cutoff-замер).
Тень считает HF всех позиций фида по цене раунда и печатает «выстрелили бы», не стреляя;
после N* сверяет модель с цепью.
"""
import pytest

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache.price_cache import update_price
from workers import svr_shot

_ORC_AA = "0x00000000000000000000000000000000000000aa"
_ORC_BB = "0x00000000000000000000000000000000000000bb"


def _feeds(**legs):
    """Фиды оракула: base=[символы], quote=[символы] → ((proxy, ±1), …)."""
    return tuple([(config.CHAINLINK_FEEDS[s].lower(), 1) for s in legs.get("base", [])]
                 + [(config.CHAINLINK_FEEDS[s].lower(), -1) for s in legs.get("quote", [])])


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_VERIFY", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    svr_shot._shots.clear()
    svr_shot._oracle_feeds.clear()
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: {
        _ORC_AA: _feeds(base=["cbXRP"]), _ORC_BB: _feeds(base=["cbXRP"])}.get(o, ()))
    for k in svr_shot._stats:
        svr_shot._stats[k] = 0
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)


def _put(added, borrower, *, hf_anchor, p_anchor, debt_usd, coll="cbXRP", loan="USDC",
         market="0xm1", oracle="0x00000000000000000000000000000000000000aa"):
    rec = {
        "collateral_symbol": coll, "debt_symbol": loan, "lltv": 0.625,
        "collateral_tokens": 1_000.0, "base_debt_tokens": 500.0,
        "hf_anchor": hf_anchor, "anchor_p_coll": p_anchor, "anchor_p_loan": 1.0,
        "debt_usd": debt_usd, "liq_bonus": 0.1268, "market_id": market, "oracle": oracle,
    }
    rec_cache.put(borrower, rec)
    aidx.set_borrower(borrower, [coll, loan], coll)
    added.append(borrower)
    return rec


# ── N* ────────────────────────────────────────────────────────────────────────

def test_apply_block_matches_both_prod_measurements():
    assert svr_shot.apply_block(51347148, 10.0) == 51347154          # 15.09, price() сменился
    assert svr_shot.apply_block(50717969, 10.0) == 50717975          # cutoff-замер config.py
    assert svr_shot.block_ts(51347148) == 1789483643
    assert svr_shot.block_ts(50717969) == 1788225285


def test_apply_block_is_strict_greater():
    """ts ровно +cutoff раунд НЕ применяет: при cutoff 12 → +7, а не +6."""
    assert svr_shot.apply_block(100, 12.0) == 107
    assert svr_shot.apply_block(100, 11.0) == 106
    assert svr_shot.block_ts(svr_shot.apply_block(100, 10.0)) > svr_shot.block_ts(100) + 10


# ── модель ────────────────────────────────────────────────────────────────────

def test_flag_off_is_silent(monkeypatch, _clean):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", False, raising=False)
    _put(_clean, "0xb1", hf_anchor=1.01, p_anchor=1.52, debt_usd=10_000)
    assert svr_shot.on_round("cbXRP", 7, 1.40, 100, 10.0, "sealed") is None
    assert svr_shot._shots == {}


def test_cascade_15_09_record_hf_1_04_is_liquidatable_at_round_price(_clean, capsys):
    """Запись с hf=1.0429 (как 0x549f8311) при падении цены раунда на 5% — в списке, первой
    по призу; здоровая позиция — нет. Модель та же, что у гейта, без RPC."""
    update_price("cbXRP", 1.52)
    _put(_clean, "0xbig", hf_anchor=1.0429, p_anchor=1.52, debt_usd=79_623)
    _put(_clean, "0xsmall", hf_anchor=1.01, p_anchor=1.52, debt_usd=5_000)
    _put(_clean, "0xhealthy", hf_anchor=1.30, p_anchor=1.52, debt_usd=50_000)
    shot = svr_shot.on_round("cbXRP", 7, 1.52 * 0.95, 51347148, 10.0, "sealed")
    assert shot["n_star"] == 51347154
    assert shot["borrowers"] == ["0xbig", "0xsmall"]                 # по убыванию приза
    assert shot["prize"] == pytest.approx((79_623 + 5_000) * 0.1268)
    out = capsys.readouterr().out
    assert "would fire N*=51347154 borrower=0xbig" in out
    assert "hf_round=0.9908" in out                                  # 1.0429 × 0.95


def test_loan_leg_moves_hf_the_other_way(_clean):
    """Долговая нога: займ дорожает по цене раунда → HF падает (cbBTC/WETH на тике WETH)."""
    update_price("cbBTC", 84_520.0)
    update_price("WETH", 2_690.0)
    r = _put(_clean, "0xloanleg", hf_anchor=1.02, p_anchor=84_520.0, debt_usd=20_000,
             coll="cbBTC", loan="WETH")
    r["anchor_p_loan"] = 2_690.0
    shot = svr_shot.on_round("WETH", 9, 2_690.0 * 1.03, 200, 10.0, "sealed")
    assert shot["borrowers"] == ["0xloanleg"]


def test_ratio_oracle_market_is_not_a_candidate_once_feeds_known(_clean):
    """28.09: weETH/WETH на раунде WETH. Пока фиды оракула неизвестны — сканер без RPC
    их не отсеивает (и дочитывает фоном); известно, что фид не читается — отсеян."""
    update_price("WETH", 2_655.0)
    update_price("weETH", 2_933.0)
    r = _put(_clean, "0xweeth", hf_anchor=1.001, p_anchor=2_933.0, debt_usd=18,
             coll="weETH", loan="WETH", oracle=_ORC_BB)
    r["anchor_p_loan"] = 2_655.0
    svr_shot._oracle_feeds[_ORC_BB] = (("0x35e9d7001819ea3b39da906ae6b06a62cfe2c181", 1),)
    shot = svr_shot.on_round("WETH", 5751, 2_655.0 * 1.01, 300, 10.0, "sealed")
    assert shot["borrowers"] == []


def test_verify_skips_oracle_that_does_not_read_the_feed(monkeypatch, _clean):
    """Сверка N* берёт оракул, который фид реально читает, а не рынок крупнейшего кандидата."""
    _put(_clean, "0x" + "55" * 20, hf_anchor=1.0429, p_anchor=1.52, debt_usd=79_623,
         market="0xm1", oracle=_ORC_AA)
    _put(_clean, "0x" + "66" * 20, hf_anchor=1.5, p_anchor=1.52, debt_usd=1_000,
         market="0xm2", oracle=_ORC_BB)
    svr_shot._oracle_feeds[_ORC_AA] = ()                              # не V2 / не читает
    shot = svr_shot.on_round("cbXRP", 16, 1.52 * 0.95, 51347148, 10.0, "sealed")
    assert svr_shot._verify_oracle(shot) == _ORC_BB


def test_no_cutoff_known_means_no_shot(_clean):
    """preconf-источник без cutoff (фид не Dual / планировщик ещё не забутстраплен) — молчим."""
    svr_shot._cutoff_of.pop("cbXRP", None)
    assert svr_shot.on_round("cbXRP", 7, 1.4, 100, None, "preconf") is None
    svr_shot.set_cutoff("cbXRP", 10.0)
    assert svr_shot.on_round("cbXRP", 7, 1.4, 100, None, "preconf")["n_star"] == 106


def test_preconf_then_sealed_is_one_shot(_clean, capsys):
    svr_shot.set_cutoff("cbXRP", 10.0)
    first = svr_shot.on_round("cbXRP", 11, 1.4, 100, None, "preconf", now=1000.0)
    assert svr_shot.on_round("cbXRP", 11, 1.4, 100, 10.0, "sealed", now=1001.7) is None
    assert set(first["sources"]) == {"preconf", "sealed"}
    assert svr_shot.get_stats()["rounds"] == 1
    assert svr_shot.get_stats()["dup_sources"] == 1
    assert "sealed +1700ms после preconf" in capsys.readouterr().out


def test_unlock_marks_round_preempted(_clean):
    svr_shot.on_round("cbXRP", 12, 1.4, 100, 10.0, "sealed")
    svr_shot.on_unlock("cbXRP", 12)
    assert svr_shot._shots[("cbXRP", 12)]["unlocked"] is True
    assert svr_shot.get_stats()["unlocked"] == 1


# ── сверка после N* ───────────────────────────────────────────────────────────

def _fake_chain(monkeypatch, *, change_block, winners):
    def rpc(method, params):
        if method == "eth_call":
            blk = int(params[1], 16)
            return hex(200 if blk >= change_block else 100)
        if method == "eth_getLogs":
            return [{"blockNumber": hex(b), "transactionIndex": hex(i),
                     "topics": ["0x", "0xm1", "0x" + "0" * 24 + "ab" * 20,
                                "0x" + "0" * 24 + who[2:].rjust(40, "0")]}
                    for b, i, who in winners]
        raise AssertionError(method)
    monkeypatch.setattr(svr_shot, "_rpc", rpc)


def test_verify_nstar_match_and_prediction_hit(monkeypatch, _clean):
    bor = "0x" + "11" * 20
    _put(_clean, bor, hf_anchor=1.0429, p_anchor=1.52, debt_usd=79_623)
    svr_shot.on_round("cbXRP", 13, 1.52 * 0.95, 51347148, 10.0, "sealed")
    _fake_chain(monkeypatch, change_block=51347154,
                winners=[(51347154, 1, bor), (51347154, 57, "0x" + "22" * 20)])
    v = svr_shot.verify(("cbXRP", 13))
    assert v["changed_at_star"] is True and v["early"] is False
    assert v["predicted"] == 1
    st = svr_shot.get_stats()
    assert (st["nstar_match"], st["winners"], st["winners_predicted"]) == (1, 2, 1)


def test_verify_detects_miss(monkeypatch, _clean):
    """Цена сменилась на блок раньше N* — модель N* неверна, это должно быть видно."""
    _put(_clean, "0x" + "33" * 20, hf_anchor=1.2, p_anchor=1.52, debt_usd=1_000)
    svr_shot.on_round("cbXRP", 14, 1.5, 1000, 10.0, "sealed")
    _fake_chain(monkeypatch, change_block=1005, winners=[])
    v = svr_shot.verify(("cbXRP", 14))
    assert v["changed_at_star"] is False and v["early"] is True
    assert svr_shot.get_stats()["nstar_miss"] == 1


def test_verify_uses_any_feed_market_when_nothing_predicted(_clean):
    """Кандидатов нет — оракул и рынки для сверки всё равно берутся из рынков фида."""
    _put(_clean, "0x" + "44" * 20, hf_anchor=1.5, p_anchor=1.52, debt_usd=1_000,
         market="0xm9", oracle="0x00000000000000000000000000000000000000bb")
    shot = svr_shot.on_round("cbXRP", 15, 1.5, 1000, 10.0, "sealed")
    assert shot["borrowers"] == []
    assert shot["markets"] == ["0xm9"]
    assert shot["oracles"] == ["0x00000000000000000000000000000000000000bb"]


# ── хук планировщика ─────────────────────────────────────────────────────────

def test_scheduler_answer_updated_calls_shadow(monkeypatch):
    from workers import svr_apply_scheduler as sched
    calls = []
    monkeypatch.setattr(sched._svr_shot, "on_round", lambda *a: calls.append(a))
    monkeypatch.setattr(sched, "_get_applied_price", lambda *a: None)
    price_raw = int(1.4e8).to_bytes(32, "big")
    log = {"address": "0xagg", "blockNumber": hex(51347148),
           "topics": [bytes.fromhex(sched._ANSWER_UPDATED[2:]), price_raw,
                      (77).to_bytes(32, "big")]}
    sched._handle_log(log, {"0xagg": "cbXRP"}, {"cbXRP": 10.0}, {}, {},
                      lambda b: 1789483643, "0xoracle", {"cbXRP": "0xtok"}, None)
    assert calls == [("cbXRP", 77, 1.4, 51347148, 10.0, "sealed")]


def test_verify_after_atlas_unlock_counts_unlock_block_winners(monkeypatch, _clean):
    """VA (24.10, WETH 9780): Atlas взял цели в блоке разлока N*−4 — verify обязан их увидеть."""
    bor = "0x" + "44" * 20
    _put(_clean, bor, hf_anchor=1.0429, p_anchor=1.52, debt_usd=79_623)
    svr_shot.on_round("cbXRP", 15, 1.52 * 0.95, 2000, 10.0, "sealed")
    svr_shot.on_unlock("cbXRP", 15)
    seen = {}

    def rpc(method, params):
        if method == "eth_call":
            return hex(200 if int(params[1], 16) >= 2002 else 100)
        if method == "eth_getLogs":
            seen["from"] = int(params[0]["fromBlock"], 16)
            return [{"blockNumber": hex(2002), "transactionIndex": hex(606),
                     "topics": ["0x", "0xm1", "0x" + "0" * 24 + "ab" * 20, "0x" + "0" * 24 + bor[2:]]}]
        raise AssertionError(method)
    monkeypatch.setattr(svr_shot, "_rpc", rpc)
    v = svr_shot.verify(("cbXRP", 15))
    assert seen["from"] == 2000                    # с ev_block, не с N*
    assert v["predicted"] == 1 and v["winners"][0][0] == 2002
