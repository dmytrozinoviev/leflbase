"""Золотые векторы слотов агрегаторов (v1 validity_tx / vt2_transmit / mw_vt; цепь 05.11.2026) и разбор событий."""
from eth_abi import encode
from eth_utils import keccak

from oracle import aggregators as A
from tests.unit.fakes import FakeChain, log, word

AGG = "0x05c84a58fe042275b37db038baacd15f410c7bb0"
PROXY = "0x" + "71" * 20


def test_hot_word_and_unlock_predicate():
    # блок 53551146: разлок Atlas 11943 → 11974 (слот 0xD агрегатора Dual, бит 80 — secondary, бит 48 — latest)
    before, after = (11943 << 80) | (11974 << 48) | 0x74330103, (11974 << 80) | (11974 << 48) | 0x74330103
    assert A.hot_rounds(before) == (11974, 11943) and A.hot_rounds(after) == (11974, 11974)
    p = A.unlock_predicate(AGG, 11974)["params"]
    assert p["slot"].endswith("0d") and p["op"] == ">=" and int(p["mask"], 16) == 0xFFFFFFFF << 80
    assert (before & int(p["mask"], 16)) < int(p["value"], 16) <= (after & int(p["mask"], 16))


def test_tx_slot_and_answer_predicates():
    r = 2302
    assert A.tx_slot(r, 12) == int.from_bytes(keccak(r.to_bytes(32, "big") + (12).to_bytes(32, "big")), "big")
    assert A.tx_slot(r, 12) != A.tx_slot(r, 17)                 # OCR2 и Dual — разные карты
    down = A.answer_predicates(AGG, 12, r + 1, 250_000_000, -1)
    assert [p["params"]["op"] for p in down] == [">", "<"]      # записан (≠ 0) и ниже порога
    assert all(int(p["params"]["mask"], 16) == A.U192 for p in down)
    assert A.answer_predicates(AGG, 12, r + 1, 1, +1)[1]["params"]["op"] == ">"


def test_decode_logs():
    ans = -5
    lg = log(AGG, [A.T_ANSWER_UPDATED, word(ans), word(77)], word(1_700_000_000), block=500, tx_idx=3)
    r = A.decode_log(lg)
    assert (r.kind, r.round_id, r.answer, r.updated_at, r.block, r.tx_idx) == ("round", 77, -5, 1_700_000_000, 500, 3)
    assert A.decode_log(log(AGG, [A.T_SECONDARY, word(77)])).kind == "unlock"            # indexed
    u = A.decode_log(log(AGG, [A.T_SECONDARY], word(78)))                                 # или в data
    assert (u.kind, u.round_id) == ("unlock", 78)
    assert A.decode_log(log(AGG, ["0x" + "00" * 32])) is None


def test_decode_transmit_direct_and_forwarded():
    obs = [100, 101, 103, 104, 110]
    report = encode(["uint32", "bytes32", "int192[]", "int192"], [1, b"\0" * 32, obs, 0])
    data = A.SEL_TRANSMIT + encode(["bytes32[3]", "bytes", "bytes32[]", "bytes32[]", "bytes32"],
                                   [[b"\0" * 32] * 3, report, [], [], b"\0" * 32])
    assert A.decode_transmit(AGG, data) == (AGG, 103)                                     # медиана
    fwd = A.SEL_FORWARD + encode(["address", "bytes"], [AGG, data])
    assert A.decode_transmit("0x" + "99" * 20, fwd) == (AGG, 103)
    assert A.decode_transmit(AGG, b"\x12\x34\x56\x78" + b"\0" * 64) is None
    assert A.decode_transmit(AGG, A.SEL_TRANSMIT + b"\x01") is None                       # битая calldata — не исключение


def test_fake_feed_bytecode_shape():
    code = bytes.fromhex(A.fake_feed(-123, 1_700_000_000)[2:])
    assert code[0x39] == 0x5B and code.count((-123).to_bytes(32, "big", signed=True)) == 2   # JUMPDEST и оба возврата
    assert A.override_state({PROXY: 5}, 9) == {PROXY: {"code": A.fake_feed(5, 9)}}


def _chain(kind="ocr2", answer=250_000_000, rnd=2302, slot_answer=None):
    c = FakeChain()
    name = "DualAggregator 1.0.0" if kind == "dual" else "AccessControlledOCR2Aggregator 1.0.0"
    c.view(PROXY, A.S_AGGREGATOR, bytes(12) + bytes.fromhex(AGG[2:]))
    c.view(PROXY, A.S_DECIMALS, word(8))
    c.view(PROXY, A.S_DESCRIPTION, encode(["string"], ["XRP / USD"]))
    c.view(PROXY, A.S_LATEST_ANSWER, word(answer))
    c.view(AGG, A.S_TYPE, encode(["string"], [name]))
    c.view(AGG, A.S_LATEST_ROUND, word(rnd))
    c.view(AGG, A.S_LATEST_ANSWER, word(answer))
    hot, p = A.LAYOUTS[kind]
    c.slots[(AGG, hot)] = (rnd << 48) | ((rnd - 1) << 80 if kind == "dual" else 0)
    c.slots[(AGG, A.tx_slot(rnd, p))] = (7 << 192) | (answer if slot_answer is None else slot_answer)
    return c


async def test_resolve_classifies_and_checks_layout():
    for kind in ("ocr2", "dual"):
        c = _chain(kind)
        f = A.Feeds(c, c.MC)
        assert f.want([PROXY, A.ZERO, ""]) and not f.want([PROXY.upper().replace("0X", "0x")])
        await f.resolve(100)
        fd = f.by_proxy[PROXY]
        assert (fd.agg, fd.kind, fd.decimals, fd.desc, fd.answer, fd.layout_ok, fd.round) == (
            AGG, kind, 8, "XRP / USD", 250_000_000, True, 2302)
        assert f.aggregators() == [AGG] and (fd.secondary == 2301) == (kind == "dual")


async def test_layout_mismatch_is_verdict_rpc_failure_is_not():
    c = _chain("ocr2", slot_answer=1)                           # в слоте не тот ответ → раскладка не та
    assert await A.check_layout(c, AGG, "ocr2", 100) is False
    c = _chain("ocr2")
    c.fail = True
    assert await A.check_layout(c, AGG, "ocr2", 100) is None    # узел не ответил — не вердикт


async def test_proxy_without_aggregator_is_structural():
    c = FakeChain()
    c.view(PROXY, A.S_LATEST_ANSWER, word(5))                   # адаптер без aggregator()
    f = A.Feeds(c, c.MC)
    f.want([PROXY])
    st = await f.resolve(100)
    assert st["structural"] == 1 and f.by_proxy[PROXY].kind == "other" and not f.by_agg


async def test_dual_answer_applies_on_unlock_only():
    c = _chain("dual")
    f = A.Feeds(c, c.MC)
    f.want([PROXY])
    await f.resolve(100)
    r = f.on_log(log(AGG, [A.T_ANSWER_UPDATED, word(240_000_000), word(2303)], word(1)))
    fd = f.by_proxy[PROXY]
    assert r.round_id == 2303 and fd.answer == 250_000_000 and fd.pending == {2303: 240_000_000}
    u = f.on_log(log(AGG, [A.T_SECONDARY, word(2303)]))
    assert u.kind == "unlock" and fd.answer == 240_000_000 and fd.secondary == 2303 and not fd.pending
    assert f.on_log(log("0x" + "ee" * 20, [A.T_ANSWER_UPDATED, word(1), word(1)], word(1))) is None
