"""S1 (15.10): config / rpc (три исхода, фолбэк до вердикта) / sender / wallet / journal / tg."""
import json
import time

import pytest
from eth_account import Account

from core import config, journal, wallet
from core.rpc import FAIL, NEG, OK, Pool, classify_error
from core.sender import Sender
from core.tg import TG, V4Adapter

KEY = "0x" + "11" * 32


# ── config ──────────────────────────────────────────────────────────────────────────────────────
def test_parse_env_strips_trailing_comment_like_dotenv():
    env = config.parse_env(
        "OPERATOR_KEY=0xabc            # оператор: только газ\n"
        "MODE=live                # live | sim\n"
        "# целиком комментарий\n"
        "Q='a # b'   # хвост\n"
        'D="x#y"\n'
        "H=abc#1\n"
        "export E=1\n"
        "EMPTY=\n")
    assert env == {"OPERATOR_KEY": "0xabc", "MODE": "live", "Q": "a # b", "D": "x#y", "H": "abc#1", "E": "1",
                   "EMPTY": ""}


def test_env_example_parses_to_clean_values():
    env = config.parse_env((config.ROOT / ".env.example").read_text())
    assert env["MODE"] == "live" and env["OPERATOR_KEY"] == "" and env["NETWORK"] == "gnosis"


def test_load_gnosis(tmp_path, monkeypatch):
    monkeypatch.delenv("MODE", raising=False)
    e = tmp_path / ".env"
    e.write_text("MODE=sim   # дым\nOPERATOR_KEY=0x11\nTELEGRAM_CHAT_ID=5\n")
    net = config.load("gnosis", e)
    assert net.chain_id == 100 and net.mode == "sim" and net.tag == "lec-gnosis"
    assert net.aave_pool == "0xb50201558B00496A145fE76f7424749556E326D8"
    assert net.tokens["USDCe"].decimals == 6
    assert net.tokens["GNO"].address == "0x9C58BAcC331c9aa871AFD802DB6379a98e80CEdb"     # checksum
    assert net.assets["wstETH"].kind == "ratio"
    assert net.feeds["0xe2cd6230a5168932a7908a97e0a84a5e76ac6854"] == "GNO/USD"
    assert net.competitors["backrunner_0x5640"] == "0x56406c1d"                          # префикс как есть
    assert net.token_by_addr(net.tokens["sDAI"].address.lower()).symbol == "sDAI"
    assert net.liquidator == "0x3175E4B2340E4b19dF0e28a810cB08D8c13c3D7A"                # S5b 16.10


def test_load_rejects_bad_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("MODE", raising=False)
    e = tmp_path / ".env"
    e.write_text("MODE=liev\n")
    with pytest.raises(ValueError, match="MODE"):
        config.load("gnosis", e)


def test_process_env_overrides_file(tmp_path, monkeypatch):
    e = tmp_path / ".env"
    e.write_text("MODE=live\n")
    monkeypatch.setenv("MODE", "sim")
    assert config.load("gnosis", e).mode == "sim"


# ── rpc: три исхода ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("err,want", [
    ({"code": 3, "message": "execution reverted", "data": "0x08c379a0"}, NEG),
    ({"code": -32015, "message": "VM execution error.", "data": "revert: HF"}, NEG),
    ({"code": -32000, "message": "nonce too low"}, NEG),
    ({"code": -32000, "message": "INTERNAL_ERROR: insufficient funds for gas"}, NEG),   # drpc 15.10
    ({"code": -32010, "message": "AlreadyKnown"}, NEG),
    ({"code": -32005, "message": "limit exceeded"}, FAIL),
    ({"code": 429, "message": "Too Many Requests"}, FAIL),
    ({"code": -32601, "message": "the method eth_x does not exist/is not available"}, FAIL),
    ({"code": -32603, "message": "internal error"}, FAIL),
    ({"code": -32000, "message": "header not found"}, FAIL),
])
def test_classify_error(err, want):
    assert classify_error(err) == want


def test_fail_is_not_verdict_fallback_to_next(fake_node):
    bad = fake_node(lambda m, p: ("http", 503))
    rl = fake_node(lambda m, p: ("error", {"code": -32005, "message": "rate limit"}))
    good = fake_node(lambda m, p: ("result", "0x64"))
    pool = Pool([bad.url, rl.url, good.url], "t")
    r = pool.chain_id()
    assert r.status == OK and r.value == 100 and len(r.tried) == 2
    # сбойные ушли в конец очереди: следующий запрос сразу к живому
    good.calls.clear()
    assert pool.chain_id().ok and len(bad.calls) == 1 and len(good.calls) == 1


def test_neg_is_verdict_no_fallback(fake_node):
    rev = fake_node(lambda m, p: ("error", {"code": 3, "message": "execution reverted"}))
    other = fake_node(lambda m, p: ("result", "0x"))
    r = Pool([rev.url, other.url], "t").eth_call("0x" + "00" * 20, b"\x01")
    assert r.status == NEG and other.calls == []


def test_all_fail_is_fail_not_empty(fake_node):
    a = fake_node(lambda m, p: ("garbage", None))
    b = fake_node(lambda m, p: ("sleep", 1.0))
    r = Pool([a.url, b.url], "t", timeout=0.2).block_number()
    assert r.status == FAIL and not r and "разбор" not in r.error and len(r.tried) == 2


def test_eth_call_overrides_shape(fake_node):
    n = fake_node(lambda m, p: ("result", "0x" + "00" * 31 + "2a"))
    st = {"0x" + "ab" * 20: {"code": "0x00"}}
    r = Pool([n.url]).eth_call("0x" + "cd" * 20, b"\x12\x34", 99, state=st, block_ovr={"time": "0x5"})
    assert r.value == b"\x00" * 31 + b"\x2a"
    m, p = n.calls[0]
    assert m == "eth_call" and p[0]["data"] == "0x1234" and p[1] == "0x63" and p[2] == st and p[3] == {"time": "0x5"}
    Pool([n.url]).eth_call("0x" + "cd" * 20, "0x", "latest", block_ovr={"time": "0x5"})
    assert n.calls[1][1][2] == {} and len(n.calls[1][1]) == 4          # blockOverrides без state → пустой state


def test_bad_hex_is_fail(fake_node):
    n = fake_node(lambda m, p: ("result", None))
    assert Pool([n.url]).block_number().status == FAIL


# ── sender ──────────────────────────────────────────────────────────────────────────────────────
def test_broadcast_fanout_and_known(fake_node):
    a = fake_node(lambda m, p: ("result", "0xhash"))
    b = fake_node(lambda m, p: ("error", {"code": -32010, "message": "already known"}))
    c = fake_node(lambda m, p: ("sleep", 3.0))
    rep = Sender(Pool([a.url, b.url, c.url]), timeout=0.3).broadcast(b"\x02\xaa")
    assert rep.ok and rep.first_ack_ms is not None and len(rep.results) == 3
    assert {r.status for r in rep.results} == {OK, NEG, FAIL}
    assert all(cl[1] == ["0x02aa"] for cl in a.calls + b.calls)
    from eth_utils import keccak
    assert rep.tx_hash == "0x" + keccak(b"\x02\xaa").hex()


def test_broadcast_nonce_too_low_flag(fake_node):
    a = fake_node(lambda m, p: ("error", {"code": -32000, "message": "nonce too low"}))
    rep = Sender(Pool([a.url])).broadcast(b"\x02")
    assert not rep.ok and rep.nonce_too_low


# ── wallet ──────────────────────────────────────────────────────────────────────────────────────
def test_coincurve_backend():
    assert wallet.require_coincurve() == "CoinCurveECCBackend"


def test_sign_matches_eth_account_and_is_type2():
    op = wallet.Operator(KEY, 100)
    raw, h = op.sign(to=op.address, data="0x01", nonce=7, gas=21000, max_fee=3, max_prio=2)
    assert raw[0] == 2
    ref = Account.sign_transaction({"type": 2, "chainId": 100, "nonce": 7, "to": op.address, "value": 0,
                                    "gas": 21000, "maxFeePerGas": 3, "maxPriorityFeePerGas": 2,
                                    "data": b"\x01"}, KEY)
    assert raw == bytes(ref.raw_transaction) and h == "0x" + bytes(ref.hash).hex()
    assert op.sign_bench(50) < 2.0


def test_nonce_max_over_nodes_and_failed_node_ignored(fake_node):
    def mk(latest, pending):
        return lambda m, p: ("result", hex(latest if p[1] == "latest" else pending))
    a = fake_node(mk(5, 6))
    b = fake_node(mk(5, 8))
    dead = fake_node(lambda m, p: ("http", 502))
    op = wallet.Operator(KEY, 100)
    seen = op.sync_nonce(Pool([a.url, dead.url]), Pool([b.url]))
    assert op.peek_nonce() == 8 and len(seen) == 4
    assert [op.take_nonce(), op.take_nonce()] == [8, 9]
    op.sync_nonce(Pool([a.url]))                       # цепь отстала от локального — локальный не откатываем
    assert op.peek_nonce() == 10
    op.reset_nonce()
    op.sync_nonce(Pool([a.url]))
    assert op.peek_nonce() == 6


def test_nonce_all_dead_raises(fake_node):
    dead = fake_node(lambda m, p: ("http", 502))
    with pytest.raises(RuntimeError):
        wallet.Operator(KEY, 100).sync_nonce(Pool([dead.url]))


# ── journal ─────────────────────────────────────────────────────────────────────────────────────
def test_journal_roundtrip_and_torn_tail(tmp_path):
    p = tmp_path / "d" / "j.jsonl"
    j = journal.Journal(p)
    j.write("transmit", feed="GNO/USD", raw=b"\x01\x02", users={"b", "a"})
    j.write("shot", n=1)
    j.close()
    with open(p, "a") as f:
        f.write('{"t": 1, "k": "sh')                 # оборванная запись
    recs = list(journal.read(p))
    assert [r["k"] for r in recs] == ["transmit", "shot"]
    assert recs[0]["raw"] == "0x0102" and recs[0]["users"] == ["a", "b"]
    assert [r["n"] for r in journal.read(p, "shot")] == [1]


# ── tg ──────────────────────────────────────────────────────────────────────────────────────────
def test_tg_unconfigured_noop():
    t = TG("", "")
    t.start()
    t.send("x")
    assert t.send_now("x") == (False, "не настроен", 0.0) and t._thread is None


def test_tg_ipv4_adapter_mounted_and_prefix():
    t = TG("tok", "1", tag="lec-gnosis", server="pylnist")
    assert isinstance(t.session().get_adapter("https://api.telegram.org/botX/sendMessage"), V4Adapter)
    assert t.prefix == "[pylnist] [lec-gnosis] "
    assert not isinstance(TG("t", "1", force_ipv4=False).session().get_adapter("https://api.telegram.org/x"),
                          V4Adapter)


# ── RL (30.11): карантин лимита общий для пулов; spread — по кругу ─────────────────────────────
def test_rate_limit_quarantine_shared_across_pools(fake_node):
    from core import rpc as R
    R._RATE_UNTIL.clear()
    rl = fake_node(lambda m, p: ("http", 429))
    good = fake_node(lambda m, p: ("result", "0x64"))
    assert Pool([rl.url, good.url], "a").chain_id().ok
    assert R.rate_limited(rl.url)
    # ДРУГОЙ пул с тем же URL первым — сразу к живому, лимитный не трогаем
    rl.calls.clear()
    assert Pool([rl.url, good.url], "b").chain_id().ok and rl.calls == []
    R._RATE_UNTIL.clear()


def test_rate_limit_from_jsonrpc_error(fake_node):
    from core import rpc as R
    R._RATE_UNTIL.clear()
    rl = fake_node(lambda m, p: ("error", {"code": -32005, "message": "rate limit exceeded"}))
    good = fake_node(lambda m, p: ("result", "0x64"))
    assert Pool([rl.url, good.url], "t").chain_id().ok and R.rate_limited(rl.url)
    R._RATE_UNTIL.clear()


def test_spread_round_robin(fake_node):
    from core import rpc as R
    R._RATE_UNTIL.clear()
    ns = [fake_node(lambda m, p: ("result", "0x64")) for _ in range(3)]
    pool = Pool([n.url for n in ns], "t", spread=True)
    for _ in range(6):
        assert pool.chain_id().ok
    assert [len(n.calls) for n in ns] == [2, 2, 2]
    fixed = Pool([n.url for n in ns], "t")
    for n in ns:
        n.calls.clear()
    for _ in range(3):
        fixed.chain_id()
    assert [len(n.calls) for n in ns] == [3, 0, 0]


def test_address_cap_is_node_fail():
    assert classify_error({"code": -32602, "message": "invalid argument 0: 'address' filter exceeds the maximum of 10 addresses per request"}) == FAIL
    assert classify_error({"code": -32602, "message": "A maximum of 10 addresses is allowed. No limit on topics"}) == FAIL


def test_beyond_head_is_node_fail():
    assert classify_error({"code": -32602, "message": "block range extends beyond current head block: requested 9, head 8"}) == FAIL
