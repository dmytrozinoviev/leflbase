"""M1 «Morpho за разлоком» на моках: цели раунда → кусок после брони Atlas → класс и ставка (SS3) → условия раунда,
страж и ворота → Lite V3; заранее на answer(R+1); новый раунд (G11); перекат и повтор после посадки."""
import math

from dex.gates import GateParams
from dex.router import Params as RouterParams
from exec.bid import BidClass
from exec.vt_lane import KEEP
from oracle import aggregators as A
from oracle.aggregators import Feed, Feeds, Round
from protocols.morpho import math as M
from protocols.morpho.encode import SEL_LITE3, position_slot
from strategies.morpho_unlock import Env, M1Params, MorphoUnlock, price_move, threshold
from tests.unit.test_morpho_book import ALICE, BOB, COLL, LOAN, MID, MORPHO, PROXY, make, shares_for
from tests.unit.test_router import pool, pools

AGG, LITE, P1 = "0x" + "ab" * 20, "0x" + "11" * 20, "0x" + "b1" * 20
R = 500
A0 = 60_000 * 10 ** 8                                  # ответ фида на блоке цены (= $60k, PRICE книги)
TICK = round(math.log(600) / math.log(1.0001))          # пул cbBTC/USDC: 600 USDC-raw за сат = $60k
CLS = {"b0": BidClass(0.6, 860.0), "tail": BidClass(0.6, 180.0)}
WEI_PER_USDC_RAW = 1e18 / 3000 / 1e6                    # ETH $3000
SLOT_HOT = A.LAYOUTS["dual"][0]


def pv(pr):
    q = pr["params"]
    return q["address"], int(q["slot"], 16), q["op"], int(q["value"], 16), int(q.get("mask", "0x0"), 16)


def env(**kw):
    e = dict(head=1000, ts=0, base_wei=10 ** 7, tip_floor_wei=10 * 10 ** 9, balance_wei=10 ** 18, l1_fee_wei=10 ** 12,
             free=4, bump=1.2, mult=4.0, reserve_pct=5.0)
    e.update(kw)
    return Env(**e)


async def setup(liq=10 ** 12, p=None, pos=None, fround=R - 1, tick=TICK):
    _c, b = await make(pos or {ALICE: (shares_for(50_000), 10 ** 8), BOB: (shares_for(30_000), 10 ** 8)})
    fs = Feeds(None, "0x")
    f = Feed(proxy=PROXY, agg=AGG, kind="dual", answer=A0, round=fround, layout_ok=True)
    fs.by_proxy[PROXY], fs.by_agg[AGG] = f, [f]
    ps = pools(pool(P1, COLL, LOAN, liq, tick=tick, lo=tick - 4000, hi=tick + 4000))
    s = MorphoUnlock(b, fs, ps, lite=LITE, p=p or M1Params(), gate=GateParams(),
                     router=RouterParams(mids=(), max_age_s=1e9), classes=CLS, wei_per=lambda t: WEI_PER_USDC_RAW)
    return b, f, s


def rnd(answer, rid=R, block=900):
    return Round(AGG, rid, answer, 0, block, "0x" + "cc" * 32, 3)


async def test_transmit_plan_b0_preds_and_calldata():
    b, f, s = await setup()
    plans = s.on_transmit(rnd(58_000 * 10 ** 8), env())
    assert [p.meta["borrower"] for p in plans] == [ALICE]                    # Bob здоров и при $58k
    p = plans[0]
    assert p.to == LITE and p.data[:4] == SEL_LITE3 and p.role == "m1" and p.key.endswith(ALICE)
    assert p.meta["klass"] == "b0" and p.meta["x"] >= p.meta["a_move"] + 0.04 and 0 < p.meta["a_move"] < 0.01
    assert 180 * 10 ** 9 < p.tip_wei <= 860 * 10 ** 9                         # b0: ворота держат ставку ниже потолка
    assert p.max_tip == int(p.tip_wei * 1.2) + 1                              # замена дороже — ядро не ставит
    assert p.round == (AGG, R + 1) and p.on_round is not None
    pr = p.preds(1065)
    unlock, latest, guard, coll, cmin, gate = (pv(x) for x in pr)
    assert unlock == (AGG, SLOT_HOT, ">=", R << A.SECONDARY_BIT, A.U32 << A.SECONDARY_BIT)
    assert latest == (AGG, SLOT_HOT, "<=", R << A.ROUND_BIT, A.U32 << A.ROUND_BIT)    # привязка к раунду
    assert guard[:3] == (MORPHO, position_slot(MID, ALICE), ">=") and guard[3] == shares_for(50_000) * 1
    assert coll == (MORPHO, position_slot(MID, ALICE), "<=", 10 ** 8 << 128, ((1 << 128) - 1) << 128)  # залог не рос
    assert cmin == (MORPHO, position_slot(MID, ALICE), ">=", p.meta["seized"] << 128, ((1 << 128) - 1) << 128)
    assert gate[0] == P1 and gate[2] == ">="                                  # продаём token0 — √P не ниже порога
    q = M.quote(10 ** 8, shares_for(50_000), b.markets[MID].tba, b.markets[MID].tbs, 58_000 * 10 ** 34,
                b.markets[MID].lltv)
    # вся позиция → seizedAssets от ядра = полное изъятие × (1 − 0.2%) (16.12: всегда «по залогу», не «по долям»)
    assert p.meta["part"] == 1.0 and p.meta["seized"] == q["seized"] * (10 ** 18 - 2 * 10 ** 15) // 10 ** 18
    assert int.from_bytes(p.data[4 + 6 * 32:4 + 7 * 32], "big") == p.meta["seized"]
    assert p.gas_limit == int(p.meta["gas_exp"] * 1.35) and s.stats["b0"] == 1


async def test_shallow_pool_after_atlas_is_tail():
    # мелкий пул: продажа Atlas (consume 0.9) съедает допуск — сверх неё запаса min_move нет даже на полу → хвост
    _b, _f, s = await setup(liq=2 * 10 ** 11, p=M1Params(consume=0.9))
    plans = s.on_transmit(rnd(58_000 * 10 ** 8), env())
    assert len(plans) == 1 and plans[0].meta["klass"] == "tail"
    assert plans[0].meta["a_move"] + 0.04 > plans[0].meta["x"] >= 0.04 and plans[0].tip_wei <= 180 * 10 ** 9
    _b, _f, s = await setup(liq=10 ** 11, p=M1Params(consume=0.9))
    t = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert t.meta["klass"] == "tail" and t.meta["part"] > 0.9               # хвост размерен без брони Atlas


async def test_consume_by_collateral_overrides_default():
    # доля по залогу (решение 16.12) берётся вместо общей: 0.9 по адресу залога (регистр не важен) → хвост, как выше;
    # доля 0 по залогу снимает бронь при общей 0.9 → b0; validator приводит ключи к нижнему регистру
    _b, _f, s = await setup(liq=2 * 10 ** 11, p=M1Params(consume=0.0, consume_by={COLL.upper().replace("0X", "0x"): 0.9}))
    t = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert t.meta["klass"] == "tail" and t.meta["a_move"] > 0
    _b, _f, s = await setup(liq=2 * 10 ** 11, p=M1Params(consume=0.9, consume_by={COLL: 0.0}))
    t = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert t.meta["klass"] == "b0" and t.meta["a_move"] == 0.0
    assert "pools" in t.meta and t.meta["pools"] == [P1]                  # пулы ног — для калибровки газа (G18)


async def test_no_plan_when_pool_does_not_pay():
    # пул на $55k: продажа залога не покрывает долг → ни маршрута, ни ставки
    tick = round(math.log(550) / math.log(1.0001))
    _b, _f, s = await setup(tick=tick)
    assert s.on_transmit(rnd(58_000 * 10 ** 8), env()) == []
    assert s.why


async def test_limits_free_busy_lite_price():
    _b, _f, s = await setup()
    r = rnd(34_000 * 10 ** 8)                                               # обе цели (Bob — при < $34.9k)
    assert len(s.on_transmit(r, env())) == 2
    one = s.on_transmit(r, env(free=1))
    assert len(one) == 1 and one[0].meta["borrower"] == ALICE                # по убыванию маржи: у Alice долг больше
    assert [p.meta["borrower"] for p in s.on_transmit(r, env(busy={one[0].key}))] == [BOB]
    assert s.on_transmit(r, env(free=0)) == []
    s.lite = ""
    assert s.on_transmit(r, env()) == []
    s.lite, s.wei_per = LITE, lambda t: None
    assert s.on_transmit(r, env()) == [] and s.why.get("нет цены токена займа")


async def test_floor_and_balance_stop_plan():
    _b, _f, s = await setup()
    r = rnd(58_000 * 10 ** 8)
    assert s.on_transmit(r, env(tip_floor_wei=10 ** 15)) == []               # пол выше любой ставки
    low = s.on_transmit(r, env(balance_wei=10 ** 14))                        # баланс режет ставку ниже пола
    assert low == []


async def test_keep_window_and_guard():
    b, _f, s = await setup()
    p = s.on_transmit(rnd(58_000 * 10 ** 8, block=900), env())[0]
    assert p.keep(900 + 150) and not p.keep(900 + 151)                      # хвост ≤ 150 блоков от раунда
    b.pos[(MID, ALICE)].shares //= 2                                         # цель взяли частью — нашего куска нет
    assert not p.keep(950)


async def test_on_round_transmit_plan():
    _b, _f, s = await setup(p=M1Params(adv_band=0.05))
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    th = p.meta["th"]
    assert th < 58_200 * 10 ** 8                                             # граница Alice ≈ $58.14k
    new = p.on_round(R + 1, 57_000 * 10 ** 8)                                # ликвидируема и под R+1 → условия на R+1
    pr = [pv(x) for x in new(0)]
    assert pr[0][2:4] == (">", 0) and pr[1][2:4] == ("<", th)                # answer(R+1) записан и ниже порога
    assert pr[2][3] == (R + 1) << A.SECONDARY_BIT and pr[3][3] == (R + 1) << A.ROUND_BIT
    assert pr[0][1] == A.tx_slot(R + 1, 17)
    s2 = await setup(p=M1Params(adv_band=0.05))
    p2 = s2[2].on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    near = p2.on_round(R + 1, 59_000 * 10 ** 8)                              # цена вернулась, но в полосе → заранее R+2
    assert [pv(x)[3] for x in near(0)][2] == (R + 2) << A.SECONDARY_BIT
    _b, _f, s3 = await setup(p=M1Params(adv_band=0.01))
    far = s3.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert far.on_round(R + 1, 62_000 * 10 ** 8) is None                     # ушла из полосы → снять


async def test_advance_on_answer_next_round():
    # Alice: граница ≈ $58.14k при цене $60k — до неё 3.1%: в полосе 5%, но не в 2%
    _b, f, s = await setup(p=M1Params(adv_band=0.05, adv_min_eth=0.0))
    plans = s.advance(AGG, env())
    assert [p.meta["borrower"] for p in plans] == [ALICE] and plans[0].meta["mode"] == "advance"
    p = plans[0]
    assert p.round == (AGG, R) and p.meta["round"] == R                      # f.round = R−1 → стоим на R
    th = p.meta["th"]
    assert th == math.floor(A0 * (M.liq_price(10 ** 8, shares_for(50_000), _b.markets[MID].tba, _b.markets[MID].tbs,
                                               _b.markets[MID].lltv) * 0.999) / _b.markets[MID].price)
    pr = [pv(x) for x in p.preds(0)]
    assert pr[1][2:4] == ("<", th) and pr[2][3] == R << A.SECONDARY_BIT and pr[3][3] == R << A.ROUND_BIT
    assert p.on_round(R, th - 1) == KEEP                                     # пересёк порог на раунде плана
    again = p.on_round(R + 1, th - 1)                                        # пересёк на следующем → условия на него
    assert [pv(x)[3] for x in again(0)][2] == (R + 1) << A.SECONDARY_BIT
    assert s.advance(AGG, env()) and (await setup(p=M1Params()))[2].advance(AGG, env()) == []   # 2% — вне полосы
    _b2, _f2, s2 = await setup(p=M1Params(adv_band=0.05, adv_min_eth=100.0))
    assert s2.advance(AGG, env()) == [] and s2.why.get("заранее: маржа не окупает замены")
    _b3, _f3, s3 = await setup(p=M1Params(adv_band=0.05), fround=0)
    assert s3.advance(AGG, env()) == []                                      # раунд не видели (рестарт) — не гадаем


async def test_again_after_landing():
    _b, _f, s = await setup()
    p = s.on_transmit(rnd(58_000 * 10 ** 8, block=900), env())[0]
    p.on_done("expired", {})
    assert s.again(env()) == []
    p.on_done("landed", {"status": 0})                                       # откат (GL) — тот же план снова не ставим
    assert not s.again_q
    p.on_done("landed", {"status": 1})
    assert len(s.again(env(head=1000))) == 1 and not s.again_q
    p.on_done("landed", {"status": 1})
    assert s.again(env(head=1000, free=0)) == [] and s.wait_q and not s.again_q   # полос нет — ждёт полосу (M1-2)
    s.again_q.update(s.wait_q)
    s.wait_q.clear()
    assert s.again(env(head=900 + 151)) == [] and not s.again_q              # окно раунда прошло


def test_threshold_sign_and_tip_search_and_helpers():
    class Mk:
        feeds, feed_ans, price = ((PROXY, -1),), {PROXY: 10 ** 8}, 2 * 10 ** 36
    th, sign = threshold(Mk, Feed(proxy=PROXY), 10 ** 36)
    assert sign == 1 and th == math.ceil(10 ** 8 * 2 / 0.999)                # цена ∝ 1/answer: answer должен вырасти
    Mk.feeds = ((PROXY, 1), (PROXY, 1))
    assert threshold(Mk, Feed(proxy=PROXY), 10 ** 36) is None                # фид дважды — не размеряем
    tol = lambda tip: 0.1 - tip / 1e4                                         # noqa: E731 — допуск падает со ставкой
    tip, x = MorphoUnlock._tip_for(tol, 1, 1000, 0.04)
    assert x >= 0.04 and tol(tip + 2) < 0.04 + 1e-9 and tip <= 600
    assert MorphoUnlock._tip_for(tol, 1, 300, 0.04) == (300, tol(300))       # потолок держит — берём его
    assert MorphoUnlock._tip_for(tol, 900, 1000, 0.04) is None
    assert abs(price_move(1.0, math.sqrt(0.97)) - 0.03) < 1e-12 and abs(price_move(1.0, 1 / math.sqrt(0.97)) - 0.03) < 1e-12


def test_latest_le_predicate():
    pr = A.latest_le_predicate(AGG, 7)
    assert pv(pr) == (AGG, 0xD, "<=", 7 << 48, A.U32 << 48)


async def test_plan_runs_in_vt_lane_and_rearms_on_next_round():
    """План M1 исполняет общее ядро: постановка с условиями раунда + block ≤ ub; новый transmit → замена тем же nonce
    на условия нового раунда (×1.2), цель вышла из полосы → снята."""
    from tests.unit.test_vt_lane import _settle, make as make_lane
    lane, _pool, fleet, w, _j = make_lane()
    w.role = "m1"
    _b, _f, s = await setup(p=M1Params(adv_band=0.05))
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env(tip_floor_wei=lane.tip_floor()))[0]
    st = await lane.submit(p)
    assert st is not None and len(lane.sender.sent) == 1
    sent = lane.sender.sent[0][1]
    assert sent[:-1] == p.preds(st.ub) and sent[-1]["type"] == "block_number"        # ядро добавило block ≤ ub
    tip0 = st.tip
    lane.on_round(AGG, R + 1, 57_000 * 10 ** 8)
    await _settle(lane)
    assert len(lane.sender.sent) == 2 and st.nonce == 7 and st.tip > tip0
    new = [pv(x) for x in lane.sender.sent[1][1][:4]]
    assert new[2][3] == (R + 1) << A.SECONDARY_BIT and st.plan.round == (AGG, R + 2)
    lane.on_round(AGG, R + 2, 70_000 * 10 ** 8)                                  # ушла из полосы → снять
    await _settle(lane)
    assert st.dropped


async def test_transmit_repin_never_beyond_answer_r():
    """Ревью п.1: план размерен по цене R — на новом раунде условия только при ответе не выше answer(R)."""
    _b, _f, s = await setup(p=M1Params(adv_band=0.05))
    p = s.on_transmit(rnd(57_000 * 10 ** 8), env())[0]
    assert p.meta["th"] == 57_000 * 10 ** 8 + 1                               # граница Alice ≈58.1k — строже не она
    up = [pv(x) for x in p.on_round(R + 1, 57_500 * 10 ** 8)(0)]               # отскок, но ещё за границей позиции
    assert up[2][3] == (R + 2) << A.SECONDARY_BIT                              # не «за порогом» — только заранее на R+2
    down = [pv(x) for x in p.on_round(R + 1, 56_900 * 10 ** 8)(0)]
    assert down[1][2:4] == ("<", 57_000 * 10 ** 8 + 1) and down[2][3] == (R + 1) << A.SECONDARY_BIT


async def test_failed_rearm_keeps_old_round_no_false_keep():
    """Ревью п.4: замена не встала — раунд tx в пуле прежний, на следующем раунде не KEEP, а условия на него."""
    _b, _f, s = await setup(p=M1Params(adv_band=0.05, adv_min_eth=0.0))
    p = s.advance(AGG, env())[0]
    th = p.meta["th"]
    assert callable(p.on_round(R, th + 10 ** 6))                               # в полосе → предложено на R+1
    p.on_rearm(R, False)                                                       # замена не встала
    res = p.on_round(R + 1, th - 1)
    assert res != KEEP and [pv(x)[3] for x in res(0)][2] == (R + 1) << A.SECONDARY_BIT
    p.on_rearm(R + 1, True)
    assert p.on_round(R + 1, th - 1) == KEEP                                   # теперь tx стоит на R+1 — ждём разлока


async def test_lane_drops_second_rearm_above_max_tip_and_again_uses_pinned_round():
    """Ревью п.2 и п.7: вторая замена в окне дороже ставки ворот — ядро снимает план; повтор после посадки — на том
    раунде, где стояла tx."""
    from tests.unit.test_vt_lane import _settle, make as make_lane
    lane, _pool, fleet, w, j = make_lane()
    w.role = "m1"
    _b, _f, s = await setup(p=M1Params(adv_band=0.05))
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env(tip_floor_wei=lane.tip_floor()))[0]
    st = await lane.submit(p)
    lane.on_round(AGG, R + 1, 57_000 * 10 ** 8)
    await _settle(lane)
    assert len(lane.sender.sent) == 2 and st.tip <= p.max_tip and not st.dropped
    lane.on_round(AGG, R + 2, 56_000 * 10 ** 8)                                # вторая замена в том же окне
    await _settle(lane)
    assert st.dropped and len(lane.sender.sent) == 2 and any(r["k"] == "vt_drop" for r in j)
    st.plan.on_done("landed", {"status": 1})
    again = s.again(env())
    assert len(again) == 1 and again[0].round == (AGG, R + 1)                  # стояла на R+1 с порогом answer
    assert [pv(x)[3] for x in again[0].preds(0)][2] == (R + 1) << A.SECONDARY_BIT


# ── (а) 16.12: второй фид рынка ─────────────────────────────────────────────────────────────────────
AGG2, PROXY2 = "0x" + "a2" * 20, "0x" + "f2" * 20
R2 = 77


async def setup2(kind="ocr2", layout_ok=True, fround=R2, **kw):
    """Рынок с двумя фидами: Dual (раунд M1) и второй множитель цены (как CBETH/ETH у cbETH/USDC)."""
    b, f, s = await setup(**kw)
    m = b.markets[MID]
    m.feeds = ((PROXY, 1), (PROXY2, 1))
    m.feed_ans = {**m.feed_ans, PROXY2: 10 ** 8}
    f2 = Feed(proxy=PROXY2, agg=AGG2 if kind != "other" else "", kind=kind, answer=10 ** 8, round=fround,
              layout_ok=layout_ok)
    s.feeds.by_proxy[PROXY2] = f2
    if f2.agg:
        s.feeds.by_agg[AGG2] = [f2]
    return b, f2, s


async def test_full_shot_pins_second_feed_round():
    b, f2, s = await setup2()
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["part"] == 1.0 and p.meta["feed2"] == {AGG2: (R2, -1, 0)}
    pr = [pv(x) for x in p.preds(1065)]
    assert (AGG2, 0xB, "<=", R2 << A.ROUND_BIT, A.U32 << A.ROUND_BIT) in pr      # OCR2: hotVars 0xB
    q = M.quote(10 ** 8, shares_for(50_000), b.markets[MID].tba, b.markets[MID].tbs, 58_000 * 10 ** 34,
                b.markets[MID].lltv)
    assert p.meta["seized"] == q["seized"] * (10 ** 18 - 2 * 10 ** 15) // 10 ** 18   # кусок не урезан
    assert p.on_round(R + 1, 57_000 * 10 ** 8) is not None                     # второй фид тот же — перестановка идёт
    f2.round = R2 + 1                                                          # второй фид сменил раунд
    assert p.on_round(R + 1, 57_000 * 10 ** 8) is None                         # кусок размерен по старой цене — снять


async def test_part_shot_also_pins_second_feed():
    """Рост второго фида опасен и куску: позиция станет здоровой (ревью (а)) — условие раунда на любой кусок."""
    _b, _f2, s = await setup2(liq=5 * 10 ** 10, p=M1Params(consume=0.0))    # мелкий пул — кусок ≈45% полного
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["part"] < 0.9 and p.meta["feed2"] == {AGG2: (R2, -1, 0)}


async def test_blind_second_feed_cuts_shot_before_route():
    b, f2, s = await setup2(kind="dual", layout_ok=True, fround=R2)        # Dual с неприменённым transmit, блок
    f2.pending, f2.secondary = {R2: 10 ** 8}, R2 - 1                         # transmit неизвестен (рестарт) — не
    assert s.on_transmit(rnd(58_000 * 10 ** 8), env()) == []                 # планировать (ревью 17.12 п.1)
    assert s.why.get("второй фид Dual: не знаем ответ") == 1
    for kind, ok, fr, pend in (("other", None, 0, {}), ("ocr2", False, R2, {}), ("ocr2", True, 0, {})):
        b, f2, s = await setup2(kind=kind, layout_ok=ok, fround=fr)
        f2.pending, f2.secondary = dict(pend), (R2 - 1 if pend else R2)
        p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
        m = b.markets[MID]
        debt = M.quote(1 << 200, shares_for(50_000), m.tba, m.tbs, 58_000 * 10 ** 34, m.lltv)["seized"]
        assert p.meta["feed2"] == {} and p.meta["seized"] * 106 <= debt * 100, kind
        assert all(pv(x)[0] != AGG2 for x in p.preds(1065)) and s.stats["cut2"] == 1
        q = M.quote(10 ** 8, shares_for(50_000), m.tba, m.tbs, 58_000 * 10 ** 34, m.lltv)
        assert p.meta["part"] < 1 / 1.059 and p.meta["seized"] < q["seized"]     # роутер размерен на урезанный кусок


async def test_live_second_feed_answer_sizes_and_advance_waits_tick():
    b, f2, s = await setup2()
    m = b.markets[MID]
    p0 = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    f2.answer, f2.round = 10 ** 8 * 99 // 100, R2 + 1           # второй фид −1% после тика книги
    p1 = s.on_transmit(rnd(58_000 * 10 ** 8, rid=R + 1), env())[0]
    assert p1.meta["feed2"] == {AGG2: (R2 + 1, -1, 0)} and p1.meta["seized"] > p0.meta["seized"]   # размер по цене −1%
    q = M.quote(10 ** 8, shares_for(50_000), m.tba, m.tbs, 58_000 * 10 ** 34 * 99 // 100, m.lltv)
    assert p1.meta["seized"] == q["seized"] * (10 ** 18 - 2 * 10 ** 15) // 10 ** 18
    assert s.advance(AGG, env()) == [] and s.why["заранее: второй фид после тика"] >= 1


async def test_alive_drops_when_second_feed_round_moves_and_dedup():
    b, f2, s = await setup2()
    m = b.markets[MID]
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.keep(950)
    f2.round = R2 + 1
    assert not p.keep(950)                                       # tx мертва — EOA и цель не держим
    _b, f2, s = await setup2()
    m = _b.markets[MID]
    m.feeds = ((PROXY, 1), (PROXY2, 1), ("0x" + "f3" * 20, -1))
    f3 = Feed(proxy="0x" + "f3" * 20, agg=AGG2, kind="ocr2", answer=10 ** 8, round=R2, layout_ok=True)
    m.feed_ans["0x" + "f3" * 20] = 10 ** 8
    s.feeds.by_proxy[f3.proxy] = f3
    s.feeds.by_agg[AGG2].append(f3)
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert sum(pv(x)[0] == AGG2 for x in p.preds(1065)) == 1    # один агрегатор — одно условие


def test_latest_le_predicate_ocr2():
    assert pv(A.latest_le_predicate(AGG, 7, "ocr2")) == (AGG, 0xB, "<=", 7 << 48, A.U32 << 48)


async def test_r11_second_dual_pending_unlock_pinned_with_cutoff_cap():
    """R11 (учения №3, 17.12): второй фид Dual с ожидающим разлоком. До cutoff — проверяемый: «разлок ≤ нынешнего»,
    «последний ≤ R2», block ≤ cutoff ожидающего раунда; цена — применённый ответ. Разлок или граница — tx мертва."""
    b, f2, s = await setup2(kind="dual")
    f2.secondary, f2.round = R2 - 1, R2
    f2.pending, f2.pending_blk = {R2: 10 ** 8 * 97 // 100}, {R2: 950}        # transmit R2 в блоке 950, голова 1000
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    cap = 950 + A.DUAL_CUTOFF_BLOCKS - A.CUTOFF_EDGE
    assert p.meta["feed2"] == {AGG2: (R2, R2 - 1, cap)} and s.stats["cut2"] == 0          # кусок не урезан
    pr = [pv(x) for x in p.preds(1065) if x["type"] == "storage"]
    assert (AGG2, 0xD, "<=", (R2 - 1) << A.SECONDARY_BIT, A.U32 << A.SECONDARY_BIT) in pr
    assert (AGG2, 0xD, "<=", R2 << A.ROUND_BIT, A.U32 << A.ROUND_BIT) in pr
    assert {"type": "block_number", "params": {"op": "<=", "value": hex(cap)}} in p.preds(1065)
    assert p.keep(1000) and not p.keep(cap + 1)                              # за границей cutoff — снять
    f2.secondary = R2                                                        # разлок второго фида
    assert not p.keep(1000)


async def test_r11_second_dual_after_cutoff_sizes_by_effective_answer():
    """Ожидающий раунд прошёл cutoff — прокси уже отдаёт его ответ (без лога разлока): размер по нему, разлок цену не
    сменит (условия разлока нет); у границы cutoff — непроверяемый (кусок урезан)."""
    b, f2, s = await setup2(kind="dual")
    f2.secondary, f2.round = R2 - 1, R2
    f2.pending, f2.pending_blk = {R2: 10 ** 8 * 99 // 100}, {R2: 1000 - A.DUAL_CUTOFF_BLOCKS - 10}
    m = b.markets[MID]
    assert s._live2(m, s.feeds.by_proxy[PROXY], 1000) == {PROXY2: 10 ** 8 * 99 // 100}
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["feed2"] == {AGG2: (R2, -1, 0)}
    q = M.quote(10 ** 8, shares_for(50_000), m.tba, m.tbs, 58_000 * 10 ** 34 * 99 // 100, m.lltv)
    assert p.meta["seized"] == q["seized"] * (10 ** 18 - 2 * 10 ** 15) // 10 ** 18
    f2.pending_blk = {R2: 1000 - A.DUAL_CUTOFF_BLOCKS}                       # голова у границы cutoff — не знаем,
    assert s.on_transmit(rnd(58_000 * 10 ** 8, rid=R + 1), env()) == []      # вступил ли раунд: не планировать
    f2.pending_blk = {R2: 1000 - A.DUAL_CUTOFF_BLOCKS + A.CAP_MIN_LEFT}      # граница ближе CAP_MIN_LEFT — тоже
    assert s.on_transmit(rnd(58_000 * 10 ** 8, rid=R + 2), env()) == []


async def test_price_rise_after_sizing_morpho_shares():
    """Почему (а): Morpho спишет repaidShares = toSharesUp(seized·цена/LIF). Полный кусок (−0.2%) при цене +0.3% просит
    долей больше, чем у заёмщика (откат); урезанный по second_move — нет и при +6%."""
    b, _f2, s = await setup2(kind="other", layout_ok=None, fround=0)
    m, sh = b.markets[MID], shares_for(50_000)
    px = 58_000 * 10 ** 34

    def need(seized, price):
        return M.to_shares_up(M.mul_div_up(M.mul_div_up(seized, price, M.ORACLE_SCALE), M.WAD, M.lif(m.lltv)), m.tba, m.tbs)
    full = M.quote(10 ** 8, sh, m.tba, m.tbs, px, m.lltv)["seized"]
    full_cut = M.shot_seized(full, full, 10 ** 8)
    assert need(full_cut, px) <= sh and need(full_cut, px * 1003 // 1000) > sh
    cut = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0].meta["seized"]
    assert need(cut, px * 106 // 100) <= sh


async def test_collateral_min_false_after_competitor_takes_part():
    """План сессий 16.12: конкурент изъял часть залога раньше нас — условие «залог ≥ нашего seized» ложно, tx не войдёт."""
    _b, _f, s = await setup()
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    _addr, _slot, op, val, mask = [pv(x) for x in p.preds(1065)][4]
    assert op == ">="

    def holds(coll: int, borrow_shares: int = 5) -> bool:         # слово позиции: collateral(128) | borrowShares(128)
        return ((coll << 128 | borrow_shares) & mask) >= val
    assert holds(10 ** 8) and holds(p.meta["seized"]) and not holds(p.meta["seized"] - 1)
    assert not holds(10 ** 8 // 2)                                # взяли половину залога


async def test_stale_answer_of_unlogged_feed_does_not_override_tick():
    """Повторное ревью (а): у `other` (ответ из resolve раз в час) и Dual после cutoff (без лога разлока) f.answer ≠
    тик книги — размер по тику, «заранее» не глохнет."""
    for kind, ok, pend in (("other", None, {}),):            # Dual без блока transmit — не планируется (п.1 ревью)
        b, f2, s = await setup2(kind=kind, layout_ok=ok, fround=R2)
        f2.pending, f2.secondary = dict(pend), (R2 - 1 if pend else R2)
        f2.answer = 10 ** 8 * 97 // 100                              # старый/неприменённый ответ ≠ тик (10**8)
        assert s._live2(b.markets[MID], s.feeds.by_proxy[PROXY], 1000) == {}, kind
        p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
        assert p.meta["feed2"] == {} and s.stats["cut2"] == 1          # непроверяемый — кусок урезан, цена — тик
        assert "заранее: второй фид после тика" not in s.why
        s.advance(AGG, env())
        assert "заранее: второй фид после тика" not in s.why


async def test_budget_cuts_after_best_target():
    """[m1] budget_ms (17.12): бюджет вышел — лучшая по премии цель всё равно считается, остальные нет; сбор целей не
    режется (бронь Atlas b0 — по всем целям раунда, ревью); `cut` и счётчик `budget`; новый расчёт сбрасывает `cut`,
    в т.ч. ранний выход on_transmit."""
    _b, _f, s = await setup()
    r = rnd(34_000 * 10 ** 8)                                               # обе цели ликвидируемы
    assert len(s.on_transmit(r, env())) == 2 and s.cut == "" and s.stats["budget"] == 0
    one = s.on_transmit(r, env(deadline=0.0))                               # бюджет вышел до начала
    assert [p.meta["borrower"] for p in one] == [ALICE] and s.cut == "планы" and s.stats["budget"] == 1
    assert len(s.on_transmit(r, env())) == 2 and s.cut == ""
    s.cut = "планы"
    s.on_transmit(Round("0x" + "00" * 20, R, 1, 0, 900, "0x", 3), env())         # чужой агрегатор — ранний выход
    assert s.cut == ""
    _b2, _f2, s2 = await setup(p=M1Params(adv_band=0.5))
    assert len(s2.advance(AGG, env(deadline=0.0))) == 1 and s2.cut == "планы"   # заранее: сбор полный, считается лучшая


def test_min_liq_shares_is_exact_boundary():
    """17.12: наименьшее число долей, при котором позиция ликвидируема (borrowed > maxBorrow) — точная граница."""
    tba, tbs, coll, lltv = 10 ** 12 + 7, 10 ** 18 - 3, 10 ** 8, 86 * 10 ** 16
    for price in (58_000 * 10 ** 34, 34_123 * 10 ** 34 + 11):
        s = M.min_liq_shares(coll, tba, tbs, price, lltv)
        assert not M.healthy(coll, s, tba, tbs, price, lltv) and M.healthy(coll, s - 1, tba, tbs, price, lltv)


async def test_guard_blocks_repay_that_makes_target_healthy():
    """17.12 (ревью перед боем): страж долей — не только «≥ нашего куска»: заёмщик погасил часть долга (или пред-ликвидация
    / чужой кусок), позиция по цене размера здорова — условие ложно и tx не ляжет (иначе откат в Morpho, газ платим)."""
    for liq, answer in ((10 ** 12, 58_000), (3 * 10 ** 10, 44_917)):
        b, _f, s = await setup(liq=liq, p=M1Params(consume=0.0))
        p = s.on_transmit(rnd(answer * 10 ** 8), env())[0]
        m, price = b.markets[MID], answer * 10 ** 34
        guard = pv(p.preds(1065)[2])[3]
        tba, tbs = m.tba_at(0), m.tbs
        liq_min = M.min_liq_shares(10 ** 8, tba, tbs, price, m.lltv)
        assert abs(guard - max(int(shares_for(50_000) * p.meta["part"]), liq_min)) <= 1     # цена размера ±округление
        assert not M.healthy(10 ** 8, guard, tba, tbs, price, m.lltv)                    # на страже — ликвидируема
    assert p.meta["part"] < 1 and abs(guard - liq_min) <= 1           # тонкий пул: кусок мал, держит граница здоровья
    assert M.healthy(10 ** 8, guard - 2, tba, tbs, price, m.lltv)                        # погасил ниже — здорова


async def test_gas_limit_covers_ticks_at_gate_shift():
    """17.12: ворота пускают tx на сдвиге цены до x — газ считается и там. Густые тики ниже текущей цены (в зоне допуска)
    при плане без пересечений: лимит растёт на газ их пересечения, иначе на сдвиге — откат по газу."""
    b, f, s0 = await setup(p=M1Params(consume=0.0))
    base = s0.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    dense = {t: 0 for t in range(TICK - 1200, TICK - 300, 10)}               # ≈90 «тиков» на 3–11% ниже цены
    ps = pools(pool(P1, COLL, LOAN, 10 ** 12, tick=TICK, ticks=dense, lo=TICK - 4000, hi=TICK + 4000))
    s = MorphoUnlock(b, s0.feeds, ps, lite=LITE, p=M1Params(consume=0.0), gate=GateParams(),
                     router=RouterParams(mids=(), max_age_s=1e9), classes=CLS, wei_per=lambda t: WEI_PER_USDC_RAW)
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["x"] > 0.03                                                 # зона тиков — внутри допуска
    assert p.meta["gas_exp"] >= base.meta["gas_exp"] + 3 * 24_000             # свои пересечения на сдвиге — в газе
    assert p.gas_limit == int(p.meta["gas_exp"] * 1.35)


async def test_lanes_ranked_by_balance():
    """17.12 (M1-1): i-я цель раунда (по премии) считает ставку по i-й по балансу свободной полосе, план несёт нужный
    баланс — аренда берёт наименьшую подходящую. Раньше все планы считались по наибольшей полосе → третья цель на
    полосе 0.15 ETH падала в vt_no_funds."""
    _b, _f, s = await setup()
    r = rnd(34_000 * 10 ** 8)
    big, small = 10 ** 18, 3 * 10 ** 15
    plans = s.on_transmit(r, env(free=2, balance_wei=big, balances=[big, small]))
    by = {p.meta["borrower"]: p for p in plans}
    assert by[ALICE].min_balance <= big                                     # крупнейшая цель — крупная полоса
    assert BOB not in by or by[BOB].min_balance <= small                    # вторая — в пределах малой полосы или нет
    mid = 5 * 10 ** 16
    two = {p.meta["borrower"]: p for p in s.on_transmit(r, env(free=2, balance_wei=big, balances=[big, mid]))}
    assert BOB in two and two[BOB].min_balance <= mid < two[ALICE].min_balance   # вторая цель — под малую полосу
    same = s.on_transmit(r, env(free=2, balance_wei=big, balances=[big, big]))
    assert len(same) == 2 and all(p.min_balance <= big for p in same)


async def test_fleet_lease_best_fit_with_min_balance():
    from exec.wallet_fleet import WalletFleet
    from tests.unit.fakes import KEY
    from eth_account import Account
    k2, k3 = Account.create().key.hex(), Account.create().key.hex()
    f = WalletFleet({"a": KEY, "b": k2, "c": k3}, {"a": "m1", "b": "m1", "c": "m1"}, 8453)
    for n, bal in (("a", 14 * 10 ** 17), ("b", 14 * 10 ** 17), ("c", 15 * 10 ** 16)):
        f.wallets[n].balance, f.wallets[n].nonce.chain = bal, 0
    w = await f.lease("m1", "x", 10 ** 17)
    assert w.name == "c"                                                    # наименьшая подходящая — малая полоса
    assert (await f.lease("m1", "y", 10 ** 18)).balance == 14 * 10 ** 17
    assert (await f.lease("m1", "z", 10 ** 18)).balance == 14 * 10 ** 17
    assert await f.lease("m1", "w", 10 ** 15) is None                       # все заняты


async def test_full_take_guard_is_exact_shares_above_2_53():
    """Ревью 17.12: цель целиком (part = seized) — страж ровно pos.shares; float давал > shares в ≈50% случаев при
    долях ≥ 2^53 → страж ложен на цепи, цель молча пропускалась."""
    sh = 50_000_000_000_000_017 * 1000 + 7                                  # ≈5e19, не кратно степени двойки
    _b, _f, s = await setup(pos={ALICE: (sh, 10 ** 8)}, p=M1Params(consume=0.0))
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["part"] == 1.0 and pv(p.preds(1065)[2])[3] == sh


async def test_gas_at_shift_fails_b0_falls_to_tail():
    """Ревью 17.12: газ на сдвиге не держит b0 (густые тики по всей зоне допуска) — пробуем хвост, а не снимаем цель;
    лимит плана — по газу на сдвиге."""
    b, f, s0 = await setup(liq=2 * 10 ** 11, p=M1Params(consume=0.6))
    first = s0.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert first.meta["klass"] == "b0"
    dense = {t: 0 for t in range(TICK - int(first.meta["x"] * 10_000), TICK - 50, 2)}
    ps = pools(pool(P1, COLL, LOAN, 2 * 10 ** 11, tick=TICK, ticks=dense, lo=TICK - 4000, hi=TICK + 4000))
    s = MorphoUnlock(b, s0.feeds, ps, lite=LITE, p=M1Params(consume=0.6), gate=GateParams(),
                     router=RouterParams(mids=(), max_age_s=1e9), classes=CLS, wei_per=lambda t: WEI_PER_USDC_RAW)
    p = s.on_transmit(rnd(58_000 * 10 ** 8), env())[0]
    assert p.meta["klass"] == "tail" and p.meta["gas_exp"] > 10 * first.meta["gas_exp"]
    assert p.gas_limit == int(p.meta["gas_exp"] * 1.35)


async def test_no_lane_targets_queue_for_next_free_lane():
    """M1-2 (17.12): целей больше свободных полос — остальные ждут полосу (`wait_q`; движок переносит их в перестановку,
    когда полоса освободится — ревью п.3: не симулировать на каждом блоке); «вытеснен» / «нет полосы» — тоже."""
    _b, _f, s = await setup()
    plans = s.on_transmit(rnd(34_000 * 10 ** 8), env(free=1))               # обе цели ликвидируемы, полоса одна
    assert len(plans) == 1 and len(s.wait_q) == 1 and plans[0].key not in s.wait_q and not s.again_q
    s.wait_q.clear()
    plans[0].on_done("evicted", {})
    assert plans[0].key in s.wait_q and not s.again_q
    s.again_q.update(s.wait_q)
    again = s.again(env(free=2))
    assert any(p.key == plans[0].key for p in again)


async def test_dual_second_feed_after_restart_pins_both_and_cuts():
    """2-е ревью п.2: после рестарта блок transmit старых раундов Dual неизвестен — до cutoff от старта не планируем, после —
    они уже вступили: закрепить раунд и разлок, кусок урезан как у непроверяемого."""
    b, f2, s = await setup2(kind="dual", layout_ok=True, fround=R2)
    f2.pending, f2.secondary = {}, R2 - 1
    f2.seen_blk = 1000 - 100                                                 # cutoff от чтения фида ещё не прошёл
    assert s.on_transmit(rnd(58_000 * 10 ** 8), env()) == []
    f2.seen_blk = 0                                                          # блок чтения неизвестен — с первого вопроса
    assert s.on_transmit(rnd(58_000 * 10 ** 8, rid=R + 2), env()) == [] and f2.seen_blk == 1000
    f2.seen_blk = 1000 - A.DUAL_CUTOFF_BLOCKS - A.CUTOFF_EDGE - 1
    p = s.on_transmit(rnd(58_000 * 10 ** 8, rid=R + 1), env())[0]
    assert p.meta["feed2"] == {AGG2: (R2, R2 - 1, 0)} and s.stats["cut2"] == 1
