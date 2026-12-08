"""
B4b (ревью le-base 27.09 §4.2, §10.4) — выстрел по времени, БОЕВОЙ.

На раунде Dual-фида: свежее ончейн-состояние позиции масштабируется на цену раунда
(r = цена раунда / применённая), план и calldata v5, подпись заранее, отправка в
ts(N*) + SVR_SHOT_SEND_OFFSET_SEC из горячего loop'а. Отмена — разлок, опоздание,
kill switch; nonce откатывается, только если после нас его никто не брал.
"""
import asyncio

import pytest
from eth_account import Account

import config
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache import operator_pool as op_pool
from cache.execution_state import clear_execution, is_executing
from cache.price_cache import update_price
from workers import morpho_gate, sniper_broadcast, svr_shot

V5 = "0x00000000000000000000000000000000000000c5"


class _FakeAdapter:
    contract_address = V5

    def __init__(self, ops, *, est=500.0, fail_for=()):
        self.pool_operators = ops
        self.est = est
        self.fail_for = set(fail_for)
        self.planned = []

    def plan_liquidation(self, record, fresh=None):
        if record.get("_b") in self.fail_for:
            raise ValueError("morpho v5: no sellable size")
        self.planned.append(fresh)
        return {"v5": True, "gas_estimate": 500_000, "legs": [{}, {}]}

    def estimate_net_profit_usd(self, record, plan=None):
        return self.est

    def build_liquidation(self, record, borrower, fresh=None, plan=None):
        return b"\x12\x34" + borrower.encode()

_ORC_AA = "0x00000000000000000000000000000000000000aa"
_ORC_BB = "0x00000000000000000000000000000000000000bb"


def _feeds(**legs):
    """Фиды оракула: base=[символы], quote=[символы] → ((proxy, ±1), …)."""
    return tuple([(config.CHAINLINK_FEEDS[s].lower(), 1) for s in legs.get("base", [])]
                 + [(config.CHAINLINK_FEEDS[s].lower(), -1) for s in legs.get("quote", [])])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_SHADOW", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_VERIFY", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_HF_MAX", 1.0, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE_MAX", 3, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V5_CONTRACT_ADDRESS", V5, raising=False)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False, raising=False)
    monkeypatch.setattr(svr_shot, "_siblings", lambda a: [a])
    svr_shot._oracle_feeds.clear()
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: {
        _ORC_AA: _feeds(base=["cbXRP"])}.get(o, ()))
    monkeypatch.setattr(sniper_broadcast, "_hot_loop", object())
    # пулы v5 не читаем: в тесте нет сети
    import services.v5_pool_state as pools
    monkeypatch.setattr(pools, "refresh_once", lambda w3=None: 0)
    svr_shot._shots.clear()
    svr_shot._alias.clear()
    svr_shot._live_skips.clear()
    for k in svr_shot._stats:
        svr_shot._stats[k] = 0
    added = []
    yield added
    for b in added:
        aidx.remove_borrower(b)
        rec_cache.remove(b)
        clear_execution(b)


def _put(added, borrower, *, debt_usd, hf_anchor=1.03, coll="cbXRP", loan="USDC"):
    rec = {
        "_b": borrower,
        "collateral_symbol": coll, "debt_symbol": loan, "lltv": 0.625,
        "collateral_tokens": 1_000.0, "base_debt_tokens": 500.0,
        "hf_anchor": hf_anchor, "anchor_p_coll": 1.52, "anchor_p_loan": 1.0,
        "debt_usd": debt_usd, "liq_bonus": 0.1268, "market_id": "0xm1",
        "oracle": "0x00000000000000000000000000000000000000aa",
    }
    rec_cache.put(borrower, rec)
    aidx.set_borrower(borrower, [coll, loan], coll)
    added.append(borrower)
    return rec


def _operator(nonce=7):
    acct = Account.create()
    op_pool.register(acct, nonce)
    op_pool.set_balance_wei(acct.address, 10 ** 17)
    return acct


def _wire(monkeypatch, adapter, *, applied=(683, 152_000_000), confirm=None, t_star_in=12.0):
    """Раунд 684 с ценой 1.444 (−5% к применённой 1.52), N* через `t_star_in` секунд."""
    monkeypatch.setattr(svr_shot, "applied_answer", lambda asset: applied)
    from core.adapters import registry
    monkeypatch.setattr(registry, "get_adapter", lambda name: adapter)
    state = {"oracle_price": 152 * 10 ** 34, "collateral_raw": 10 ** 24,
             "borrow_raw": 5 * 10 ** 11, "borrow_shares": 1, "hf": 1.03}
    monkeypatch.setattr(morpho_gate, "_confirm_sync",
                        confirm or (lambda b, r: (False, state["oracle_price"], dict(state), "t")))
    scheduled = []

    def _rcts(coro, loop):
        scheduled.append(coro)
        coro.close()
    monkeypatch.setattr(svr_shot.asyncio, "run_coroutine_threadsafe", _rcts)
    now = float(int(svr_shot.time.time()))       # реальные часы: кэш балансов живёт 2 ч
    monkeypatch.setattr(svr_shot.time, "time", lambda: now)
    n_star_ts = now + t_star_in
    ev_block = int((n_star_ts - config.BASE_GENESIS_TS) // 2) - 6
    return scheduled, ev_block, now


def _round(ev_block, now, price=1.444):
    update_price("cbXRP", 1.52)
    return svr_shot.on_round("cbXRP", 684, price, ev_block, 10.0, "preconf", now=now)


# ── модель состояния в N* ─────────────────────────────────────────────────────

def test_round_state_collateral_leg_scales_price_and_hf():
    st = {"oracle_price": 10 ** 36, "hf": 1.0429, "collateral_raw": 5}
    rec = {"collateral_symbol": "cbXRP", "debt_symbol": "USDC", "oracle": _ORC_AA}
    out = svr_shot.round_state(st, rec, ["cbXRP"], 0.95)
    assert out["oracle_price"] == int(10 ** 36 * 0.95)
    assert out["hf"] == pytest.approx(1.0429 * 0.95)
    assert out["collateral_raw"] == 5 and st["hf"] == 1.0429          # оригинал не тронут


def test_round_state_loan_leg_moves_the_other_way():
    """cbBTC/WETH: оракул = BTC/USD ÷ ETH/USD — WETH в котировке, займ дорожает → HF вниз."""
    svr_shot._oracle_feeds[_ORC_BB] = _feeds(base=["cbBTC"], quote=["WETH"])
    st = {"oracle_price": 10 ** 36, "hf": 1.01}
    rec = {"collateral_symbol": "cbBTC", "debt_symbol": "WETH", "oracle": _ORC_BB}
    out = svr_shot.round_state(st, rec, ["WETH"], 1.02)               # займ подорожал на 2%
    assert out["hf"] == pytest.approx(1.01 / 1.02)
    assert out["hf"] < 1.0


def test_round_state_both_legs_on_one_feed_is_none():
    svr_shot._oracle_feeds[_ORC_BB] = _feeds(base=["cbBTC"], quote=["tBTC"])
    rec = {"collateral_symbol": "cbBTC", "debt_symbol": "tBTC", "oracle": _ORC_BB}
    assert svr_shot.round_state({"oracle_price": 1, "hf": 1.0}, rec, ["cbBTC", "tBTC"], 0.9) is None


# ── 28.09 11:02: раунд WETH 5751 → weETH/WETH, v5 MorphoSkipped(healthy) ─────────
# Оракул 0xce629400 читает только BASE_FEED_1 = «weETH / eETH Exchange Rate»: ETH/USD
# курс не двигает. Старая модель делила HF на r по долговой ноге: 1.0011 → «0.9993».
_ORC_WEETH = "0xce629400c6aedb64f087cac40ae6a382aeeef490"
_WEETH_ETH_RATE = "0x35e9d7001819ea3b39da906ae6b06a62cfe2c181"


def test_round_state_ratio_oracle_is_not_moved_by_usd_round():
    svr_shot._oracle_feeds[_ORC_WEETH] = ((_WEETH_ETH_RATE, 1),)
    rec = {"collateral_symbol": "weETH", "debt_symbol": "WETH", "oracle": _ORC_WEETH}
    st = {"oracle_price": 1104557347435150105 * 10 ** 18, "hf": 1.0011}
    assert svr_shot.feed_exponent(_ORC_WEETH, ["WETH"]) == 0
    assert svr_shot.round_state(st, rec, ["WETH"], 2660.436283 / 2655.6461) is None


def test_replay_2026_09_28_weeth_weth_is_not_signed(monkeypatch, _env, capsys):
    """Реплей: кандидат weETH/WETH на раунде WETH не доходит ни до confirm, ни до подписи."""
    svr_shot._oracle_feeds[_ORC_WEETH] = ((_WEETH_ETH_RATE, 1),)
    rec = _put(_env, "0x84a1b650", debt_usd=18, coll="weETH", loan="WETH")
    rec["oracle"] = _ORC_WEETH
    ad = _FakeAdapter([_operator()])
    confirmed = []
    scheduled, ev_block, now = _wire(
        monkeypatch, ad, applied=(5750, 265_564_610_000),
        confirm=lambda b, r: confirmed.append(b) or (False, 1, {"oracle_price": 1, "hf": 1.0011}, "t"))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    shot = {"asset": "WETH", "round": 5751, "price": 2660.436283, "syms": ["WETH"],
            "n_star": 1, "t_star": now + 12, "unlocked": False, "live": [],
            "cands": [("0x84a1b650", 0.5)]}
    svr_shot._shots[("WETH", 5751)] = shot
    assert svr_shot.arm_live(("WETH", 5751)) == []
    assert svr_shot._live_skips == {"feed_not_in_oracle": 1}
    assert confirmed == [] and scheduled == [] and not is_executing("0x84a1b650")
    assert "не читает WETH" in capsys.readouterr().out


def test_unknown_oracle_feeds_fail_closed(monkeypatch, _env):
    """Фиды оракула не прочитаны (RPC) — не стреляем вслепую."""
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: None)
    _put(_env, "0xb1", debt_usd=10_000)
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert svr_shot._live_skips == {"oracle_feeds_read": 1}
    assert svr_shot._oracle_feeds == {}                               # сбой не кэшируется


def test_applied_answer_strips_proxy_phase(monkeypatch):
    rid = (3 << 64) | 683
    word = lambda v: v.to_bytes(32, "big", signed=True).hex()
    res = "0x" + word(rid) + word(152_000_000) + word(0) * 3
    monkeypatch.setattr(svr_shot, "_rpc", lambda m, p: res)
    monkeypatch.setattr(svr_shot, "_rpc_race", lambda m, p: res)      # PR2132-A: SVR_SHOT_FAST_PREP
    assert svr_shot.applied_answer("cbXRP") == (683, 152_000_000)


def test_default_send_offset_is_inside_the_measured_gap():
    """Замер 28.09: последний батч N*−1 — ts−2.44, первый батч N* — ts−1.96."""
    assert -2.44 < config.SVR_SHOT_SEND_OFFSET_SEC < -1.96


# ── подготовка ────────────────────────────────────────────────────────────────

def test_live_off_without_v5(monkeypatch, _env):
    monkeypatch.setattr(config, "MORPHO_V5_ENABLED", False, raising=False)
    _put(_env, "0xb1", debt_usd=10_000)
    called = []
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: called.append(key))
    assert svr_shot.on_round("cbXRP", 684, 1.444, 100, 10.0, "sealed") is None
    assert called == []


def test_live_without_shadow_still_handles_rounds(monkeypatch, _env):
    """SHADOW=0, LIVE=1: и preconf-фид, и планировщик обязаны звать on_round — вызывающие
    смотрят svr_shot.enabled(), а не флаг тени."""
    _put(_env, "0xb1", debt_usd=10_000)
    assert config.SVR_SHOT_SHADOW is False and svr_shot.enabled()
    called = []
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: called.append(key))
    update_price("cbXRP", 1.52)
    assert svr_shot.on_round("cbXRP", 684, 1.444, 100, 10.0, "preconf") is not None
    assert called == [("cbXRP", 684)]
    import inspect
    from services import flashblocks_feed
    assert "_svr_shot.enabled()" in inspect.getsource(flashblocks_feed._handle_answer_updated)


def test_cascade_candidate_is_signed_ahead_with_round_state(monkeypatch, _env, capsys):
    """Запись hf=1.03, цена раунда −5% → hf_round 0.9785: план строится на состоянии N*
    (oracle.price ×0.95), tx подписана оператором с наибольшим балансом, claim держится,
    корутина отправки поставлена в горячий loop."""
    _put(_env, "0xbig", debt_usd=79_623)
    poor, rich = _operator(3), _operator(7)
    op_pool.set_balance_wei(poor.address, 10 ** 15)
    ad = _FakeAdapter([poor, rich])
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    shot = _round(ev_block, now)
    signed = svr_shot.arm_live(("cbXRP", 684))
    assert len(signed) == 1 and len(scheduled) == 1
    e = signed[0]
    assert e["operator"] is rich and e["nonce"] == 7
    assert op_pool.get_nonce_for_address(rich.address) == 8
    assert e["hf_round"] == pytest.approx(1.03 * 0.95)
    assert ad.planned[0]["oracle_price"] == int(152 * 10 ** 34 * 0.95)
    assert e["t_send"] == pytest.approx(shot["t_star"] + config.SVR_SHOT_SEND_OFFSET_SEC)
    assert is_executing("0xbig")
    tx = Account.recover_transaction(e["raw_tx"])
    assert tx == rich.address
    assert "live signed N*=" in capsys.readouterr().out


def test_already_applied_round_is_left_to_reactive_path(monkeypatch, _env):
    _put(_env, "0xb1", debt_usd=10_000)
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad, applied=(684, 144_400_000))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert svr_shot._live_skips == {"already_applied": 1}
    assert not is_executing("0xb1")


def test_onchain_hf_above_round_threshold_is_not_signed(monkeypatch, _env):
    """Модель записи сказала «ликвидируема», но свежее ончейн-состояние × r — нет."""
    _put(_env, "0xb1", debt_usd=10_000, hf_anchor=1.03)
    st = {"oracle_price": 10 ** 36, "hf": 1.08, "collateral_raw": 1, "borrow_raw": 1}
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad,
                                     confirm=lambda b, r: (False, 1, dict(st), "t"))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert svr_shot._live_skips == {"hf_round_ge_1": 1}
    assert scheduled == [] and not is_executing("0xb1")


def test_confirm_rpc_failure_and_already_liquidatable_skip(monkeypatch, _env):
    _put(_env, "0xa", debt_usd=20_000)
    _put(_env, "0xb", debt_usd=10_000)
    verdicts = {"0xa": (None, None, None, ""), "0xb": (True, 1, {"hf": 0.99, "oracle_price": 1}, "t")}
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad, confirm=lambda b, r: verdicts[b])
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert svr_shot._live_skips == {"confirm_rpc": 1, "already_liquidatable": 1}


def test_too_late_to_prepare(monkeypatch, _env):
    _put(_env, "0xb1", debt_usd=10_000)
    ad = _FakeAdapter([_operator()])
    scheduled, ev_block, now = _wire(monkeypatch, ad, t_star_in=2.4)   # t_send через 0.1 с
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert "too_late" in svr_shot._live_skips


def test_one_bad_candidate_does_not_stop_the_round(monkeypatch, _env):
    _put(_env, "0xbad", debt_usd=50_000)
    _put(_env, "0xgood", debt_usd=10_000)
    ad = _FakeAdapter([_operator(), _operator()], fail_for={"0xbad"})
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    signed = svr_shot.arm_live(("cbXRP", 684))
    assert [e["borrower"] for e in signed] == ["0xgood"]
    assert svr_shot._live_skips.get("prep_error") == 1


def test_low_profit_not_signed(monkeypatch, _env):
    _put(_env, "0xb1", debt_usd=10_000)
    ad = _FakeAdapter([_operator()], est=0.1)
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    assert svr_shot.arm_live(("cbXRP", 684)) == []
    assert svr_shot._live_skips == {"low_profit": 1}


# ── отправка ──────────────────────────────────────────────────────────────────

def _signed_entry(monkeypatch, _env):
    _put(_env, "0xbig", debt_usd=79_623)
    op = _operator(11)
    ad = _FakeAdapter([op])
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    e = svr_shot.arm_live(("cbXRP", 684))[0]
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 0.01)
    return e, op


def test_fire_at_sends_through_the_normal_fire_path(monkeypatch, _env):
    e, op = _signed_entry(monkeypatch, _env)
    sent = []

    async def _fake_fire(raw_tx, borrower, *a, **kw):
        sent.append((raw_tx, borrower, kw["trigger_reason"], kw["operator_address"]))
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro", _fake_fire)
    asyncio.run(svr_shot.fire_at(e))
    assert sent == [(e["raw_tx"], "0xbig", "svr_shot", op.address)]
    assert e["status"] == "sent" and svr_shot._stats["live_sent"] == 1
    assert is_executing("0xbig")              # claim снимет квитанция, не мы


def test_fire_at_unlock_aborts_and_rolls_nonce_back(monkeypatch, _env):
    e, op = _signed_entry(monkeypatch, _env)
    svr_shot.on_unlock("cbXRP", 684)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("не должен отправлять"))
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "unlocked"
    assert op_pool.get_nonce_for_address(op.address) == 11
    assert not is_executing("0xbig")


def test_fire_at_abort_with_nonce_gap_sends_anyway(monkeypatch, _env):
    """Кошелёк успел выдать nonce+1 реактивному файру: откат оставил бы его за дырой."""
    e, op = _signed_entry(monkeypatch, _env)
    op_pool.allocate_nonce_for(op)                                       # чужой файр: 12
    svr_shot.on_unlock("cbXRP", 684)
    sent = []

    async def _fake_fire(raw_tx, borrower, *a, **kw):
        sent.append(borrower)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro", _fake_fire)
    asyncio.run(svr_shot.fire_at(e))
    assert sent == ["0xbig"] and op_pool.get_nonce_for_address(op.address) == 13


def test_fire_at_late_aborts(monkeypatch, _env):
    e, op = _signed_entry(monkeypatch, _env)
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 1.0)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("не должен отправлять"))
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "late" and svr_shot._stats["live_aborted"] == 1


def test_fire_at_dry_run_releases(monkeypatch, _env, capsys):
    e, op = _signed_entry(monkeypatch, _env)
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", True, raising=False)
    asyncio.run(svr_shot.fire_at(e))
    assert "[DRY_RUN] SVR_SHOT FIRE 0xbig" in capsys.readouterr().out
    assert op_pool.get_nonce_for_address(op.address) == 11
    assert not is_executing("0xbig") and svr_shot._stats["live_dry"] == 1


# ── посадка ───────────────────────────────────────────────────────────────────

def test_landing_reports_block_and_index(monkeypatch, _env):
    shot = {"n_star": 51354208, "live": [
        {"borrower": "0x549f8311aa", "status": "sent", "tx_hash": "0x01"},
        {"borrower": "0xdb4c34edaa", "status": "sent", "tx_hash": "0x02"},
        {"borrower": "0xskipped00", "status": "late", "tx_hash": "0x03"},
    ]}
    rcs = {"0x01": {"blockNumber": hex(51354208), "transactionIndex": "0x1", "status": "0x1"},
           "0x02": None}
    monkeypatch.setattr(svr_shot, "_rpc", lambda m, p: rcs[p[0]])
    out = svr_shot._landing(shot)
    assert out == "0x549f8311@+0/idx1/st1 0xdb4c34ed:not_found"
    assert svr_shot._stats["landed_nstar"] == 1 and svr_shot._stats["landed_missing"] == 1
