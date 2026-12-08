"""S3 (16.10): триггер — декодер на истории и на живых forward-transmit, классификация, override, опрос pending,
обнаружение и фиды с цепи против локального HTTP-узла (Multicall3 эмулируется по calldata)."""
import gzip
import json
from pathlib import Path

from eth_abi import decode, encode

from adapters.aave_v3 import hf as H
from core import config
from core.codec import encode_aggregate3, make_call_encoder
from core.rpc import FAIL, Pool, classify_error
from triggers.chainlink_ocr import decode as D
from triggers.chainlink_ocr import feeds as F
from triggers.chainlink_ocr.detect import Detector
from triggers.chainlink_ocr.override import block_overrides, build_state, fake_agg
from triggers.chainlink_ocr.pending import PendingWatcher

FX = Path(__file__).parent / "fixtures"
POOL = "0xb50201558b00496a145fe76f7424749556e326d8"
MC = "0xca11bde05977b3631167028862be2a173976ca11"
ETH = "0x89baf01d6e78b1f76922096f711430db2defbba2"
GNO = "0xe2cd6230a5168932a7908a97e0a84a5e76ac6854"


def _net(tmp_path):
    return config.load("gnosis", tmp_path / "none.env")


def _live():
    return json.loads((FX / "s3_live_transmits.json").read_text())


# ── декодер ─────────────────────────────────────────────────────────────────────────────────────
def test_decode_history_ocr1_equals_answer_updated():
    """465 transmit из блоков b0 событий года (OCR1, прямой вызов агрегатора): цена = AnswerUpdated до wei."""
    ev = json.load(gzip.open(FX / "s3_g11_events.json.gz", "rt"))
    n = ok = other = 0
    for e in ev:
        for t in e["txs"]:
            truth = e["answers"].get(t["hash"].lower())
            if not truth:
                continue
            d = D.decode_transmit(t["to"], t["input"])
            if D.any_agg(t) is None:                  # не-OCR апдейт (селектор 2831fff3) — не transmit
                other += 1
                assert d is None
                continue
            n += 1
            ok += d is not None and d[0] == truth[0] and d[1] == truth[1]
    assert n == 464 and ok == n and other == 1


def test_decode_live_forward_ocr2_and_classify(tmp_path):
    """Нынешний формат: forward(агрегатор, OCR2) от forwarder-контракта — 16 transmit всех 5 фидов Aave."""
    feeds = set(_net(tmp_path).feeds)
    ours = [t for t in _live() if t["cls"] == "ours"]
    assert len({t["log_agg"] for t in ours}) == 5
    for t in ours:
        assert t["input"][2:10] == D.FORWARD and t["to"].lower() not in feeds      # to — forwarder, не агрегатор
        assert D.transmit_agg(t, feeds) == t["log_agg"] == D.any_agg(t)
        agg, ans, n_obs, ver = D.decode_transmit(t["to"], t["input"])
        assert (agg, ans, ver) == (t["log_agg"], t["log_answer"], "ocr2") and n_obs >= 3
        tr = D.from_tx(t, 7, 10 ** 9, feeds)
        assert tr.aggregator == agg and tr.answer == ans and tr.idx == 7 and tr.price > 0


def test_classify_foreign_and_non_transmit(tmp_path):
    feeds = set(_net(tmp_path).feeds)
    for t in _live():
        if t["cls"] == "ocr":
            assert D.transmit_agg(t, feeds) is None and D.any_agg(t) == t["log_agg"]
            assert D.from_tx(t, 0, 0, feeds) is None
        if t["cls"] == "other":
            assert D.any_agg(t) is None and D.transmit_agg(t, feeds) is None
    plain = {"hash": "0x1", "to": ETH, "input": "0xa9059cbb" + "00" * 64}
    assert D.transmit_agg(plain, feeds) == ETH            # адресат-агрегатор узнаём по to …
    assert D.from_tx(plain, 0, 0, feeds) is None          # … но не transmit — не триггер
    fw_other = {"to": "0x" + "11" * 20, "input": "0x" + D.FORWARD + "00" * 12 + "22" * 20}
    assert D.transmit_agg(fw_other, feeds) is None


def test_eff_price_legacy_and_1559():
    assert D.eff_price({"gasPrice": hex(1500)}, 1000) == 1500
    t2 = {"type": "0x2", "maxFeePerGas": hex(5000), "maxPriorityFeePerGas": hex(300), "gasPrice": hex(1)}
    assert D.eff_price(t2, 1000) == 1300 and D.eff_price(t2, 4900) == 5000


# ── override ────────────────────────────────────────────────────────────────────────────────────
def _tr(agg, ans, idx, h=None):
    return D.Transmit(h or f"0x{idx:064x}", agg, ans, 4, "ocr2", idx, 10 ** 9)


def test_build_state_all_feeds_last_wins():
    st = build_state([_tr(GNO, 300, 5), _tr(ETH, 2000, 9), _tr(ETH, 1999, 3)], 1_800_000_000)
    assert set(st) == {ETH, GNO}
    assert st[ETH]["code"] == fake_agg(2000, 1_800_000_000)          # idx 9 позже idx 3
    assert st[GNO]["code"] == fake_agg(300, 1_800_000_000)
    assert block_overrides(101, 1_800_000_005) == {"number": "0x65", "time": hex(1_800_000_005)}
    code = fake_agg(-5, 7)                                           # знаковое int256 — без исключения
    assert code.startswith("0x60003560e01c") and (-5).to_bytes(32, "big", signed=True).hex() in code


def test_node_limitations_are_fail_not_verdict():
    err = {"code": -32701, "message": "Please specify an address in your request or, to remove restrictions, ..."}
    assert classify_error(err) == FAIL
    assert classify_error({"code": -32000, "message": "unknown block"}) == FAIL      # узел ещё без родителя
    assert classify_error({"code": -32000, "message": "execution reverted"}) != FAIL


def test_parent_ts_falls_back_to_pending_node(fake_node, tmp_path):
    """Узел чтения ещё не видел pn − 1 (null) → берём у узла pending; не пропускаем группу."""
    import dataclasses
    lag = fake_node(lambda m, p: ("result", None))
    pend = fake_node(lambda m, p: ("result", {"number": p[0], "timestamp": hex(1_800_000_000)}))
    net = dataclasses.replace(_net(tmp_path), rpc_pending=[pend.url])
    w = PendingWatcher(net, lambda *a: None, log=lambda m: None, head=Pool([lag.url], "h", timeout=2))
    assert w.parent_ts(101) == 1_800_000_000 and w.heads[100] == 1_800_000_000


# ── опрос pending: группы, дедуп, тень ───────────────────────────────────────────────────────────
def _block(pn, txs, base=10 ** 8):
    return {"number": hex(pn), "baseFeePerGas": hex(base), "transactions": txs}


def test_watcher_groups_dedup_carry_and_shadow(tmp_path):
    net = _net(tmp_path)
    live = _live()
    eth = next(t for t in live if t["cls"] == "ours" and t["log_agg"] == ETH)
    gno = next(t for t in live if t["cls"] == "ours" and t["log_agg"] == GNO)
    foreign = next(t for t in live if t["cls"] == "ocr")
    junk = {"hash": "0x" + "ab" * 32, "to": "0x" + "33" * 20, "input": "0x"}
    shadow = []
    w = PendingWatcher(net, lambda *a: None, log=lambda m: None, shadow=lambda *a: shadow.append(a))
    w.shadow_exec.submit = lambda fn, *a: fn(*a)                       # синхронно
    w.heads[99] = 1_800_000_000

    g = w.handle("n1", _block(100, [junk, eth]), 10.0)
    assert [x.hash for x in g] == [eth["hash"].lower()] and g[0].idx == 1
    assert w.handle("n1", _block(100, [junk, eth]), 10.4) is None     # тот же снимок — не новость
    assert w.handle("n2", _block(100, [eth, junk]), 10.5) is None     # другой узел, другой порядок — не новость
    assert w.seen_by[eth["hash"].lower()] == {"n1": 10.0, "n2": 10.5} and w.stats["first"] == {"n1": 1}
    g = w.handle("n2", _block(100, [eth, gno, foreign]), 11.0)       # второй фид в том же блоке → группа из двух
    assert {x.aggregator for x in g} == {ETH, GNO}
    assert len(shadow) == 1 and shadow[0][2].aggregator == foreign["log_agg"]
    g = w.handle("n1", _block(101, [eth]), 15.0)                      # не влез в 100 → пересчёт на 101
    assert [x.aggregator for x in g] == [ETH]
    assert w.seen_pn[eth["hash"].lower()] == 100 and w.seen_pn[junk["hash"]] == 100   # полнота: любой tx
    w.handle("n1", _block(101, [eth, foreign]), 15.4)
    assert len(shadow) == 1                                           # тень — один раз на хеш
    assert w.stats["transmits"] == 2 and w.stats["decode_err"] == 0


# ── эмуляция Multicall3 на локальном узле ───────────────────────────────────────────────────────
_AGG3 = encode_aggregate3([])[:4].hex()


def _mc_node(fake_node, answer, calls_log):
    """eth_call → aggregate3: answer(target, calldata, state, block_ovr, block) → bytes | None (подвызов упал)."""
    def behave(m, p):
        if m == "eth_call":
            tx, block = p[0], p[1]
            state = p[2] if len(p) > 2 else None
            bo = p[3] if len(p) > 3 else None
            calls_log.append((block, state, bo))
            data = bytes.fromhex(tx["data"][2:])
            assert data[:4].hex() == _AGG3
            (sub,) = decode(["(address,bool,bytes)[]"], data[4:])
            out = []
            for target, _, cd in sub:
                r = answer(target.lower(), cd, state, bo, block)
                out.append((r is not None, r or b""))
            return "result", "0x" + encode(["(bool,bytes)[]"], [out]).hex()
        if m == "eth_getBlockByNumber":
            return "result", {"number": p[0], "timestamp": hex(1_800_000_000)}
        return "error", {"code": -32601, "message": "method not found"}
    return fake_node(behave)


class _Book:
    def __init__(self, users):
        self.users = users

    def candidates(self):
        return [H.Position(u, 1, h, 10 ** 10, 10 ** 10, 0, 0) for u, h in self.users]


def test_detector_override_params_hits_and_failure(fake_node, tmp_path):
    net = _net(tmp_path)
    u1, u2 = "0x" + "a1" * 20, "0x" + "a2" * 20
    log = []

    def answer(target, cd, state, bo, block):
        assert target == POOL
        user = "0x" + cd[16:36].hex()
        hf = int(0.98e18) if (state and ETH in state and user == u1) else int(1.05e18)
        return encode(["uint256"] * 6, [5 * 10 ** 10, 4 * 10 ** 10, 0, 8000, 7500, hf])

    node = _mc_node(fake_node, answer, log)
    det = Detector(net, _Book([(u1, int(1.01e18)), (u2, int(1.2e18))]), pool=Pool([node.url], "d", timeout=2),
                   log=lambda m: None)
    got = []
    det.on_hits = got.append
    d = det.detect(48_000_001, 1_800_000_000, [_tr(ETH, 190_000_000_000, 3)], t_seen=0)
    block, state, bo = log[-1]
    assert block == hex(48_000_000)                                    # родитель pending
    assert set(state) == {ETH} and state[ETH]["code"] == fake_agg(190_000_000_000, 1_800_000_005)
    assert bo == {"number": hex(48_000_001), "time": hex(1_800_000_005)}  # ts родителя + block_s
    assert [h.user for h in d.hits] == [u1] and d.hits[0].hf_book == int(1.01e18) and got == [d]
    assert d.n_cands == 2 and abs(d.hf_min - 0.98) < 1e-12 and not d.err

    dead = fake_node(lambda m, p: ("http", 503))                      # сбой ≠ «никого»: err, без попаданий
    det2 = Detector(net, _Book([(u1, int(1.01e18))]), pool=Pool([dead.url], "d", timeout=2, cooldown_s=0),
                    log=lambda m: None, on_hits=got.append)
    d2 = det2.detect(48_000_001, 1_800_000_000, [_tr(ETH, 1, 3)], t_seen=0)
    assert d2.err and not d2.hits and det2.stats["errors"] == 1 and len(got) == 1


# ── фиды с цепи ─────────────────────────────────────────────────────────────────────────────────
def test_feed_set_resolves_proxy_capo_and_fixed(fake_node, tmp_path):
    """direct: источник = прокси (aggregator()); CAPO ratio: BASE_TO_USD → прокси; stable: ASSET_TO_USD → прокси;
    GHO — фикс. цена, агрегатора нет. Смена агрегатора за прокси меняет набор (урок 30.07.2026)."""
    net = _net(tmp_path)
    weth, wst, gho = "0x" + "e1" * 20, "0x" + "e2" * 20, "0x" + "e3" * 20
    proxy, capo, fixed = "0x" + "c1" * 20, "0x" + "c2" * 20, "0x" + "c3" * 20
    agg_now = {"agg": ETH}
    sel = {make_call_encoder(s)()[:4]: s for s in
           ("aggregator()", "BASE_TO_USD_AGGREGATOR()", "ASSET_TO_USD_AGGREGATOR()")}
    src = {weth: proxy, wst: capo, gho: fixed}
    a32 = lambda a: encode(["address"], [a])                          # noqa: E731

    def answer(target, cd, state, bo, block):
        if target == net.aave_oracle.lower():
            return a32(src["0x" + cd[16:36].hex()])
        s = sel.get(cd[:4])
        if target == proxy and s == "aggregator()":
            return a32(agg_now["agg"])
        if target == capo and s == "BASE_TO_USD_AGGREGATOR()":
            return a32(proxy)
        return None                                                    # нет такой функции — подвызов упал

    node = _mc_node(fake_node, answer, [])
    pool = Pool([node.url], "f", timeout=2)
    r = F.resolve(pool, MC, net.aave_oracle, [weth, wst, gho], "latest")
    assert r == {weth: ETH, wst: ETH, gho: None}
    agg_now["agg"] = GNO
    assert F.resolve(pool, MC, net.aave_oracle, [weth, wst, gho], "latest")[wst] == GNO
