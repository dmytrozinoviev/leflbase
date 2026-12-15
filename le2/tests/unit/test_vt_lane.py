"""Исполнитель стоящих validity tx: постановка → перекат → посадка / чужой nonce / нет денег / замена / пауза."""
from eth_account import Account

from exec.validity import upper_bound
from exec.vt_lane import Plan, VtLane
from exec.wallet_fleet import WalletFleet
from tests.unit.fakes import KEY, FakeGas, FakePool, FakeSender, clock_now, receipt

GWEI = 10**9


def make(sender=None, mode="live", paused=lambda: ""):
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
                  journal=journal, mode=mode, paused=paused)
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
