"""Исполнитель стоящих validity tx: постановка → перекат → посадка / чужой nonce / нет денег / замена / пауза."""
from eth_account import Account

from exec.validity import upper_bound
from exec.vt_lane import Plan, VtLane
from exec.wallet_fleet import WalletFleet
from tests.unit.fakes import KEY, FakeGas, FakePool, FakeSender, clock_now, receipt

GWEI = 10**9


def make(sender=None, mode="live", paused=lambda: "", **floors):
    pool = FakePool()
    fleet = WalletFleet({"a": KEY}, {"a": "s1"}, 8453)
    w = fleet.wallets["a"]
    w.balance, w.nonce.chain = 10**18, 7
    j: list[dict] = []

    def journal(kind, **kw):
        rec = {"k": kind, **kw}
        j.append(rec)
        return rec

    lane = VtLane(fleet=fleet, sender=sender or FakeSender(), clock=clock_now(), gas=FakeGas(), pool=pool,
                  window_blocks=65, basefee_mult=4.0, replace_bump=1.2, reserve_pct=5.0, nonce_poll_blocks=10,
                  journal=journal, mode=mode, paused=paused, **floors)
    return lane, pool, fleet, w, j


def plan(**kw):
    base = dict(key="t1", role="s1", to="0x" + "22" * 20, data=b"\x01", gas_limit=300_000, tip_wei=100 * GWEI,
                preds=lambda ub: [])
    base.update(kw)
    return Plan(**base)


def decode(raw):
    return Account.recover_transaction(raw)


async def test_place_roll_land():
    done = []
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan(on_done=lambda o, r: done.append((o, r))))
    assert st is not None and st.nonce == 7 and w.leased_by == "t1"
    mf1 = st.max_fee
    raw, preds = lane.sender.sent[0]
    assert upper_bound(preds) == st.ub and decode(raw) == w.address
    ub1 = st.ub
    # голова до ub: опрос latest не чаще nonce_poll_blocks
    await lane.tick(ub1 - 1)
    # голова за ub, счётчик на ub не вырос → истекла → перекат тем же nonce
    pool.at[ub1] = 7
    await lane.tick(ub1 + 1)
    assert len(lane.sender.sent) == 2 and st.rolls == 1 and st.nonce == 7
    # G12: base не сдвинулся — перекат всё равно новым хешем (секвенсер не должен узнать прежнюю tx)
    assert len(set(st.hashes)) == 2 and st.max_fee == mf1 + 1
    assert Account.recover_transaction(lane.sender.sent[1][0]) == w.address
    assert lane.stats["rolled"] == 1 and [r["k"] for r in j][:2] == ["vt_place", "vt_roll"]
    # вторая легла: счётчик на ub2 = 8, квитанция по второму хешу
    st.ub = ub2 = ub1 + 70
    pool.at[ub2] = 8
    pool.receipts[st.hashes[-1]] = receipt(st.hashes[-1], ub2 - 3)
    await lane.tick(ub2 + 1)
    assert "t1" not in lane.standing and w.leased_by == ""
    assert done and done[0][0] == "landed" and done[0][1]["block"] == ub2 - 3 and done[0][1]["rolls"] == 1
    assert done[0][1]["cost_wei"] == 21000 * 2 * GWEI + 10**9


async def test_rpc_failure_is_not_a_verdict():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    await lane.tick(st.ub + 5)                 # узел не видел ub → FAIL → ничего не решаем
    assert "t1" in lane.standing and len(lane.sender.sent) == 1


async def test_receipt_lag_is_not_foreign_nonce():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    pool.at[st.ub] = 8                         # счётчик вырос, квитанции у узла ещё нет
    await lane.tick(st.ub + 1)
    assert not w.paused and "t1" in lane.standing and st.landed_seen == st.ub + 1
    pool.receipts[st.hashes[0]] = receipt(st.hashes[0], st.ub - 1)
    await lane.tick(st.ub + 3)
    assert lane.stats["landed"] == 1 and not w.paused and "t1" not in lane.standing


async def test_foreign_nonce_pauses_wallet_after_grace():
    done = []
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan(on_done=lambda o, r: done.append(o)))
    pool.at[st.ub] = 8                         # счётчик вырос, а своих квитанций нет и через 5 с
    await lane.tick(st.ub + 1)
    await lane.tick(st.ub + 10)
    assert not w.paused
    await lane.tick(st.ub + 1 + 25)
    assert w.paused and lane.stats["foreign_nonce"] == 1 and "t1" not in lane.standing and done == ["foreign"]


async def test_roll_send_failure_retries_next_head():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    pool.at[st.ub] = 7
    lane.sender.fail_kind = "net"              # секвенсер и запасные молчат на перекате
    await lane.tick(st.ub + 1)
    assert "t1" in lane.standing and w.leased_by == "t1" and st.rolls == 1
    lane.sender.fail_kind = None
    await lane.tick(st.ub + 2)
    assert st.rolls == 2 and lane.stats["rolled"] == 1 and st.ub > st.placed_block


async def test_no_base_fee_no_placement():
    lane, pool, fleet, w, j = make()
    lane.gas.base_wei = 0
    assert await lane.submit(plan()) is None and not lane.sender.sent and w.leased_by == ""


async def test_landed_detected_by_poll_before_ub():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    pool.latest = 8
    pool.receipts[st.hashes[0]] = receipt(st.hashes[0], st.placed_block + 2)
    await lane.tick(st.placed_block + 10)
    assert lane.stats["landed"] == 1 and "t1" not in lane.standing


async def test_no_funds_releases_wallet():
    lane, pool, fleet, w, j = make()
    w.balance = 10**14                         # 0.0001 ETH: 300k × 100 gwei не помещается
    assert await lane.submit(plan()) is None
    assert w.leased_by == "" and lane.stats["no_funds"] == 1 and not lane.sender.sent


async def test_replace_bumps_tip_and_max_fee():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    tip0, fee0 = st.tip, st.max_fee
    assert await lane.replace("t1", tip_wei=tip0)          # просили тот же tip — всё равно ×1.2
    assert st.tip > tip0 * 1.2 - 1 and st.max_fee > fee0 * 1.2 - 1 and st.nonce == 7
    assert lane.stats["replaced"] == 1 and lane.stats["placed"] == 1


async def test_drop_stops_rolling():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    lane.drop("t1", "цель взяли")
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 1)
    assert len(lane.sender.sent) == 1 and "t1" not in lane.standing and w.leased_by == ""


async def test_pause_blocks_new_placements():
    lane, pool, fleet, w, j = make(paused=lambda: "файл data/STOP")
    assert await lane.submit(plan()) is None and not lane.sender.sent


async def test_shadow_never_sends():
    lane, pool, fleet, w, j = make(mode="shadow")
    st = await lane.submit(plan())
    assert st is not None and not lane.sender.sent and j[0]["res"] == "shadow"


async def test_send_error_releases():
    lane, pool, fleet, w, j = make(sender=FakeSender("err:window"))
    assert await lane.submit(plan()) is None and w.leased_by == "" and lane.stats["send_err"] == 1


async def test_one_target_one_wallet():
    lane, pool, fleet, w, j = make()
    assert await lane.submit(plan()) is not None
    assert await lane.submit(plan(key="t2")) is None and lane.stats["no_wallet"] == 1


async def test_permanent_roll_error_gives_up():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    pool.at[st.ub] = 7
    lane.sender.fail_kind = "err:other"
    for k in range(1, 8):
        await lane.tick(st.ub + k)
    assert "t1" not in lane.standing and w.leased_by == "" and st.fail_streak == 5


# ── G10: полы tip и maxFee ────────────────────────────────────────────────────────────────────────────────────────
async def test_tip_below_floor_refused():
    lane, pool, fleet, w, j = make(tip_floor_wei=10 * GWEI)
    assert await lane.submit(plan(tip_wei=2 * GWEI)) is None       # не встанет (R0) — и молча не поднимаем
    assert not lane.sender.sent and w.leased_by == "" and any(r.get("why") == "tip ниже пола" for r in j)


async def test_tip_above_floor_untouched():
    lane, pool, fleet, w, j = make(tip_floor_wei=10 * GWEI)
    st = await lane.submit(plan(tip_wei=50 * GWEI))
    assert st.tip == 50 * GWEI and not any(r["k"] == "vt_tip_floor" for r in j)


async def test_probe_plan_bypasses_tip_floor():
    lane, pool, fleet, w, j = make(tip_floor_wei=10 * GWEI)
    st = await lane.submit(plan(tip_wei=2 * GWEI, tip_floor=False))
    assert st.tip == 2 * GWEI


async def test_live_tip_floor_only_raises_param():
    live = {"v": None}
    lane, pool, fleet, w, j = make(tip_floor_wei=10 * GWEI, live_tip_floor=lambda: live["v"])
    assert lane.tip_floor() == 10 * GWEI                     # замера нет — параметр
    live["v"] = 3 * GWEI                                     # старый низкий замер не опускает пол (ревью 15.12)
    assert lane.tip_floor() == 10 * GWEI
    live["v"] = 15 * GWEI
    assert lane.tip_floor() == 15 * GWEI
    assert await lane.submit(plan(tip_wei=12 * GWEI)) is None


async def test_max_fee_floor():
    lane, pool, fleet, w, j = make(max_fee_floor_wei=1_300_000_000)
    st = await lane.submit(plan(tip_wei=10**8))              # base 0.01 × 4 + 0.1 gwei = 0.14 < 1.3
    assert st.max_fee >= 1_300_000_000
    tx = Account.recover_transaction(lane.sender.sent[0][0])
    assert tx == w.address


async def test_replace_keeps_floor_flag():
    lane, pool, fleet, w, j = make(tip_floor_wei=10 * GWEI)
    st = await lane.submit(plan(tip_wei=2 * GWEI, tip_floor=False))
    assert await lane.replace("t1", tip_wei=2 * GWEI)
    assert st.plan.tip_floor is False and st.tip >= int(2 * GWEI * 1.2)


async def test_max_fee_floor_with_g12_roll():
    lane, pool, fleet, w, j = make(max_fee_floor_wei=1_300_000_000)
    st = await lane.submit(plan(tip_wei=10**8))
    fee1 = st.max_fee
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 1)                               # пол доминирует, перекат всё равно новым хешем
    assert st.rolls == 1 and st.max_fee == fee1 + 1 and len(set(st.hashes)) == 2


async def test_net_on_replace_keeps_highest_ub_and_fee():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    ub0, fee0 = st.ub, st.max_fee
    lane.clock.block_at_ms = lambda ms, _b=ub0 - 65 + 20: _b      # замена через 20 блоков: новый ub дальше
    lane.sender.fail_kind = "net"
    assert not await lane.replace("t1", tip_wei=st.tip)
    assert st.ub == ub0 + 20 and st.max_fee > fee0 and len(st.hashes) == 2


# ── G11: постановка заранее на answer(R+1), перестановка на новый раунд ──────────────────────────────────────────────
import asyncio  # noqa: E402

from exec.vt_lane import KEEP  # noqa: E402

AGG = "0x" + "ab" * 20


async def _settle(lane):
    while lane._tasks:
        await asyncio.gather(*list(lane._tasks))


def round_plan(decide, **kw):
    calls = []

    def on_round(rid, ans):
        calls.append((rid, ans))
        return decide(rid, ans)
    return plan(round=(AGG, 101), on_round=on_round, preds=lambda ub: [{"r": 101}], **kw), calls


async def test_rearm_next_round_bumps_tip_once_per_window():
    lane, pool, fleet, w, j = make()
    p, calls = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]))
    st = await lane.submit(p)
    tip0, fee0 = st.tip, st.max_fee
    lane.on_round(AGG.upper().replace("0X", "0x"), 101, 5)      # регистр адреса не важен
    await _settle(lane)
    assert calls == [(101, 5)] and len(lane.sender.sent) == 2 and st.nonce == 7
    assert st.plan.round == (AGG, 102) and st.plan.preds(0) == [{"r": 102}]
    assert st.tip == int(tip0 * 1.2) + 1 and st.max_fee >= int(fee0 * 1.2) + 1 and lane.stats["rearmed"] == 1
    assert st.plan.tip_wei == tip0                               # база плана не тронута
    # окно истекло → перекат с базовым tip (надбавка не копится между окнами)
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 1)
    assert st.rolls == 1 and st.tip == tip0


async def test_round_keep_and_ignore():
    lane, pool, fleet, w, j = make()
    p, calls = round_plan(lambda rid, ans: KEEP)
    st = await lane.submit(p)
    lane.on_round(AGG, 100, 1)                                   # раунд раньше нашего — не наш
    lane.on_round("0x" + "cd" * 20, 101, 1)                      # другой агрегатор
    await _settle(lane)
    assert calls == [] and len(lane.sender.sent) == 1
    lane.on_round(AGG, 101, 1)                                   # пересёк порог — ждём разлока
    await _settle(lane)
    assert calls == [(101, 1)] and len(lane.sender.sent) == 1 and not st.dropped


async def test_round_drop():
    lane, pool, fleet, w, j = make()
    p, _ = round_plan(lambda rid, ans: None)
    st = await lane.submit(p)
    lane.on_round(AGG, 102, 1)                                   # пропустили лог 101 — решаем по 102; стратегия сняла
    await _settle(lane)
    assert st.dropped and len(lane.sender.sent) == 1
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 1)                                   # истекла — не перекатываем, кошелёк свободен
    assert "t1" not in lane.standing and w.leased_by == ""


async def test_round_callback_error_keeps_plan():
    lane, pool, fleet, w, j = make()

    def boom(rid, ans):
        raise ValueError("x")
    p, _ = round_plan(boom)
    st = await lane.submit(p)
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert not st.dropped and st.plan.round == (AGG, 101) and any(r["k"] == "vt_round_error" for r in j)


async def test_rearm_send_failure_restores_plan():
    lane, pool, fleet, w, j = make()
    p, _ = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]))
    st = await lane.submit(p)
    lane.sender.fail_kind = "err:nonce_low"                      # наша уже легла — замена не встаёт
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert st.plan.round == (AGG, 101) and lane.stats["rearmed"] == 0


async def test_rearm_respects_pause():
    why = {"v": ""}
    lane, pool, fleet, w, j = make(paused=lambda: why["v"])
    p, _ = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]))
    st = await lane.submit(p)
    why["v"] = "STOP"
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert len(lane.sender.sent) == 1 and st.plan.round == (AGG, 101)


async def test_rearm_bad_strategy_answer_and_preds_error_keep_plan():
    lane, pool, fleet, w, j = make()
    p, _ = round_plan(lambda rid, ans: [{"r": 1}])            # не callable
    st = await lane.submit(p)
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert st.plan.round == (AGG, 101) and any(r["k"] == "vt_round_error" for r in j)

    def bad_preds(ub):
        raise RuntimeError("preds")
    st.plan = __import__("dataclasses").replace(st.plan, on_round=lambda rid, ans: bad_preds)
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert st.plan.round == (AGG, 101) and st.plan.preds(0) == [{"r": 101}]
    assert sum(r["k"] == "vt_round_error" for r in j) == 2 and len(lane.sender.sent) == 1


async def test_rearm_after_window_only_updates_plan():
    lane, pool, fleet, w, j = make()
    p, _ = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]))
    st = await lane.submit(p)
    tip0 = st.tip
    lane.clock.block_at_ms = lambda ms, _b=st.ub + 2: _b      # окно прошло, тика ещё не было
    lane.on_round(AGG, 101, 1)
    await _settle(lane)
    assert len(lane.sender.sent) == 1 and st.plan.round == (AGG, 102)
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 3)                                 # перекат ставит новый план с базовым tip
    assert st.rolls == 1 and st.tip == tip0 and lane.sender.sent[-1][1] != []


async def test_reverted_landing_raises_vt_revert():
    """17.12: посадка со статусом 0 (газ по ставке заплачен) — событие vt_revert (тревога в TG); oog — газ у лимита."""
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    pool.latest = 8
    lim = st.plan.gas_limit
    pool.receipts[st.hashes[0]] = receipt(st.hashes[0], st.placed_block + 2, status=0, gas=lim)
    await lane.tick(st.placed_block + 10)
    rev = [r for r in j if r["k"] == "vt_revert"]
    assert lane.stats["landed"] == 1 and len(rev) == 1 and rev[0]["oog"] is True and rev[0]["limit"] == lim
    lane2, pool2, _f, _w, j2 = make()
    st2 = await lane2.submit(plan())
    pool2.latest = 8
    pool2.receipts[st2.hashes[0]] = receipt(st2.hashes[0], st2.placed_block + 2)
    await lane2.tick(st2.placed_block + 10)
    assert not [r for r in j2 if r["k"] == "vt_revert"]                     # удачная посадка — без тревоги



async def test_replace_fits_at_balance_ceiling():
    """Ревью 17.12: ставка в потолке баланса (`max_tip_wei`) и баланс ровно `need_balance` — замена тем же nonce
    (tip ×1.2 + 1, maxFee ×1.2 + 1, после перекатов) проходит проверку баланса настоящим путём `replace`."""
    from chain.gas import max_tip_wei, need_balance
    for bal, lim in ((14 * 10 ** 17, 1_300_000), (15 * 10 ** 16, 700_000)):
        lane, pool, fleet, w, j = make()
        base, l1 = lane.gas.base_wei, lane.gas._l1
        tip = max_tip_wei(bal, lim, base, 4.0, l1, 5.0, 1.2)
        w.balance = need_balance(lim, tip, base, 4.0, l1, 5.0, 1.2)
        assert w.balance <= bal
        st = await lane.submit(plan(gas_limit=lim, tip_wei=tip))
        assert st is not None
        st.rolls = 3                                                    # maxFee несёт номер переката (G12)
        assert await lane.replace("t1") is True, [r for r in j if r["k"] == "vt_no_funds"]


# ── 17.12: повтор симуляции (слой 1) и отмена заменой ─────────────────────────────────────────────
def _checker(answers):
    calls = []

    async def check(preds, frm, tip):
        calls.append((preds, frm, tip))
        return answers.pop(0) if answers else True
    return check, calls


async def test_cancel_replaces_with_false_condition_same_nonce():
    from exec.vt_lane import CANCEL_ADDR, CANCEL_SLOT
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    tip0, fee0, ub0 = st.tip, st.max_fee, st.ub
    assert await lane.cancel("t1", "тест")
    raw, preds = lane.sender.sent[1]
    assert decode(raw) == w.address and st.dropped and lane.stats["cancelled"] == 1
    sp = [p["params"] for p in preds if p["type"] == "storage"]
    assert sp == [{"address": CANCEL_ADDR, "slot": "0x" + CANCEL_SLOT.to_bytes(32, "big").hex(), "op": "=",
                   "value": "0x1"}]
    assert upper_bound(preds) == ub0 and st.tip == int(tip0 * 1.2) + 1 and st.max_fee >= int(fee0 * 1.2) + 1
    assert j[-1]["k"] == "vt_cancel" and j[-1]["ok"]
    pool.at[ub0] = 7                                            # не легла ни одна — кошелёк свободен после ub, переката нет
    await lane.tick(ub0 + 1)
    assert "t1" not in lane.standing and len(lane.sender.sent) == 2 and w.leased_by == ""


async def test_roll_check_fail_does_not_roll():
    lane, pool, fleet, w, j = make()
    check, calls = _checker([False])
    st = await lane.submit(plan(check=check))
    pool.at[st.ub] = 7
    await lane.tick(st.ub + 1)
    assert calls and calls[0][1] == w.address and len(lane.sender.sent) == 1 and "t1" not in lane.standing
    assert lane.stats["check_fail"] == 1 and j[-1]["k"] == "vt_expired" and j[-1]["why"] == "симуляция"


async def test_rearm_check_fail_cancels_old_tx():
    lane, pool, fleet, w, j = make()
    check, calls = _checker([False])
    p, _calls = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]), check=check)
    st = await lane.submit(p)
    tip0 = st.tip
    lane.on_round(AGG, 101, 5)
    await _settle(lane)
    assert calls[0][0] == [{"r": 102}] and calls[0][2] == int(tip0 * 1.2) + 1
    assert st.dropped and lane.stats["cancelled"] == 1 and st.plan.round == (AGG, 101)
    assert [r["k"] for r in j if r["k"].startswith("vt_")][-1] == "vt_cancel"


async def test_rearm_check_ok_replaces():
    lane, pool, fleet, w, j = make()
    check, calls = _checker([True])
    p, _calls = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]), check=check)
    st = await lane.submit(p)
    lane.on_round(AGG, 101, 5)
    await _settle(lane)
    assert calls and lane.stats["rearmed"] == 1 and st.plan.round == (AGG, 102) and not st.dropped


async def test_preempt_swaps_plan_same_nonce_and_evicts_old():
    lane, pool, fleet, w, j = make()
    out = []
    st = await lane.submit(plan(on_done=lambda o, r: out.append(o)))
    tip0 = st.tip
    new = plan(key="t2", tip_wei=50 * GWEI, max_tip=10 ** 12)
    assert await lane.preempt("t1", new)
    assert "t1" not in lane.standing and lane.standing["t2"] is st and st.nonce == 7 and w.leased_by == "t2"
    assert st.tip == int(tip0 * 1.2) + 1 and out == ["evicted"] and j[-1]["k"] == "vt_preempt"
    assert not await lane.preempt("t2", plan(key="t3", tip_wei=1, max_tip=2))      # выше потолка ставки — нет


async def test_preempt_send_failure_restores_old_plan():
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    lane.sender.fail_kind = "err:underpriced"
    assert not await lane.preempt("t1", plan(key="t2", max_tip=10 ** 12))
    assert lane.standing["t1"] is st and "t2" not in lane.standing and w.leased_by == "t1" and st.plan.key == "t1"


async def test_preempted_old_tx_lands_receipt_goes_to_old_plan():
    """Ревью п.5: квитанция вытесненной tx (села раньше замены) — старому плану, нынешний — в очередь («evicted»)."""
    lane, pool, fleet, w, j = make()
    out, reverts = [], []
    lane.on_revert = lambda p, rec: reverts.append(p.key)
    st = await lane.submit(plan(on_done=lambda o, r: out.append(("t1", o))))
    h_old = st.hashes[0]
    assert await lane.preempt("t1", plan(key="t2", max_tip=10 ** 12, on_done=lambda o, r: out.append(("t2", o))))
    pool.at[st.ub] = 8
    pool.receipts[h_old] = receipt(h_old, st.ub - 1, status=0, gas=200_000)
    await lane.tick(st.ub + 1)
    assert reverts == ["t1"] and ("t1", "landed") in out and ("t2", "evicted") in out


async def test_cancel_only_the_checked_tx():
    """Ревью п.6: пока шла проверка, встала замена (другой план / ставка) — отмена по старой проверке не идёт."""
    lane, pool, fleet, w, j = make()
    st = await lane.submit(plan())
    p0, tip0 = st.plan, st.tip
    assert not await lane.cancel("t1", "тест", plan=p0, tip=tip0 + 1)
    assert not st.dropped and len(lane.sender.sent) == 1
    assert await lane.cancel("t1", "тест", plan=p0, tip=tip0) and st.dropped


async def test_check_node_error_is_not_a_verdict():
    """Ревью п.4: проверка не состоялась (узел) — None: перекат ждёт следующей головы, замена не отменяет прежнюю tx."""
    lane, pool, fleet, w, j = make()
    check, calls = _checker([None, True])
    st = await lane.submit(plan(check=check))
    pool.at[st.ub] = 7
    ub0 = st.ub
    await lane.tick(ub0 + 1)
    assert "t1" in lane.standing and len(lane.sender.sent) == 1 and lane.stats["check_fail"] == 0
    await lane.tick(ub0 + 2)
    assert len(lane.sender.sent) == 2 and st.rolls == 1 and st.fail_streak == 0   # вторая проверка прошла — перекат
    lane2, pool2, fleet2, w2, j2 = make()
    check2, _c = _checker([None])
    p, _calls = round_plan(lambda rid, ans: (lambda ub: [{"r": rid + 1}]), check=check2)
    st2 = await lane2.submit(p)
    lane2.on_round(AGG, 101, 5)
    await _settle(lane2)
    assert not st2.dropped and lane2.stats["cancelled"] == 0 and len(lane2.sender.sent) == 1
