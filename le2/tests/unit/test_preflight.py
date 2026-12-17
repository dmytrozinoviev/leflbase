"""Слой 1 (17.12 вечер, аудит §9.1): симуляция плана M1 в худшей точке, которую пропустят его условия."""
import math

from chain.rpc import FAIL, OK, Res
from dex.gates import GateParams, LIQ_MASK, SQRTP_MASK, TICK_MASK, pool_preds, worst_fields
from dex.tickmath import sqrt_ratio_at_tick, tick_at_sqrt_ratio
from exec.preflight import (ERR_NAMES, T_TRANSFER, U256, VOWNER, Preflight, boundary, create_address, worst_words,
                            _fields)
from oracle.aggregators import LAYOUTS, ROUND_BIT, SECONDARY_BIT, U32, latest_le_predicate, unlock_predicate, \
    answer_predicates
from protocols.morpho.encode import collateral_min_predicate, collateral_predicate, guard_predicate, position_slot
from tests.unit.test_router import COLL, P1, USDC, pool

OWNER = "0x" + "0e" * 20
AGG, MORPHO, MID, WHO = "0x" + "ab" * 20, "0x" + "bb" * 20, "0x" + "77" * 32, "0x" + "cc" * 20
LOAN = USDC


def test_create_address_known_vector():
    # пример из Ethereum (адрес контракта = keccak(rlp([sender, nonce]))[12:])
    assert create_address("0x6ac7ea33f8831ea9dcc53393aaa88b25a785dbf0", 0) == "0xcd234a471b72ba2f1ccf0a70fcaba648a5eecd8d"
    assert create_address("0x6ac7ea33f8831ea9dcc53393aaa88b25a785dbf0", 1) == "0x343c43a37d37dff08ae8c4a11544c718abb4fcf8"


def test_tickmath_is_exact():
    assert sqrt_ratio_at_tick(0) == 2 ** 96
    assert sqrt_ratio_at_tick(-887272) == 4295128739
    assert sqrt_ratio_at_tick(887272) == 1461446703485210103287273052203988822378723970342
    for t in (-276324, -1, 1, 200_000):
        s = sqrt_ratio_at_tick(t)
        assert tick_at_sqrt_ratio(s) == t and tick_at_sqrt_ratio(s - 1) == t - 1


def m1_preds(rnd=78, th=1_000_000, shares=5 * 10 ** 20, need=10 ** 20, coll=10 ** 18, seized=4 * 10 ** 17):
    return (answer_predicates(AGG, 0x2b, rnd, th, -1) + [unlock_predicate(AGG, rnd), latest_le_predicate(AGG, rnd)]
            + [guard_predicate(MORPHO, MID, WHO, need, 1.0), collateral_predicate(MORPHO, MID, WHO, coll),
               collateral_min_predicate(MORPHO, MID, WHO, seized)])


def test_worst_point_puts_each_field_on_its_far_edge_and_keeps_other_bits():
    """answer — ровно за порогом (худшая цена) и при уже записанном ответе, разлок и последний раунд — ровно R, доли —
    ровно порог стража, залог (ограничен с двух сторон) — как на цепи; прочие биты слотов — как на цепи."""
    rnd, th, need, coll, seized = 78, 1_000_000, 10 ** 20, 10 ** 18, 4 * 10 ** 17
    preds = m1_preds(rnd, th, need=need, coll=coll, seized=seized)
    hv, ps = LAYOUTS["dual"][0], position_slot(MID, WHO)
    ans_slot = next(s for (a, s, m) in _fields(preds) if m == (1 << 192) - 1)
    junk = 0xdead << 240                                                     # чужие биты слова hotVars
    cur = {(AGG, hv): junk | (77 << ROUND_BIT) | (77 << SECONDARY_BIT), (AGG, ans_slot): 0,
           (MORPHO, ps): (coll << 128) | (5 * 10 ** 20)}
    w = worst_words(preds, [], cur)
    assert w is not None
    assert w[(AGG, ans_slot)] & ((1 << 192) - 1) == th - 1                 # answer ровно ниже порога
    assert (w[(AGG, hv)] >> ROUND_BIT) & U32 == rnd and (w[(AGG, hv)] >> SECONDARY_BIT) & U32 == rnd
    assert w[(AGG, hv)] >> 240 == 0xdead
    assert w[(MORPHO, ps)] & ((1 << 128) - 1) == need and w[(MORPHO, ps)] >> 128 == coll
    w2 = worst_words(preds, [], {**cur, (AGG, ans_slot): 990_000})          # ответ записан (again, ревью 17.12)
    assert w2[(AGG, ans_slot)] & ((1 << 192) - 1) == th - 1
    assert worst_words(preds, [], {**cur, (MORPHO, ps): (coll << 128) | (need - 1)}) is not None   # граница достижима
    bad = m1_preds(rnd, th, need=need, coll=seized - 1, seized=seized)      # залог ≤ меньше изъятия — несовместно
    assert worst_words(bad, [], {**cur, (MORPHO, ps): ((seized - 1) << 128) | need}) is None


def test_boundary_strict_ops_step_by_field_lsb():
    m = U32 << 48
    assert boundary(0, m, [(">", 5 << 48)]) == 6 << 48
    assert boundary(9 << 48, m, [("<", 5 << 48)]) == 4 << 48
    assert boundary(3, 0xFF, [("!=", 7)]) == 3


def test_worst_pool_state_is_consistent_tick_and_liquidity():
    """√P ровно на пороге условия ворот, тик — по точной TickMath, L — L₀ за вычетом liquidityNet пересечённых тиков."""
    ticks = {-300: 4 * 10 ** 14, -120: 2 * 10 ** 14, -40: 10 ** 14, 200: -10 ** 14}
    st = pool(P1, COLL, USDC, 10 ** 15, tick=0, ticks=ticks)
    legs = [{"amount": 10 ** 12, "hops": [(P1, USDC)], "pools": [P1]}]
    x = 0.02                                                               # 2% вниз ≈ тик −202
    f = worst_fields(legs, COLL, {P1: st}, x, (), GateParams())["fields"]
    pr = pool_preds(legs, COLL, {P1: st}, x, (), GateParams())
    thr = int(pr[0]["params"]["value"], 16)
    by = {m: v for _a, _s, m, v in f}
    assert by[SQRTP_MASK] == thr
    t = tick_at_sqrt_ratio(thr)
    assert sqrt_ratio_at_tick(t) <= thr < sqrt_ratio_at_tick(t + 1) and -205 < t < -195
    assert by[TICK_MASK] == (t & 0xFFFFFF) << 160
    assert by[LIQ_MASK] == 10 ** 15 - 2 * 10 ** 14 - 10 ** 14            # пересечены −40 и −120, не −300
    up = worst_fields([{"amount": 10 ** 12, "hops": [(P1, COLL)], "pools": [P1]}], USDC, {P1: st}, x, (), GateParams())
    assert {m: v for _a, _s, m, v in up["fields"]}[LIQ_MASK] == 10 ** 15 - 10 ** 14   # вверх через +200: L += net
    st.ticks = None
    assert worst_fields(legs, COLL, {P1: st}, x, (), GateParams()) is None  # нет окна тиков — не симулируем


class Read:
    def __init__(self, words):
        self.words, self.fail = words, False

    async def eth_call(self, to, data, block="latest", **kw):                 # owner() Lite
        return Res(OK, bytes(12) + bytes.fromhex(OWNER[2:]))

    async def storage(self, addr, slot, tag="latest"):
        if self.fail:
            return Res(FAIL, error="узел")
        return Res(OK, self.words.get((addr, slot), 0))


class Sim:
    def __init__(self, calls_out):
        self.out, self.req = calls_out, []

    async def call(self, method, params, timeout=None):
        assert method == "eth_simulateV1"
        self.req.append(params)
        res = self.out(len(self.req), params)
        return Res(OK, [{"calls": res}], node="sim")


def ok(gas, logs=()):
    return {"status": "0x1", "gasUsed": hex(gas), "returnData": "0x", "logs": list(logs)}


def transfer(token, frm, to, amt):
    return {"address": token, "topics": [T_TRANSFER, "0x" + frm[2:].rjust(64, "0"), "0x" + to[2:].rjust(64, "0")],
            "data": hex(amt)}


async def test_shadow_deploys_lite_in_simulation_and_reads_profit_from_transfer():
    pre = Preflight(Sim(lambda n, p: [ok(1_000_000), ok(40_000),
                                     ok(410_000 if n == 1 else 380_000,
                                        [transfer(LOAN, create_address(VOWNER), MORPHO, 10 ** 10),   # погашение
                                         transfer(LOAN, create_address(VOWNER), VOWNER, 123 if n == 1 else 150),
                                         transfer(LOAN, "0x" + "99" * 20, VOWNER, 10 ** 9)])]),
                    Read({}), MORPHO)
    preds = m1_preds()
    st = pool(P1, COLL, USDC, 10 ** 15, tick=0, ticks={-40: 10 ** 14})
    legs = [{"amount": 10 ** 12, "hops": [(P1, USDC)], "pools": [P1]}]
    extra = worst_fields(legs, COLL, {P1: st}, 0.01, (), GateParams())
    pp = pool_preds(legs, COLL, {P1: st}, 0.01, (), GateParams())
    r = await pre.check(preds + pp, extra, b"\x01\x02", VOWNER, LOAN)
    assert r.ok and r.profit == 123 and r.profit_cur == 150 and r.gas == 410_000 and r.gas_cur == 380_000
    q1, q2 = pre.sim.req
    calls = q1[0]["blockStateCalls"][0]["calls"]
    assert "to" not in calls[0] and calls[0]["data"].endswith(MORPHO[2:])          # развёртывание с адресом Morpho
    assert calls[1]["to"] == create_address(VOWNER) and calls[2]["data"] == "0x0102"
    over1, over2 = (q[0]["blockStateCalls"][0]["stateOverrides"] for q in (q1, q2))
    assert P1 in over1 and P1 not in over2 and AGG in over2                 # вторая точка — пулы как сейчас
    assert q1[0]["validation"] is False


async def test_revert_names_contract_error_and_read_failure_is_not_a_pass():
    sel = next(k for k, v in ERR_NAMES.items() if v == "ProfitTooLow")
    pre = Preflight(Sim(lambda n, p: [{"status": "0x0", "gasUsed": hex(300_000), "returnData": "0x" + sel + "00" * 64,
                                       "logs": []}]), Read({}), MORPHO, lite="0x" + "11" * 20)
    r = await pre.check(m1_preds(), {}, b"\x01", "0x" + "22" * 20, LOAN)
    assert not r.ok and "ProfitTooLow" in r.why and r.gas == 300_000
    assert len(pre.sim.req[0][0]["blockStateCalls"][0]["calls"]) == 1      # бой: только выстрел на живом Lite
    pre.read.fail = True
    r = await pre.check(m1_preds(), {}, b"\x01", "0x" + "22" * 20, LOAN)
    assert not r.ok and r.why.startswith("чтение слотов") and pre.stats["err"] == 1
    assert math.isfinite(r.ms) and U256 > 0


async def test_slipstream_staked_liquidity_follows_crossed_ticks():
    """Учения 17.12 («LS»): у SlipStream stakedLiquidity на пороге = нынешний − stakedLiquidityNet пересечённых тиков;
    staked вне [0, L] — не симулируем (иначе своп SlipStream падает на делении комиссии)."""
    from dex.gates import STAKED_SLOT
    st = pool(P1, COLL, USDC, 10 ** 15, tick=0, ticks={-40: 10 ** 14, -300: 10 ** 14}, venue="slipstream")
    legs = [{"amount": 10 ** 12, "hops": [(P1, USDC)], "pools": [P1]}]
    w = worst_fields(legs, COLL, {P1: st}, 0.01, (), GateParams())
    assert w["staked"] == [(P1, STAKED_SLOT["slipstream"], (-40,), True, 10 ** 15 - 10 ** 14, 16)]

    class ReadT(Read):
        async def eth_call(self, to, data, block="latest", **kw):
            t = int.from_bytes(data[4:], "big", signed=True)
            return Res(OK, (0).to_bytes(32, "big") * 2 + (self.snet[t]).to_bytes(32, "big", signed=True))
    sims = []

    def out(n, params):
        sims.append(params[0]["blockStateCalls"][0]["stateOverrides"])
        return [ok(1), ok(1), ok(300_000)]
    rd = ReadT({(P1, 15): (7 << 128) | 5 * 10 ** 14})
    rd.snet = {-40: 3 * 10 ** 13}
    pre = Preflight(Sim(out), rd, MORPHO)
    r = await pre.check(pool_preds(legs, COLL, {P1: st}, 0.01, (), GateParams()), w, b"\x01", VOWNER, LOAN)
    assert r.ok
    word = int(sims[0][P1]["stateDiff"]["0x" + (15).to_bytes(32, "big").hex()], 16)
    assert word == (7 << 128) | (5 * 10 ** 14 - 3 * 10 ** 13)                # старшие биты слова — как на цепи
    rd.snet = {-40: -10 ** 15}                                                # staked > L — L поднята до staked (слой 2:
    sims.clear()                                                              # вывод уносит только незастейканную)
    r = await pre.check(pool_preds(legs, COLL, {P1: st}, 0.01, (), GateParams()), w, b"\x01", VOWNER, LOAN)
    diff = sims[0][P1]["stateDiff"]
    v = 5 * 10 ** 14 + 10 ** 15
    assert r.ok and int(diff["0x" + (15).to_bytes(32, "big").hex()], 16) & ((1 << 128) - 1) == v
    assert int(diff["0x" + (16).to_bytes(32, "big").hex()], 16) & ((1 << 128) - 1) == v
    rd.snet = {-40: 10 ** 15}                                                 # staked < 0 — несогласовано
    r = await pre.check(pool_preds(legs, COLL, {P1: st}, 0.01, (), GateParams()), w, b"\x01", VOWNER, LOAN)
    assert not r.ok and "stakedLiquidity" in r.why


async def test_live_profit_is_transfer_to_lite_owner_only():
    """Бой: прибыль — перевод от Lite владельцу (owner() с цепи); Lite → Morpho — погашение, не прибыль (ревью 17.12)."""
    lite = "0x" + "11" * 20
    pre = Preflight(Sim(lambda n, p: [ok(300_000, [transfer(LOAN, lite, MORPHO, 10 ** 10), transfer(LOAN, lite, OWNER, 7)])]),
                    Read({}), MORPHO, lite=lite)
    r = await pre.check(m1_preds(), {}, b"\x01", "0x" + "22" * 20, LOAN)
    assert r.ok and r.profit == 7 and pre.owner == OWNER


def test_node_error_in_one_point_does_not_hide_revert_in_other():
    """3-е ревью п.2: худшая точка — 429, «пулы как сейчас» — откат: это вердикт (отменить), а не сбой узла."""
    from exec.preflight import SimOut, _node_why
    ws = sorted(["худшая точка — узел: 429", "пулы как сейчас — откат: LS"], key=_node_why)
    assert ws[0] == "пулы как сейчас — откат: LS" and not SimOut(False, ws[0]).node_err
    assert SimOut(False, "худшая точка — ответ без calls").node_err and not SimOut(True, "узел").node_err
