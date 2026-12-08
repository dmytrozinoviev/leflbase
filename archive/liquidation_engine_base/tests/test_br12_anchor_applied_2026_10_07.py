"""
BR12 (BR0 §5.10) — раунд 07.10 02:01 UTC: cbDOGE 1664 + cbXRP 1587, $13.2k, всё Atlas.

F13: якорь HF Morpho снимался по кэшу цены, который для Dual-фида пишется по квитанции
transmit — до применения цены в оракуле рынка. Скан в окне transmit→apply раунда 1663
сохранил 0xB2D08067 пару (HF при 1662 = 1.0231, цена 1663 = 0.091389) → под раундом 1664
hf_round 1.0019 вместо 0.9938 → мимо выстрела ($5 711).
F15: отмена выстрелов разлоченных раундов — сверху вниз по nonce полосы.
F16: `[MORPHO_MISSED]` берёт последнюю запись и после эвикции.
"""
import asyncio

import pytest
from eth_account import Account

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache import operator_pool as op_pool
from cache import price_cache as pc
from cache.execution_state import clear_execution
from services import morpho_positions_fetcher as fetcher
from workers import sniper_broadcast, svr_shot

_ORC = "0x00000000000000000000000000000000000000d0"
P1662, P1663, P1664 = 0.092138, 0.091389, 0.0895      # цены раундов cbDOGE 07.10 (журнал прода)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_VERIFY", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(config, "MORPHO_ANCHOR_APPLIED", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", False, raising=False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    svr_shot._oracle_feeds.clear()
    feed = (config.CHAINLINK_FEEDS["cbDOGE"].lower(), 1)
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: (feed,) if o == _ORC else ())
    svr_shot._shots.clear()
    for k in list(svr_shot._stats):
        svr_shot._stats[k] = 0
    for a in ("cbDOGE", "cbXRP"):
        pc.clear_svr_ahead(a)
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)
        clear_execution(b)
    for a in ("cbDOGE", "cbXRP"):
        pc.clear_svr_ahead(a)
        pc._applied_oracle_price.pop(a, None)


# ── отметка «кэш впереди оракула» ─────────────────────────────────────────────

def test_ahead_mark_clear_by_round_and_expiry():
    pc.mark_svr_ahead("cbDOGE", 1663)
    assert pc.svr_ahead("cbDOGE") == 1663
    pc.mark_svr_ahead("cbDOGE", 1664)
    pc.mark_svr_ahead("cbDOGE", 1663)                 # старый раунд не откатывает отметку
    assert pc.svr_ahead("cbDOGE") == 1664
    pc.clear_svr_ahead("cbDOGE", 1663)                # запоздалый APPLIED прошлого раунда
    assert pc.svr_ahead("cbDOGE") == 1664
    pc.clear_svr_ahead("cbDOGE", 1664)
    assert pc.svr_ahead("cbDOGE") is None
    pc.mark_svr_ahead("cbDOGE", 1665)
    assert pc.svr_ahead("cbDOGE", max_age_s=120, now=pc.time.time() + 121) is None   # пропущенный apply


# ── выбор якоря ───────────────────────────────────────────────────────────────

def _window_1663(monkeypatch):
    """Окно transmit→apply раунда 1663: кэш = 1663, applied-store = 1662."""
    monkeypatch.setattr(fetcher, "anchor_price_usd", lambda s: 1.0 if s == "USDC" else P1663)
    pc.set_applied_oracle_price("cbDOGE", P1662)
    pc.mark_svr_ahead("cbDOGE", 1663)


def test_anchor_off_keeps_cache_and_carries_applied_as_alt(monkeypatch):
    _window_1663(monkeypatch)
    assert fetcher.anchor_prices("cbDOGE") == (P1663, P1662)
    assert fetcher.anchor_prices("USDC") == (1.0, 0.0)
    line = fetcher.anchor_drain_line()
    assert "ahead=1" in line and "flag=off" in line and "src=cache" in line


def test_anchor_on_takes_applied_price(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_APPLIED", True)
    _window_1663(monkeypatch)
    assert fetcher.anchor_prices("cbDOGE") == (P1662, P1663)
    assert "flag=on" in fetcher.anchor_drain_line()


def test_anchor_outside_window_or_unknown_store_is_as_before(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_APPLIED", True)
    monkeypatch.setattr(fetcher, "anchor_price_usd", lambda s: P1663)
    pc.set_applied_oracle_price("cbDOGE", P1662)
    assert fetcher.anchor_prices("cbDOGE") == (P1663, 0.0)          # раунд не летит
    pc._applied_oracle_price.pop("cbDOGE", None)
    pc.mark_svr_ahead("cbDOGE", 1663)
    assert fetcher.anchor_prices("cbDOGE") == (P1663, 0.0)          # store пуст (рестарт)
    assert "unknown=1" in fetcher.anchor_drain_line()


# ── сцена 07.10: 0xB2D08067 под раундом cbDOGE 1664 ───────────────────────────

def _put_b2d(added, monkeypatch):
    """Запись так, как её построил бы фетчер в окне 1663 (HF ончейн при 1662 = 1.0231)."""
    _window_1663(monkeypatch)
    a_coll, a_loan = fetcher.anchor_prices("cbDOGE"), fetcher.anchor_prices("USDC")
    b = "0xB2D080676d6Ec2a387760daaaC4757A17eb195b0"
    rec = {"collateral_symbol": "cbDOGE", "debt_symbol": "USDC", "lltv": 0.625,
           "collateral_tokens": 1.0, "base_debt_tokens": 1.0,
           "hf_anchor": 1.0231, "anchor_p_coll": a_coll[0], "anchor_p_loan": a_loan[0],
           "anchor_alt_p_coll": a_coll[1], "anchor_alt_p_loan": a_loan[1],
           "debt_usd": 45_052.0, "liq_bonus": 0.1268, "market_id": "0x73527ddd79", "oracle": _ORC}
    rec_cache.put(b, rec)
    aidx.set_borrower(b, ["cbDOGE", "USDC"], "cbDOGE")
    added.append(b)
    svr_shot.oracle_feeds(_ORC)                      # фиды оракула в кэше (как на проде)
    return b


def test_replay_2026_10_07_flag_off_misses_b2d_and_shadow_says_so(monkeypatch, _env, capsys):
    b = _put_b2d(_env, monkeypatch)
    cands, _n, _m = svr_shot.scan_candidates(["cbDOGE"], P1664)
    assert b not in [c[0] for c in cands]            # как 07.10: hf_round 1.0019
    shot = svr_shot.on_round("cbDOGE", 1664, P1664, 52274575, 10.0, "preconf")
    out = capsys.readouterr().out
    assert shot["borrowers"] == [] and "anchor_alt=+1/-0" in out
    assert f"anchor_alt + N*=52274581 borrower={b} hf_round=1.0020 alt=0.9938 flag=off" in out


def test_replay_2026_10_07_flag_on_fires_at_b2d(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "MORPHO_ANCHOR_APPLIED", True)
    b = _put_b2d(_env, monkeypatch)
    shot = svr_shot.on_round("cbDOGE", 1664, P1664, 52274575, 10.0, "preconf")
    out = capsys.readouterr().out
    assert shot["borrowers"] == [b]
    assert "hf_round=0.9938" in out and "anchor_alt=+0/-1" in out    # старый якорь убрал бы цель


# ── отметка ставится preconf-фидом и снимается APPLIED ────────────────────────

def test_scheduler_clear_ahead_covers_siblings(monkeypatch):
    from workers import svr_apply_scheduler as sch
    monkeypatch.setattr(sch, "_siblings_of", lambda a: ["cbBTC", "tBTC"])
    for s in ("cbBTC", "tBTC"):
        pc.mark_svr_ahead(s, 8195)
    sch._clear_ahead("cbBTC", 8195)
    assert pc.svr_ahead("cbBTC") is None and pc.svr_ahead("tBTC") is None


# ── F15: отмена сверху вниз ───────────────────────────────────────────────────

def _op(nonce):
    acct = Account.create()
    op_pool.register(acct, nonce)
    return acct


def _entry(op, borrower, key):
    n = op_pool.allocate_nonce_for(op)
    return {"borrower": borrower, "operator": op, "nonce": n, "status": "signed", "key": key,
            "record": {}, "t_send": 0.0}


def _shot(key, entries, unlocked=False):
    svr_shot._shots[key] = {"asset": key[0], "round": key[1], "n_star": 1, "unlocked": unlocked,
                            "borrowers": [e["borrower"] for e in entries], "live": entries}


def _replay_02_01(monkeypatch):
    """KEY_1: cbDOGE nonce 15 (раунд 1664), cbXRP nonce 16 (раунд 1587); обе разлочены."""
    op = _op(15)
    doge = _entry(op, "0xE70D9606", ("cbDOGE", 1664))
    xrp = _entry(op, "0x84724861", ("cbXRP", 1587))
    _shot(("cbDOGE", 1664), [doge])
    _shot(("cbXRP", 1587), [xrp])
    return op, doge, xrp


def test_topdown_on_unlock_releases_both_in_nonce_order(monkeypatch, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", True)
    op, doge, xrp = _replay_02_01(monkeypatch)
    svr_shot.on_unlock("cbDOGE", 1664)               # 15 подпёрт живым 16 — не трогаем
    assert doge["status"] == "signed" and op_pool.get_nonce_for_address(op.address) == 17
    svr_shot.on_unlock("cbXRP", 1587)                # теперь 16, затем 15
    assert xrp["status"] == "unlocked" and doge["status"] == "unlocked"
    assert op_pool.get_nonce_for_address(op.address) == 15
    out = capsys.readouterr().out
    assert out.index("0x84724861 nonce=16") < out.index("0xE70D9606 nonce=15")
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("холостой выстрел"))
    asyncio.run(svr_shot.fire_at(doge))              # t_send cbDOGE: уже снят — молчим


def test_topdown_off_keeps_old_behaviour(monkeypatch):
    op, doge, xrp = _replay_02_01(monkeypatch)
    svr_shot.on_unlock("cbDOGE", 1664)
    svr_shot.on_unlock("cbXRP", 1587)
    assert doge["status"] == "signed" and xrp["status"] == "signed"
    assert op_pool.get_nonce_for_address(op.address) == 17


def test_topdown_never_releases_under_live_round(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", True)
    op = _op(15)
    doge = _entry(op, "0xE70D9606", ("cbDOGE", 1664))
    xrp = _entry(op, "0x84724861", ("cbXRP", 1587))
    _shot(("cbDOGE", 1664), [doge])
    _shot(("cbXRP", 1587), [xrp])                    # cbXRP не разлочен — его 16 летит
    svr_shot.on_unlock("cbDOGE", 1664)
    assert doge["status"] == "signed" and xrp["status"] == "signed"
    assert op_pool.get_nonce_for_address(op.address) == 17


def test_fire_at_does_not_send_released_entry(monkeypatch):
    op = _op(20)
    e = _entry(op, "0xaa", ("cbXRP", 1))
    e["status"] = "unlocked"
    monkeypatch.setattr(svr_shot.time, "time", lambda: 0.0)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("откатан — не отправлять"))
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "unlocked"


# ── F16 ───────────────────────────────────────────────────────────────────────

def test_last_known_survives_eviction():
    rec_cache.put("0xmiss", {"health_factor": 1.008})
    rec_cache.remove("0xmiss")
    assert rec_cache.get("0xmiss") is None
    assert rec_cache.last_known("0xmiss")["health_factor"] == 1.008
    assert rec_cache.last_known("0xmiss", max_age_s=-1) is None
