"""
BR20 (замер BR20-1, 13.10): не-Atlas деньги берут в том же флешблоке, что триггер, или в следующем;
реактивный путь (confirm ~650 мс, p50 1.7 с) достаёт $0.5k из $137k за 30 дней.

  BR20a — SVR_SHOT_ON_UNLOCK: выстрел раунда, подписанный заранее (B4b), уходит в миг разлока Atlas
          из ленты флешблоков; цели, которые Atlas взял в транзакции разлока, откатываются; без
          разлока до t_send — откат (таймер N* выключен с 08.10). Ставка — с полом над бэкранерами.
  BR20b — SVR_TRANSMIT_SHOT: фид без SVR (cbETH): состояние позиций у порога прогрето заранее, на
          AnswerUpdated во флешблоке — состояние × r^e, план, подпись, отправка сразу, без confirm.
"""
import asyncio

import pytest

import config
import services.flashblocks_feed as fb
from cache import morpho_asset_index as aidx
from cache import morpho_record_cache as rec_cache
from cache import operator_pool as op_pool
from cache.execution_state import clear_execution, is_executing
from cache.price_cache import update_price
from workers import morpho_gate, sniper_broadcast, svr_shot
from tests.test_b4b_svr_shot_live_2026_09_28 import (  # noqa: F401  (стенд B4b)
    _FakeAdapter, _ORC_AA, _env, _feeds, _operator, _put, _round, _wire,
)

_ORC_CB = "0x00000000000000000000000000000000000000cb"


class _JointAdapter(_FakeAdapter):
    """Совместный план (BR9d) передаёт наложение пулов."""

    def plan_liquidation(self, record, fresh=None, pool_overlay=None):
        return super().plan_liquidation(record, fresh)


@pytest.fixture(autouse=True)
def _br20(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", False, raising=False)       # таймер выключен
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", True, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", False, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_SHOT", True, raising=False)
    monkeypatch.setattr(config, "SVR_TRANSMIT_ASSETS", frozenset({"cbETH"}), raising=False)
    monkeypatch.setattr(svr_shot, "_read_oracle_feeds", lambda o: {
        _ORC_AA: _feeds(base=["cbXRP"]), _ORC_CB: _feeds(base=["cbETH"])}.get(o, ()))
    svr_shot._cutoff_of.pop("cbETH", None)
    svr_shot._warm.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()
    yield
    svr_shot._warm.clear()
    with fb._preconf_liq_lock:
        fb._preconf_liq.clear()


def _signed(monkeypatch, _env, borrowers=("0xbig",)):
    for i, b in enumerate(borrowers):
        _put(_env, b, debt_usd=79_623 - i)
    op = _operator(11)
    ad = _FakeAdapter([op])
    scheduled, ev_block, now = _wire(monkeypatch, ad)
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    ents = svr_shot.arm_live(("cbXRP", 684))
    return ents, op, now


def _capture_fire(monkeypatch):
    sent = []

    async def _fake_fire(raw_tx, borrower, *a, **kw):
        sent.append((borrower, kw["trigger_reason"]))
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro", _fake_fire)
    return sent


# ── BR20a: подпись есть и без таймера ─────────────────────────────────────────

def test_unlock_mode_signs_without_timer(monkeypatch, _env):
    ents, op, _ = _signed(monkeypatch, _env)
    assert len(ents) == 1 and ents[0]["status"] == "signed" and not ents[0].get("go")


def test_preconf_unlock_fires_signed_shot_now(monkeypatch, _env, capsys):
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    go = svr_shot.on_unlock("cbXRP", 684, "preconf")
    assert go == [e] and e["go"] and e["unlock_src"] == "preconf"
    sent = _capture_fire(monkeypatch)
    monkeypatch.setattr(svr_shot.time, "time", lambda: now + 0.05)   # задолго до t_send
    asyncio.run(svr_shot.fire_at(e))
    assert sent == [("0xbig", "svr_unlock")]
    assert e["status"] == "sent" and svr_shot._stats["unlock_sent"] == 1
    assert "[SVR_SHOT] unlock FIRE 0xbig" in capsys.readouterr().out


def test_unknown_round_unlocks_pending_round_of_the_feed(monkeypatch, _env):
    """Окно scheduler'а не знало раунд (rnd=0) — разлок относится к раунду фида с N* впереди."""
    ents, op, _ = _signed(monkeypatch, _env)
    assert svr_shot.on_unlock("cbXRP", 0, "preconf") == ents


def test_atlas_target_is_dropped_and_nonce_rolled_back(monkeypatch, _env, capsys):
    ents, op, now = _signed(monkeypatch, _env)
    fb._record_preconf_liq("0xbig", "morpho")          # Liquidate Atlas в той же транзакции
    assert svr_shot.on_unlock("cbXRP", 684, "preconf") == []
    assert ents[0]["status"] == "atlas_took"
    assert op_pool.get_nonce_for_address(op.address) == 11
    assert not is_executing("0xbig")
    assert "unlock drop 0xbig" in capsys.readouterr().out


def test_unlock_during_signing_fires_shots_signed_after_it(monkeypatch, _env):
    """Разлок пришёл между началом подготовки и подписью — выстрел уходит сразу, не ждёт t_send."""
    _put(_env, "0xbig", debt_usd=79_623)
    op = _operator(11)
    scheduled, ev_block, now = _wire(monkeypatch, _FakeAdapter([op]))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    real = svr_shot._confirm_one

    def _confirm_then_unlock(shot, b, ratio):
        out = real(shot, b, ratio)
        svr_shot.on_unlock("cbXRP", 684, "preconf")     # пока шёл confirm
        return out
    monkeypatch.setattr(svr_shot, "_confirm_one", _confirm_then_unlock)
    e = svr_shot.arm_live(("cbXRP", 684))[0]
    assert e["go"] and e["unlock_src"] == "preconf+late_sign"


def test_sealed_unlock_after_preconf_does_not_refire(monkeypatch, _env):
    ents, op, now = _signed(monkeypatch, _env)
    svr_shot.on_unlock("cbXRP", 684, "preconf")
    assert svr_shot.on_unlock("cbXRP", 684, "sealed") == []


def test_sealed_unlock_fires_when_feed_missed_it(monkeypatch, _env):
    ents, op, now = _signed(monkeypatch, _env)
    assert svr_shot.on_unlock("cbXRP", 684, "sealed") == ents
    assert ents[0]["unlock_src"] == "sealed"


def test_topdown_release_skips_shots_going_out(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_ABORT_TOPDOWN", True, raising=False)
    ents, op, now = _signed(monkeypatch, _env)
    svr_shot.on_unlock("cbXRP", 684, "preconf")
    assert ents[0]["status"] == "signed" and ents[0]["go"]


def test_no_unlock_by_t_send_rolls_back(monkeypatch, _env):
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("без разлока не отправляем"))
    monkeypatch.setattr(svr_shot.time, "time", lambda: e["t_send"] + 0.01)
    asyncio.run(svr_shot.fire_at(e))
    assert e["status"] == "no_unlock"
    assert op_pool.get_nonce_for_address(op.address) == 11 and not is_executing("0xbig")


def test_timer_mode_unchanged_when_unlock_flag_off(monkeypatch, _env):
    """SVR_SHOT_ON_UNLOCK=0, SVR_SHOT_LIVE=1 — разлок по-прежнему отменяет выстрел."""
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", True, raising=False)
    ents, op, now = _signed(monkeypatch, _env)
    assert svr_shot.on_unlock("cbXRP", 684, "preconf") == []
    monkeypatch.setattr(svr_shot.time, "time", lambda: ents[0]["t_send"] + 0.01)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("не должен отправлять"))
    asyncio.run(svr_shot.fire_at(ents[0]))
    assert ents[0]["status"] == "unlocked"


def test_wake_sets_event_through_hot_loop(monkeypatch):
    calls = []

    class _Loop:
        def call_soon_threadsafe(self, fn):
            calls.append(fn)
            fn()
    monkeypatch.setattr(sniper_broadcast, "_hot_loop", _Loop())
    e = {"wake": asyncio.Event()}
    svr_shot._wake(e)
    assert calls and e["wake"].is_set()


def test_fire_at_waits_on_event_not_t_send():
    """Корутина просыпается по событию, а не спит до t_send (10 с)."""
    import time as _t

    async def run():
        e = {"t_send": _t.time() + 10.0, "wake": asyncio.Event(), "status": "aborted"}
        asyncio.get_running_loop().call_later(0.05, e["wake"].set)
        t0 = _t.time()
        await svr_shot.fire_at(e)
        return _t.time() - t0
    assert asyncio.run(run()) < 1.0


# ── ставка ────────────────────────────────────────────────────────────────────

def test_race_tip_floor(monkeypatch):
    update_price("WETH", 2500.0)
    monkeypatch.setattr(config, "SVR_UNLOCK_TIP_MIN_GWEI", 1.5, raising=False)
    monkeypatch.setattr(config, "SVR_UNLOCK_TIP_MAX_PCT", 0.35, raising=False)
    monkeypatch.setattr(config, "SVR_RACE_TIP_PCT", 0.0, raising=False)      # RT выкл — пол, как было
    fees = {"maxFeePerGas": int(0.3e9), "maxPriorityFeePerGas": int(0.2e9)}
    # 1.5 gwei × 500k = 0.00075 ETH ≈ $1.9 ≤ 35% × $100 → пол
    out = svr_shot._race_tip_floor(fees, 100.0, 500_000, 600_000, 10 ** 17, None)
    assert out["maxPriorityFeePerGas"] == int(1.5e9) and out["maxFeePerGas"] == int(1.6e9)
    # $3 приз — пол дороже 35% → как было
    assert svr_shot._race_tip_floor(fees, 3.0, 500_000, 600_000, 10 ** 17, None) == fees
    # потолок совместного плана ниже пола
    out = svr_shot._race_tip_floor(fees, 100.0, 500_000, 600_000, 10 ** 17, int(0.9e9))
    assert out["maxPriorityFeePerGas"] == int(0.9e9)
    # баланс не держит gasLimit × maxFee → как было
    assert svr_shot._race_tip_floor(fees, 100.0, 500_000, 600_000, 10 ** 14, None) == fees
    # ставка уже выше пола
    hi = {"maxFeePerGas": int(5e9), "maxPriorityFeePerGas": int(4e9)}
    assert svr_shot._race_tip_floor(hi, 100.0, 500_000, 600_000, 10 ** 17, None) == hi


# ── лента: разлок после ликвидаций выборки ────────────────────────────────────

def test_feed_handles_unlock_after_liquidations_of_the_same_poll(monkeypatch):
    agg = "0x" + "ab" * 20
    seen = {}
    unlock = {"address": agg, "topics": [fb._T_SECONDARY_ROUND, hex(1720)],
              "blockNumber": hex(10 ** 9), "transactionHash": "0x" + "ed" * 32, "logIndex": "0x1"}
    liq = {"address": config.MORPHO_BLUE_ADDRESS,
           "topics": [fb._T_MORPHO_LIQ, "0x" + "11" * 32, "0x" + "00" * 32,
                      "0x" + "00" * 12 + "77" * 20],
           "blockNumber": hex(10 ** 9), "transactionHash": "0x" + "ed" * 32, "logIndex": "0x2"}

    def _rpc(session, method, params):
        return [unlock, liq] if method == "eth_getLogs" else None
    monkeypatch.setattr(fb, "_rpc", _rpc)
    monkeypatch.setattr(fb, "_check_own_tx", lambda s: None)
    monkeypatch.setattr(fb, "_catchup_liquidations", lambda *a: None)
    monkeypatch.setattr(fb, "_block_is_stale", lambda b: False)
    monkeypatch.setattr(fb, "_handle_secondary_round",
                        lambda log, m: seen.setdefault("took", fb.is_preconf_liquidated("0x" + "77" * 20)))
    fb._poll_once(None, {agg: "cbXRP"})
    assert seen["took"] is True


def test_scheduler_preconf_unlock_hands_round_to_svr_shot(monkeypatch):
    import time as _t
    from cache import price_cache as pc
    from workers import svr_apply_scheduler as sched
    calls = []
    monkeypatch.setattr(sched._svr_shot, "on_unlock", lambda a, r, src="sealed": calls.append((a, r, src)))
    monkeypatch.setattr(sched, "_wake_morpho", lambda *a: None)
    monkeypatch.setattr(sched, "_siblings_of", lambda a: [a])
    pc.set_apply_window("cbXRP", _t.time() + 8.0, 1.44, 1720)
    try:
        sched.on_preconf_unlock("cbXRP", 123, "0xab")
    finally:
        pc.clear_apply_window("cbXRP")
    assert calls == [("cbXRP", 1720, "preconf")]


# ── BR20b: transmit cbETH ─────────────────────────────────────────────────────

def _put_cbeth(_env, borrower, *, hf_anchor=1.01, debt_usd=40_000):
    rec = {"_b": borrower, "collateral_symbol": "cbETH", "debt_symbol": "USDC", "lltv": 0.86,
           "collateral_tokens": 20.0, "base_debt_tokens": 40_000.0,
           "hf_anchor": hf_anchor, "anchor_p_coll": 2754.75, "anchor_p_loan": 1.0,
           "debt_usd": debt_usd, "liq_bonus": 0.0438, "market_id": "0xcb",
           "oracle": _ORC_CB}
    rec_cache.put(borrower, rec)
    aidx.set_borrower(borrower, ["cbETH", "USDC"], "cbETH")
    _env.append(borrower)
    return rec


def _wire_transmit(monkeypatch, _env, *, hf=1.01):
    update_price("cbETH", 2754.75)
    op = _operator(3)
    ad = _JointAdapter([op])
    from core.adapters import registry
    monkeypatch.setattr(registry, "get_adapter", lambda name: ad)
    monkeypatch.setattr(svr_shot, "applied_answer", lambda a: (500, 275_475_000_000))
    state = {"oracle_price": 2754 * 10 ** 24, "collateral_raw": 20 * 10 ** 18,
             "borrow_raw": 40_000 * 10 ** 6, "borrow_shares": 1, "hf": hf}
    monkeypatch.setattr(morpho_gate, "_confirm_sync",
                        lambda b, r, use_reserved=True: (False, state["oracle_price"], dict(state), "t"))
    sched = []
    monkeypatch.setattr(svr_shot.asyncio, "run_coroutine_threadsafe",
                        lambda coro, loop: (sched.append(coro), coro.close()))

    class _Sync:
        def submit(self, fn, *a):
            fn(*a)
    monkeypatch.setattr(svr_shot, "_tx_pool", _Sync())
    monkeypatch.setattr(svr_shot.threading, "Timer",
                        lambda *a, **k: type("T", (), {"start": lambda s: None, "daemon": True})())
    return op, ad, sched


def test_transmit_warm_reads_state_without_reserved_node(monkeypatch, _env):
    _put_cbeth(_env, "0xcb1")
    _put_cbeth(_env, "0xcbfar", hf_anchor=1.2)         # далеко от порога — не греем
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env)
    used = []
    monkeypatch.setattr(morpho_gate, "_confirm_sync",
                        lambda b, r, use_reserved=True: (used.append(use_reserved) or
                                                         (False, 1, {"hf": 1.01, "oracle_price": 1}, "t")))
    assert svr_shot.transmit_warm_once() == 1
    assert used == [False]
    w = svr_shot._warm["0xcb1"]
    assert w["round"] == 500 and abs(w["price"] - 2754.75) < 1e-9


def test_transmit_warm_drops_pass_when_round_changes_mid_read(monkeypatch, _env):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env)
    rounds = iter([(500, 275_475_000_000), (501, 270_000_000_000)])
    monkeypatch.setattr(svr_shot, "applied_answer", lambda a: next(rounds))
    assert svr_shot.transmit_warm_once() == 0 and not svr_shot._warm


def test_transmit_fires_warm_target_immediately(monkeypatch, _env, capsys):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    op, ad, sched = _wire_transmit(monkeypatch, _env)
    svr_shot.transmit_warm_once()
    shot = svr_shot.on_transmit("cbETH", 501, 2700.0, 52531717)   # −2% → HF 1.01 × 0.98 = 0.99
    assert shot["borrowers"] == ["0xcb1"]
    e = shot["live"][0]
    assert e["go"] and e["status"] == "signed" and len(sched) == 1
    assert abs(ad.planned[0]["hf"] - 1.01 * 2700.0 / 2754.75) < 1e-9
    assert e["key"] == ("transmit:cbETH", 501)
    sent = _capture_fire(monkeypatch)
    asyncio.run(svr_shot.fire_at(e))
    assert sent == [("0xcb1", "svr_transmit")] and is_executing("0xcb1")
    out = capsys.readouterr().out
    assert "[SVR_SHOT] transmit cbETH round=501" in out and "transmit FIRE 0xcb1" in out
    # повтор того же раунда (две выборки ленты) — не дублируется
    assert svr_shot.on_transmit("cbETH", 501, 2700.0, 52531717) is None
    clear_execution("0xcb1")


def test_transmit_round_gap_is_not_scaled(monkeypatch, _env):
    """Прогрет раунд 500, пришёл 502 (501 пропущен) — состояние не той цены, не стреляем."""
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env)
    svr_shot.transmit_warm_once()
    shot = svr_shot.on_transmit("cbETH", 502, 2700.0, 1)
    assert shot["borrowers"] == [] and shot["live"] == []


def test_transmit_healthy_after_round_not_fired(monkeypatch, _env):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env, hf=1.015)
    svr_shot.transmit_warm_once()
    shot = svr_shot.on_transmit("cbETH", 501, 2740.0, 1)           # −0.5% → 1.0099
    assert shot["borrowers"] == []


def test_transmit_stale_warm_state_is_ignored(monkeypatch, _env):
    _put_cbeth(_env, "0xcb1")
    svr_shot._oracle_feeds[_ORC_CB] = _feeds(base=["cbETH"])
    _wire_transmit(monkeypatch, _env)
    svr_shot.transmit_warm_once()
    svr_shot._warm["0xcb1"]["ts"] -= 120
    assert svr_shot.on_transmit("cbETH", 501, 2700.0, 1)["borrowers"] == []


def test_transmit_off_and_dual_feed_are_ignored(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_TRANSMIT_SHOT", False, raising=False)
    assert svr_shot.on_transmit("cbETH", 501, 2700.0, 1) is None
    monkeypatch.setattr(config, "SVR_TRANSMIT_SHOT", True, raising=False)
    svr_shot.set_cutoff("cbETH", 10.0)                             # стал Dual — это BR20a
    try:
        assert svr_shot.on_transmit("cbETH", 501, 2700.0, 1) is None
    finally:
        svr_shot._cutoff_of.pop("cbETH", None)


def test_feed_answer_updated_calls_on_transmit(monkeypatch):
    agg = "0x" + "cd" * 20
    calls = []
    monkeypatch.setattr(svr_shot, "on_transmit", lambda *a: calls.append(a))
    monkeypatch.setattr(svr_shot, "enabled", lambda: False)
    log = {"address": agg, "topics": [fb._T_ANSWER_UPDATED, hex(270_000_000_000), hex(501)],
           "blockNumber": hex(52531717), "transactionHash": "0x" + "aa" * 32}
    with fb._seen_lock:
        fb._seen.clear()
    fb._handle_answer_updated(log, {agg: "cbETH"})
    assert calls == [("cbETH", 501, 2700.0, 52531717)]


# ── ATD (04.11): взятые чужими — откат сверху вниз, а не по таймерам вразнобой ──

def _took_setup(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_ON_UNLOCK", False, raising=False)
    monkeypatch.setattr(config, "SVR_SHOT_LIVE", True, raising=False)
    ents, op, now = _signed(monkeypatch, _env, borrowers=("0xa1", "0xa2", "0xa3"))
    assert len(ents) == 3 and sorted(e["nonce"] for e in ents) == [11, 12, 13]
    for e in ents:
        fb._record_preconf_liq(e["borrower"], "morpho")
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro",
                        lambda *a, **k: pytest.fail("взятые чужими не отправляем"))
    low = min(ents, key=lambda e: e["nonce"])
    monkeypatch.setattr(svr_shot.time, "time", lambda: low["t_send"] + 0.01)
    return ents, op, low


def test_took_lowest_timer_releases_whole_lane_topdown(monkeypatch, _env):
    ents, op, low = _took_setup(monkeypatch, _env)
    asyncio.run(svr_shot.fire_at(low))                       # таймер нижнего — первым
    assert [e["status"] for e in ents] == ["atlas_took"] * 3
    assert op_pool.get_nonce_for_address(op.address) == 11


def test_took_topdown_flag_off_is_old_behaviour(monkeypatch, _env):
    monkeypatch.setattr(config, "SVR_SHOT_TOOK_TOPDOWN", False, raising=False)
    ents, op, low = _took_setup(monkeypatch, _env)
    sent = []

    async def _fake(raw_tx, borrower, *a, **kw):
        sent.append(borrower)
    monkeypatch.setattr(sniper_broadcast, "_fire_async_coro", _fake)
    asyncio.run(svr_shot.fire_at(low))
    assert sent == [low["borrower"]]                         # подпёрт → ушёл вхолостую (как было)


def test_took_topdown_keeps_live_target_above(monkeypatch, _env):
    """Над взятыми — живая цель: её не трогаем, взятые под ней не откатить (дыра) — как было."""
    ents, op, low = _took_setup(monkeypatch, _env)
    top = max(ents, key=lambda e: e["nonce"])
    with fb._preconf_liq_lock:
        fb._preconf_liq.pop(top["borrower"].lower(), None)
    svr_shot._release_took_topdown()
    assert top["status"] == "signed"
    assert all(e["status"] == "signed" for e in ents)


# ── U1F (06.11): после Denim выстрел по разлоку = N+2 — флагом не шлём, откатываем ──────────

def test_unlock_nofire_rolls_back_instead_of_sending(monkeypatch, _env, capsys):
    monkeypatch.setattr(config, "SVR_SHOT_UNLOCK_FIRE", False, raising=False)
    ents, op, now = _signed(monkeypatch, _env)
    e = ents[0]
    released = []
    def rel(ent, why):                                 # как настоящий: выстрел выходит из «signed»
        released.append((ent, why))
        ent["status"] = "released"
        return True
    monkeypatch.setattr(svr_shot, "_release", rel)
    sent = []
    monkeypatch.setattr(svr_shot, "_direct", lambda ent, why: sent.append(why))
    assert svr_shot.on_unlock("cbXRP", 684, "preconf") == []
    assert not e.get("go") and sent == []
    assert released == [(e, "atlas_took")]            # тот же путь отката, что у целей Atlas
    assert svr_shot._stats.get("unlock_nofire", 0) >= 1
    out = capsys.readouterr().out
    assert "unlock nofire cbXRP" in out and "Atlas ликвидировал" not in out


def test_unlock_fire_default_unchanged(monkeypatch, _env):
    ents, op, _ = _signed(monkeypatch, _env)
    assert svr_shot.on_unlock("cbXRP", 684, "preconf") == ents


def test_late_sign_after_unlock_nofire_rolls_back(monkeypatch, _env, capsys):
    """LSN (07.11, cbXRP 2325): разлок пришёл во время подписи, SVR_SHOT_UNLOCK_FIRE=0 → выстрел НЕ уходит
    (было: late_sign мимо флага, 0xACc63ce6 +369 мс → MorphoSkipped), а откатывается как атлас-цель."""
    monkeypatch.setattr(config, "SVR_SHOT_UNLOCK_FIRE", False, raising=False)
    _put(_env, "0xbig", debt_usd=79_623)
    op = _operator(11)
    scheduled, ev_block, now = _wire(monkeypatch, _FakeAdapter([op]))
    monkeypatch.setattr(svr_shot, "_submit_prep", lambda key: None)
    _round(ev_block, now)
    real = svr_shot._confirm_one

    def _confirm_then_unlock(shot, b, ratio):
        out = real(shot, b, ratio)
        svr_shot.on_unlock("cbXRP", 684, "preconf")
        return out
    monkeypatch.setattr(svr_shot, "_confirm_one", _confirm_then_unlock)
    sent, released = [], []
    monkeypatch.setattr(svr_shot, "_direct", lambda ent, why: sent.append(why))

    def rel(ent, why):
        released.append(why)
        ent["status"] = "released"
        return True
    monkeypatch.setattr(svr_shot, "_release", rel)
    e = svr_shot.arm_live(("cbXRP", 684))[0]
    assert not e.get("go") and sent == []
    assert released == ["atlas_took"] and e.get("nofire")
    assert "unlock nofire late_sign" in capsys.readouterr().out
