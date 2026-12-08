"""VT6 (05.11): пачка V6 — validity tx с условием «разлок Atlas раунда» (latestSecondaryRoundId ≥ R)."""
import time

import pytest

import config
from services import validity_tx as vt
from workers import v6_batch as v6

AGG = "0x05c84a58fe042275b37db038baacd15f410c7bb0"


# ── предикаты (раскладка слотов — prestateTracer/архив 05.11) ───────────────

def test_unlock_predicate_masks_secondary_field():
    p = vt.unlock_predicate(AGG, 11974)
    assert p["type"] == "storage"
    prm = p["params"]
    assert prm["slot"] == "0x" + "00" * 31 + "0d"
    assert prm["op"] == ">="
    mask = int(prm["mask"], 16)
    assert mask == 0xFFFFFFFF << 80
    # цепь до/после разлока 53551146: слот 0xd (secondary 11943 → 11974, latest 11974)
    before = (11943 << 80) | (11974 << 48) | 0x74330103
    after = (11974 << 80) | (11974 << 48) | 0x74330103
    val = int(prm["value"], 16)
    assert (before & mask) < val <= (after & mask)


def test_read_dual_hot_fields():
    class R:
        def json(self):
            return {"result": hex((11974 << 80) | (12071 << 48) | 0x74330103)}

    class S:
        def post(self, *a, **k):
            return R()

    old = vt._session
    vt._session = S()
    try:
        assert vt.read_dual_hot(AGG, "http://x") == (12071, 11974)
    finally:
        vt._session = old


def test_block_predicate_hex():
    assert vt.pred_block("<=", 255) == {"type": "block_number", "params": {"op": "<=", "value": "0xff"}}


# ── ставка и срок ───────────────────────────────────────────────────────────

def test_vt_tip_fits_lane_balance():
    # 1 gwei на 2M газа = 0.002 ETH — влезает в 0.0046 × 0.9
    assert v6.vt_tip_wei(1.0, 0.1, 5_000_000, 2_000_000, int(0.0046e18), 0.9) == int(1e9)
    # 8M газа: потолок по балансу ≈ 0.517 gwei − 2 base
    t = v6.vt_tip_wei(1.0, 0.1, 5_000_000, 8_000_000, int(0.0046e18), 0.9)
    assert int(0.1e9) <= t < int(1e9)
    assert 8_000_000 * (t + 2 * 5_000_000) <= int(0.0046e18 * 0.9)
    # пустая полоса — 0 (не ставим)
    assert v6.vt_tip_wei(1.0, 0.1, 5_000_000, 8_000_000, int(0.0001e18), 0.9) == 0


def test_vt_ub_capped_by_lifetime(monkeypatch):
    monkeypatch.setattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10, raising=False)
    monkeypatch.setattr(config, "VT_MAX_LIFETIME_BLOCKS", 65, raising=False)
    assert v6.vt_ub(1050, 1000) == 1060
    assert v6.vt_ub(1150, 1000) == 1065                  # окно секвенсера 15 с — не дальше cur+65


# ── поток _vt_start ─────────────────────────────────────────────────────────

class _Acct:
    address = "0x1cD78507094eD8F16221d82F3C039641f3BB9E9E"
    signed: list = []

    def __init__(self, address=None):
        if address:
            self.address = address

    def sign_transaction(self, tx):
        _Acct.signed.append(dict(tx))

        class S:
            raw_transaction = bytes([tx["nonce"] % 256]) + bytes.fromhex(self.address[2:4]) + b"\x02" * 40
        return S()


EXTRA = "0x5e00000000000000000000000000000000000005"


@pytest.fixture
def env(monkeypatch):
    import core.kill_switch as ks
    from cache import operator_pool as op
    from cache import gas_cache
    from services import base_time as bt
    from services import chainlink_aggregators as ca
    nonces = {"next": 50, "reset": []}
    # VTP (07.11): правило окупаемости — в своих тестах; здесь выкл. (иначе зависит от цены WETH в кэше от соседних тестов)
    monkeypatch.setattr(config, "V6_VT_PAYBACK_MULT", 0.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_FIRST_WINDOW_BLOCKS", 0, raising=False)   # VTW5 — в своём тесте
    monkeypatch.setattr(config, "V6_VT_WAIT_QUEUE", False, raising=False)        # P3 очередь — в своём тесте

    def alloc(a):
        n = nonces["next"]
        nonces["next"] += 1
        return n

    def reset(a, n):
        nonces["reset"].append(n)
        nonces["next"] = min(nonces["next"], n)

    monkeypatch.setattr(op, "allocate_nonce_for", alloc)
    monkeypatch.setattr(op, "reset_nonce_for", reset)
    monkeypatch.setattr(gas_cache, "get_gas_price", lambda: 0.005)
    monkeypatch.setattr(bt, "first_block_at", lambda t: 1000)
    monkeypatch.setattr(ca, "get_aggregator_map", lambda: {AGG: "WETH"})
    monkeypatch.setattr(ks, "EXEC_PAUSED_UNTIL", 0.0)
    ks.KILL_EVENT.clear()
    monkeypatch.setattr(config, "SNIPER_DRY_RUN", False)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(v6, "_lane", lambda: _Acct())
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct()])
    monkeypatch.setattr(vt, "chain_nonce", lambda a: None)      # в тестах сети нет: «не прочитан» по умолчанию
    monkeypatch.setattr(v6, "_budget_ok", lambda: True)
    monkeypatch.setattr(v6, "_lane_balance_wei", lambda a: int(0.0046e18))
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (12071, 11974))
    sent = []
    monkeypatch.setattr(vt, "send", lambda raw, preds: (sent.append(preds) or True, "0xok"))
    monkeypatch.setattr(config, "VT_MAX_LIFETIME_BLOCKS", 65, raising=False)
    monkeypatch.setattr(config, "V6_VT_AFTER_NSTAR_BLOCKS", 10, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_PRIZE_USD", 0.0, raising=False)
    # VTG: математика этих тестов — ставка на лимит газа, без гейта слабой полосы (VTG — tests/test_vtg_*)
    monkeypatch.setattr(config, "V6_VT_TIP_GAS_FRAC", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_SINGLE_TIP_GAS_FRAC", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_MIN_TIP_FRAC", 0.0, raising=False)
    v6._vt_reserved.clear()
    v6._hot_cache.clear()
    v6._vt_daybook.update(date="", gas_usd=0.0, profit_usd=0.0, rounds=0, capped=False)
    v6._bal_cache.clear()
    v6._bal_dirty.clear()
    watch = []
    monkeypatch.setattr(v6, "_vt_watch", lambda st, acct, s, ctx: watch.append((s, ctx)))
    v6._vt_pending.clear()
    yield {"nonces": nonces, "sent": sent, "watch": watch}
    v6._vt_pending.clear()


def _st(round_=12071, plans=2):
    return {"asset": "WETH", "syms": {"WETH"}, "round": round_, "n_star": 1150, "t_star": time.time() + 30,
            "ev_block": 1000, "unlocked_at": 0.0, "sent": [],
            "plans": [{"calldata": b"\x01" * 8, "gas": 1_000_000, "pair": "WETH/USDC"} for _ in range(plans)]}


def test_vt_start_places_conditional_batches(env):
    st = _st()
    assert v6._vt_start(st) == "sent"
    assert len(env["sent"]) == 2                       # одна условная tx на рынок
    preds = env["sent"][0]
    assert preds[0] == vt.unlock_predicate(AGG, 12071)  # ждём разлока ЭТОГО раунда (latest с цепи)
    assert preds[1] == vt.pred_block("<=", 1065)
    assert [k for _h, k, _t in st["sent"]] == ["vt", "vt"]
    assert len(v6._vt_pending) == 2
    assert env["watch"] and env["watch"][0][1]["ub"] == 1065


def test_vt_busy_skips_second_round(env):
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    assert v6._vt_start(_st()) == "skip"               # nonce встал бы за условной первой
    assert env["sent"] == []


def test_vt_second_round_goes_to_extra_lane(env, monkeypatch):
    # VTL: основная полоса занята условной пачкой cbBTC — раунд WETH встаёт на доп. полосу, а не skip
    monkeypatch.setattr(v6, "_vt_lanes", lambda: [_Acct(), _Acct(EXTRA)])
    v6._vt_pending["0xaa"] = {"nonce": 49, "ub": 1100, "key": ("cbBTC", 1), "lane": _Acct.address.lower()}
    assert v6._vt_start(_st(plans=1)) == "sent"
    assert env["watch"][0][1]["lane"] == EXTRA.lower()
    assert any(v.get("lane") == EXTRA.lower() for v in v6._vt_pending.values())


def test_vt_threshold_not_below_plan_round(env, monkeypatch):
    # VTT: узел отстал (latest = R−1, secondary уже R−1) — условие обязано ждать разлока R, а не быть истинным сразу
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (12070, 12070))
    assert v6._vt_start(_st(plans=1)) == "sent"
    assert env["sent"][0][0] == vt.unlock_predicate(AGG, 12071)
    assert v6.vt_threshold(12072, 12071) == 12072      # узел впереди — берём более поздний раунд


def test_vt_max_fee_uses_basefee_mult(env, monkeypatch):
    monkeypatch.setattr(config, "VT_BASEFEE_MULT", 4.0, raising=False)
    _Acct.signed.clear()
    assert v6._vt_start(_st(plans=1)) == "sent"
    tx = _Acct.signed[-1]
    assert tx["maxFeePerGas"] == 4 * 5_000_000 + tx["maxPriorityFeePerGas"]   # base 0.005 gwei × 4 + tip


def test_vt_layout_mismatch_falls_back(env, monkeypatch):
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (5, 3))
    assert v6._vt_start(_st()) == "fallback"
    assert env["sent"] == []


def test_vt_send_error_resets_nonce(env, monkeypatch):
    monkeypatch.setattr(vt, "send", lambda raw, preds: (False, "boom"))
    assert v6._vt_start(_st(plans=1)) == "fallback"
    assert env["nonces"]["reset"] == [50]


def test_vt_finish_resets_expired_nonces_top_down(env, monkeypatch):
    from cache import operator_pool as op
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 10)

    def rpc(url, method, params):
        if method == "eth_blockNumber":
            return hex(1200)
        return {"blockNumber": hex(1155), "transactionIndex": "0x5", "status": "0x1"} if params[0] == "0xa2" else None

    monkeypatch.setattr(v6, "_rpc", rpc)
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 51)   # счётчик цепи: 50 израсходован
    entries = [{"nonce": 50, "hs": ["0xa1", "0xa2"], "landed": False},     # легла продлённая постановка
               {"nonce": 51, "hs": ["0xb1"], "landed": False},
               {"nonce": 52, "hs": ["0xc1"], "landed": False}]
    v6._vt_finish(_st(), _Acct(), entries, {})
    assert resets == [52, 51]                          # сверху вниз; легшая 50 — израсходована


def test_vt_finish_rpc_failure_is_not_a_verdict(env, monkeypatch):
    # сбой квитанций и счётчика nonce ≠ «не легла»: откат не делаем (BR4 сверит полосу с цепью)
    from cache import operator_pool as op
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 10)
    monkeypatch.setattr(v6.time, "sleep", lambda s: None)

    def rpc(url, method, params):
        if method == "eth_blockNumber":
            return hex(1200)
        raise RuntimeError("429")

    monkeypatch.setattr(v6, "_rpc", rpc)
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    v6._vt_finish(_st(), _Acct(), [{"nonce": 50, "hs": ["0xa1"], "landed": False}], {})
    assert resets == []


def test_vt_finish_landed_without_receipt_counts_as_used(env, monkeypatch):
    from cache import operator_pool as op
    from services import base_time as bt
    monkeypatch.setattr(bt, "t", lambda n: time.time() - 10)

    def rpc(url, method, params):
        if method == "eth_blockNumber":
            return hex(1200)
        raise RuntimeError("timeout")                  # квитанция не прочиталась

    monkeypatch.setattr(v6, "_rpc", rpc)
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 51)
    resets = []
    monkeypatch.setattr(op, "reset_nonce_for", lambda a, n: resets.append(n))
    v6._vt_finish(_st(), _Acct(), [{"nonce": 50, "hs": ["0xa1"], "landed": False}], {})
    assert resets == []                                # легла — nonce не откатываем


def _cycle_env(monkeypatch, blocks, unlocked=False):
    from services import base_time as bt
    it = iter(blocks)
    last = [blocks[0]]

    def fb(t):
        try:
            last[0] = next(it)
        except StopIteration:
            last[0] = 10 ** 9
        return last[0]
    monkeypatch.setattr(bt, "first_block_at", fb)
    monkeypatch.setattr(v6.time, "sleep", lambda s: None)
    calls = []
    monkeypatch.setattr(v6, "_resend", lambda st, acct, entries, preds, tip, why, replace=False, **kw:
                        calls.append((why, preds, tip, replace)) or 1)
    monkeypatch.setattr(v6, "_base_wei", lambda: 5_000_000)
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 3000.0)
    st = _st()
    st["prize"] = 300.0
    st["unlocked_at"] = time.time() if unlocked else 0.0
    return st, calls


def test_vt_cycle_renews_window_then_switches_to_nstar(env, monkeypatch):
    # N*=1150: окно 1000..1065 → продление на 1067 (до 1132) → за 10 блоков до N* (1140) — переход на N*
    st, calls = _cycle_env(monkeypatch, [1000, 1067, 1100, 1140, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert [c[0] for c in calls] == ["renew", "nstar"]
    assert calls[0][1][0] == vt.unlock_predicate(AGG, 12071) and calls[0][1][1] == vt.pred_block("<=", 1132)
    assert calls[1][1] == [vt.pred_block(">=", 1150), vt.pred_block("<=", 1160)]
    assert calls[1][2] > int(1e9)                      # замена тем же nonce — ставка выше (иначе underpriced)


def test_vt_cycle_renews_before_expiry_with_bump(env, monkeypatch):
    # VTR: ub=1065, lead 5 → на 1061 замена тем же nonce (ставка ×1.2, replace) с новым окном 1061+65=1126
    monkeypatch.setattr(config, "VT_RENEW_LEAD_BLOCKS", 5, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR", False, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1061, 1100, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert calls[0][0] == "renew" and calls[0][3] is True
    assert calls[0][1][1] == vt.pred_block("<=", 1126)
    assert calls[0][2] == int(1.2e9) + 1


def test_vt_cycle_renew_cap_falls_back_to_expiry(env, monkeypatch):
    # ставка упёрлась в VT_RENEW_MAX_MULT — ждём истечения и ставим заново по исходной (не растим бесконечно)
    monkeypatch.setattr(config, "VT_RENEW_MAX_MULT", 1.1, raising=False)
    monkeypatch.setattr(config, "V6_VT_NSTAR", False, raising=False)
    st, calls = _cycle_env(monkeypatch, [1000, 1061, 1067, 1161])
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert calls and all(c[0] == "renew" and c[3] is False for c in calls)   # ни одной замены с ростом ставки
    assert calls[0][2] == int(1e9)


def test_resend_failure_landed_by_chain_nonce_not_text(env, monkeypatch):
    # отказ с любым текстом: легла ли — решает счётчик цепи
    monkeypatch.setattr(vt, "send", lambda raw, preds: (False, "weird new error"))
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 51)
    monkeypatch.setattr(v6, "_base_wei", lambda: 5_000_000)
    e = {"nonce": 50, "plan": {"calldata": b"\x01", "gas": 100_000}, "hs": ["0x1"], "landed": False}
    assert v6._resend(_st(), _Acct(), [e], [], int(1e9), "renew") == 0
    assert e["landed"] is True
    monkeypatch.setattr(vt, "send", lambda raw, preds: (False, "nonce too low"))
    monkeypatch.setattr(vt, "chain_nonce", lambda a: 50)   # текст врёт — по цепи не легла
    e2 = {"nonce": 50, "plan": {"calldata": b"\x01", "gas": 100_000}, "hs": ["0x1"], "landed": False}
    v6._resend(_st(), _Acct(), [e2], [], int(1e9), "renew")
    assert e2["landed"] is False


def test_replace_raises_max_fee_too(env, monkeypatch):
    e = {"nonce": 50, "plan": {"calldata": b"\x01", "gas": 100_000}, "max_fee": 10 ** 10}
    _Acct.signed.clear()
    v6._vt_sign_send(_Acct(), e, [], int(1e9), 5_000_000, replace=True)
    assert _Acct.signed[-1]["maxFeePerGas"] >= int(1.2e10)


def test_fallback_skips_spray_when_main_lane_busy(monkeypatch):
    v6._vt_pending.clear()
    monkeypatch.setattr(v6, "_lane", lambda: _Acct())
    assert v6.main_lane_busy() is False
    v6._vt_pending["0xaa"] = {"nonce": 1, "lane": _Acct.address.lower()}
    assert v6.main_lane_busy() is True
    v6._vt_pending.clear()


def test_classify_errors():
    assert vt.classify("replacement transaction underpriced") == "underpriced"
    assert vt.classify("already known") == "known"
    assert vt.classify("nonce too low: next nonce 5") == "nonce_low"
    assert vt.classify("block-number predicate exceeds the maximum validity window of 15 seconds") == "window"
    assert vt.classify("boom") == "other"


def test_vt_cycle_no_nstar_switch_after_unlock(env, monkeypatch):
    st, calls = _cycle_env(monkeypatch, [1000, 1140, 1161], unlocked=True)
    ctx = {"agg": AGG, "latest": 12071, "tip": int(1e9), "ub": 1065, "gas_total": 1_000_000,
           "bal": int(0.0046e18), "use": 0.9}
    v6._vt_cycle(st, _Acct(), [{"nonce": 50, "hs": ["0x1"], "landed": False}], ctx)
    assert "nstar" not in [c[0] for c in calls]


def test_nstar_tip_pct_of_prize():
    # BAL (07.11): 35% от $300 на 1M газа при ETH $3000 = 0.035 ETH / 1M = 35 gwei
    assert v6.nstar_tip_gwei(300.0, 1_000_000, 3000.0) == pytest.approx(35.0)


def test_vt_disabled_before_denim(monkeypatch):
    from services import base_time as bt
    monkeypatch.setattr(config, "V6_VT_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "V6_BATCH_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "MORPHO_V6_CONTRACT_ADDRESS", "0x27c5fA31" + "00" * 16, raising=False)
    monkeypatch.setattr(bt, "denim_on", lambda: False)
    assert v6.vt_enabled() is False
    monkeypatch.setattr(bt, "denim_on", lambda: True)
    assert v6.vt_enabled() is True


def test_vt_small_prize_does_not_take_lane(env, monkeypatch):
    # VTP (прод 05.11 23:02): cbADA $3 держал полосу, tBTC ≈$20k получил vt_busy
    monkeypatch.setattr(config, "V6_VT_MIN_PRIZE_USD", 25.0, raising=False)
    st = _st(plans=1)
    st["prize"] = 3.0
    assert v6._vt_start(st) == "fallback" and env["sent"] == []
    st["prize"] = 19_959.0
    assert v6._vt_start(st) == "sent"


def test_vt_lane_reservation_is_atomic(env, monkeypatch):
    # VTX (прод 05.11 23:08:38.148): две нити в одну мс — вторая не должна встать на ту же полосу
    import threading as th
    gate = th.Barrier(2)
    orig = v6._vt_start_on

    def slow(st, acct):
        gate.wait(timeout=2)                          # обе нити внутри — полоса первой ещё не в _vt_pending
        return orig(st, acct)
    monkeypatch.setattr(v6, "_vt_start_on", slow)
    res = []

    def run(r):
        try:
            res.append(v6._vt_start(_st(round_=r, plans=1)))
        except th.BrokenBarrierError:
            res.append("blocked")
    ts = [th.Thread(target=run, args=(12071,)), th.Thread(target=run, args=(12071,))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(res) == ["blocked", "skip"] or sorted(res) == ["sent", "skip"]
    assert len(env["sent"]) <= 1
    assert not v6._vt_reserved                        # резерв снят


def test_vt_window_error_retries_with_shorter_window(env, monkeypatch):
    # VTW2 (прод 05.11 23:10:39): «exceeds the maximum validity window of 15 seconds» → повтор с окном вдвое короче
    calls = []

    def send(raw, preds):
        calls.append(preds)
        if len(calls) == 1:
            return False, "block-number predicate at index 1 expires too far in the future: exceeds the maximum " \
                          "validity window of 15 seconds"
        return True, "0xok"
    monkeypatch.setattr(vt, "send", send)
    assert v6._vt_start(_st(plans=1)) == "sent"
    assert calls[0][1] == vt.pred_block("<=", 1065) and calls[1][1] == vt.pred_block("<=", 1000 + 65 // 2)
    assert env["watch"][0][1]["ub"] == 1032


# ── VTV (06.11): ставка от приза раунда ────────────────────────────────────────

def test_value_tip_scales_with_prize_within_floor_and_cap():
    # ночь 05.11: cbADA 3709 $834 / 2.058M → 3.68 gwei (0xd926 стоял с 1.41); cbHYPE $273 / 1.04M → 2.39
    assert v6.value_tip_gwei(834, 2_058_000, 2200, 0.02, 1.0, 20.0) == pytest.approx(3.684, rel=1e-3)
    assert v6.value_tip_gwei(273, 1_040_000, 2200, 0.02, 1.0, 20.0) == pytest.approx(2.386, rel=1e-3)
    assert v6.value_tip_gwei(30, 2_000_000, 2200, 0.02, 1.0, 20.0) == 1.0          # мелкий — пол
    assert v6.value_tip_gwei(19_959, 5_101_000, 2200, 0.02, 1.0, 20.0) == 20.0     # крупный — потолок настройки
    assert v6.value_tip_gwei(0, 2_000_000, 2200, 0.02, 1.0, 20.0) == 1.0           # приз неизвестен — пол


def test_vt_start_uses_prize_tip_capped_by_balance(env, monkeypatch):
    from cache import price_cache
    monkeypatch.setattr(price_cache, "get_price", lambda s: 2200.0)
    monkeypatch.setattr(config, "V6_VT_TIP_PCT", 0.02, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_FLOOR_GWEI", 1.0, raising=False)
    monkeypatch.setattr(config, "V6_VT_TIP_GWEI", 20.0, raising=False)
    _Acct.signed.clear()
    st = _st(plans=1)
    st["prize"] = 834.0                                   # 1M газа → 7.58 gwei; баланс 0.0046 держит ≈4.1
    assert v6._vt_start(st) == "sent"
    tip = _Acct.signed[-1]["maxPriorityFeePerGas"] / 1e9
    assert 3.9 < tip < 4.2                                # срезано балансом, а не 1 gwei фикса
    _Acct.signed.clear()
    v6._vt_pending.clear()
    st2 = _st(round_=12072, plans=1)
    st2["prize"] = 30.0
    monkeypatch.setattr(vt, "read_dual_hot", lambda agg, url=None: (12072, 11974))
    assert v6._vt_start(st2) == "sent"
    assert _Acct.signed[-1]["maxPriorityFeePerGas"] == int(1e9)   # мелкий раунд — пол 1 gwei
