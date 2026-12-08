"""S8 (17.10): быстрый путь — HF под ценой transmit локально (опорные цены, eth_call — сверка после решения) и
выстрел вслепую при позднем transmit (без симуляции). Против локального HTTP-узла, без живой цепи."""
import time

from eth_abi import encode

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3 import shot as S
from core.rpc import Pool
from tests.test_s3_trigger import ETH, GNO, _mc_node, _tr
from tests.test_s4_shot import _Op, _Sender, _addr, _det, _net, _pos, _prices, _reserves, _sim_node
from triggers.chainlink_ocr import detect as D

USDC_AGG = "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2"
DAI_AGG = "0xe034125d3c8cccaff97f498f166ff98cd839ee4c"
USDC_ADAPTER = "0x1450c4be9dd66889cddab77e5947b6166acbfae2"
DAI_ADAPTER = "0x7443afe82986d7475cea0c5b04c6f1581fdace87"


class _Book:
    def __init__(self, net, positions, block=99):
        self.reserves, self.emodes, self.base_unit = _reserves(net), {}, 10 ** 8
        self.positions = {p.user: p for p in positions}
        self.block = block
        self.prices = _prices(net)
        for p in positions:                                      # HF книги = локальный при опорных ценах
            p.coll_base, p.debt_base, p.hf = H.local_account(p, self.reserves, self.emodes, self.prices)

    def candidates(self):
        return sorted(self.positions.values(), key=lambda p: p.hf)


def _ref(net, block=99, **px):
    prices = {**_prices(net), _addr(net, "wstETH"): 2400 * 10 ** 8, **px}
    return D.Ref(block, prices, {ETH: 2000 * 10 ** 8, GNO: 100 * 10 ** 8, USDC_AGG: 100_010_000, DAI_AGG: 10 ** 8},
                 {USDC_ADAPTER: 104_000_000, DAI_ADAPTER: 104_000_000})


# ── цены AaveOracle под transmit ───────────────────────────────────────────────────────────────
def test_new_prices_adapter_formulas(tmp_path):
    net = _net(tmp_path)
    det = D.Detector(net, _Book(net, []), log=lambda m: None)
    ref = _ref(net)
    out = det.new_prices([_tr(ETH, 1700 * 10 ** 8, 2), _tr(ETH, 1800 * 10 ** 8, 7), _tr(USDC_AGG, 105_000_000, 3)], ref)
    assert out[_addr(net, "WETH")] == 1800 * 10 ** 8                          # direct: ответ (последний по idx)
    assert out[_addr(net, "wstETH")] == 2160 * 10 ** 8                        # ratio: курс 1.2 сохраняется
    assert out[_addr(net, "USDCe")] == 104_000_000                            # stable: min(ответ, cap)
    assert out[_addr(net, "GNO")] == 100 * 10 ** 8                            # фид не двигался — опорная
    assert det.new_prices([_tr(USDC_AGG, 99_000_000, 1)], ref)[_addr(net, "USDCe")] == 99_000_000


def test_refresh_ref_one_multicall(fake_node, tmp_path):
    net = _net(tmp_path)
    log = []
    ans = {ETH: 2000 * 10 ** 8, GNO: 100 * 10 ** 8, USDC_AGG: 10 ** 8, DAI_AGG: 10 ** 8,
           "0x0593d34ecb0b490551b8104f93735084b3e1fa49": 116 * 10 ** 6}

    det = D.Detector(net, _Book(net, []), log=lambda m: None)
    adapters = {a.adapter for a in det.amap.values()}
    proxy_of = {a.adapter: a.aggregator for a in det.amap.values() if a.kind == "direct"}   # direct: адаптер = прокси
    proxy_of.update({"0x" + "f1" * 20: ETH, "0x" + "f2" * 20: DAI_AGG, "0x" + "f3" * 20: USDC_AGG})

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return (7).to_bytes(32, "big")
        if target in ans:                                                     # агрегатор OCR2 закрыт доступом
            return None
        if target in proxy_of and cd == D.enc_latest_answer():
            return encode(["int256"], [ans[proxy_of[target]]])
        if cd == D.enc_base_to_usd():                                         # ratio: wstETH → ETH, sDAI → DAI
            return encode(["address"], ["0x" + ("f1" if target == "0x8ee42ba520ca106294163fb8b1ffe9c6fba35507"
                                                else "f2") * 20])
        if cd == D.enc_asset_to_usd():                                        # stable: WXDAI → DAI, USDC → USDC
            return encode(["address"], ["0x" + ("f2" if target == DAI_ADAPTER else "f3") * 20])
        assert target in adapters and cd == D.enc_price_cap()
        return encode(["int256"], [104_000_000])
    node = _mc_node(fake_node, answer, log)
    det.ref_pool = Pool([node.url], "ref", timeout=2)
    ref = det.refresh_ref(123)
    assert len(log) == 2 and log[-1][0] == hex(123) and ref.block == 123     # прокси (раз) + опорные
    det.refresh_ref(124)
    assert len(log) == 3                                                      # прокси из кеша
    assert set(ref.prices) == set(_reserves(net)) and set(ref.prices.values()) == {7}
    assert ref.answers == ans and ref.caps == {USDC_ADAPTER: 104_000_000, DAI_ADAPTER: 104_000_000}


# ── локальный HF → выстрел до eth_call; сверка после ────────────────────────────────────────────
def test_local_detect_shoots_before_eth_call_then_verify(fake_node, tmp_path):
    net = _net(tmp_path)
    u1, u2, u3 = "0x" + "a1" * 20, "0x" + "a2" * 20, "0x" + "a3" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u1),     # HF 1.10 → 0.99
                       _pos(net, {"WETH": 20 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u2),     # 2.2 → 1.98
                       _pos(net, {"GNO": 400 * 10 ** 18}, {"USDCe": 19_000 * 10 ** 6}, user=u3)])    # 1.05, ETH ни при чём
    log = []
    pool_hf = {u1: None, u2: int(1.98e18), u3: int(0.999e18)}                 # u3: пул видит < 1 (лок — нет)

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return (10 ** 8).to_bytes(32, "big")
        user = "0x" + cd[16:36].hex()
        return encode(["uint256"] * 6, [5 * 10 ** 10, 4 * 10 ** 10, 0, 8000, 7500, pool_hf[user]])
    node = _mc_node(fake_node, answer, log)
    det = D.Detector(net, book, pool=Pool([node.url], "d", timeout=2), log=lambda m: None)
    got = []
    det.on_hits = got.append
    det.ref = _ref(net, block=99)
    trs = [_tr(ETH, 1800 * 10 ** 8, 3)]
    d = det.detect(100, 1_800_000_000, trs, t_seen=time.time())
    assert d.mode == "local" and log == [] and got == [d]                     # решение без единого eth_call
    want = H.local_account(book.positions[u1], book.reserves, {}, det.new_prices(trs, det.ref))[2]
    assert [h.user for h in d.hits] == [u1] and d.hits[0].hf == want < H.WAD
    assert d.prices[_addr(net, "WETH")] == 1800 * 10 ** 8 and d.ref_block == 99 and d.ms_local < 50

    pool_hf[u1] = want                                                        # пул = локальный до wei
    new = det.verify(d)
    assert len(log) == 1 and log[0][0] == hex(99)                             # eth_call уже после решения
    assert [h.user for h in new] == [u3] and d.local_miss == [u3] and len(got) == 2 and got[1].hits[0].user == u3
    assert d.hf_pred[u1] == want and d.local_err is not None and d.local_err > 0     # u3: 1.05 лок против 0.999
    assert det.stats["local_miss"] == 1 and not d.local_fp


def test_local_falls_back_to_eth_call_when_ref_stale_or_off(fake_node, tmp_path):
    net = _net(tmp_path)
    u1 = "0x" + "a1" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u1)])
    log = []

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return (10 ** 8).to_bytes(32, "big")
        return encode(["uint256"] * 6, [5 * 10 ** 10, 4 * 10 ** 10, 0, 8000, 7500, int(0.99e18)])
    node = _mc_node(fake_node, answer, log)
    det = D.Detector(net, book, pool=Pool([node.url], "d", timeout=2), log=lambda m: None)
    det.ref = _ref(net, block=90)                                             # pn − 1 − 2 = 97 > 90 → старый
    d = det.detect(100, 1_800_000_000, [_tr(ETH, 1800 * 10 ** 8, 3)], t_seen=0)
    assert d.mode == "call" and len(log) == 1 and [h.user for h in d.hits] == [u1]
    assert det.verify(d) == [] and len(log) == 1                              # сверка только для локального
    det.ref, det.local_on = _ref(net, block=99), False
    assert det.detect(101, 1_800_000_005, [_tr(ETH, 1800 * 10 ** 8, 3)], t_seen=0).mode == "call"


# ── поздний transmit: без симуляции ─────────────────────────────────────────────────────────────
def test_late_transmit_blind_shot_skips_simulation(fake_node, tmp_path):
    net = _net(tmp_path, MODE="live")
    u = "0x" + "a1" * 20
    book = type("B", (), {})()
    book.reserves, book.emodes, book.base_unit = _reserves(net), {}, 10 ** 8
    book.positions = {u: _pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u)}
    log = []
    node = _sim_node(fake_node, lambda s, l: 50 * 10 ** 6, log)
    op, snd = _Op(), _Sender()
    sh = S.Shooter(net, book, operator=op, sender=snd, pool=Pool([node.url], "sim", timeout=3), log=lambda m: None,
                   liquidator=L.cs("0x" + "c0" * 20))
    assert sh.blind_late_s == 4.3
    d = _det(net, [u])
    d.ts = int(time.time() - 4.6) + 5                                         # родитель ≈ 4.6 с назад → фаза ≥ 4.3
    o = sh.on_detection(d)[0]
    assert o.late and o.blind and o.verdict == "shot" and o.sent and log == []        # ни симуляции, ни снимка
    assert o.best is o.sims[0] and o.best.shot.min_profit == int(o.best.plan.exp_base * 10 ** 6 // 10 ** 8 * 0.3)

    d2 = _det(net, [u])
    d2.pn, d2.ts = d2.pn + 1, int(time.time() - 1.0) + 5                      # ранний → симуляция как раньше
    o2 = sh.on_detection(d2)[0]
    assert not o2.late and not o2.blind and o2.verdict == "shot" and log

    d3 = _det(net, [u])                                                       # реплей (ts в прошлом на часы) — симулируем
    d3.pn, d3.ts = d3.pn + 2, int(time.time()) - 3600
    n = len(log)
    assert not sh.on_detection(d3)[0].late and len(log) > n
