"""S5a: канарейка, проверки настройки контракта (TODO для deploy_gnosis.sh --configure), сверка кода с артефактом —
против локального HTTP-узла с эмуляцией Multicall3. Живая приёмка — репетиция на anvil (docs/s5a_*)."""
import gzip
import json
import subprocess

from eth_abi import decode, encode
from eth_utils import keccak

from adapters.aave_v3 import canary as C
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3 import preflight as P
from core import config
from core.codec import encode_aggregate3
from core.rpc import Pool

_AGG3 = encode_aggregate3([])[:4]
SEL = lambda s: keccak(text=s)[:4]                                     # noqa: E731
U = lambda x: x.to_bytes(32, "big")                                   # noqa: E731
A = lambda a: bytes(12) + bytes.fromhex(a[2:])                        # noqa: E731


def _net(tmp_path):
    (tmp_path / ".env").write_text("MODE=sim\n")
    return config.load("gnosis", env_path=tmp_path / ".env")


def _node(fake_node, answer, extra=None):
    """eth_call: Multicall3 aggregate3 → answer(target, calldata) по подвызовам; иначе answer(to, data) напрямую."""
    def behave(m, p):
        if extra and m in extra:
            return "result", extra[m](p)
        if m == "eth_call":
            to, data = p[0]["to"].lower(), bytes.fromhex(p[0]["data"][2:])
            if data[:4] == _AGG3:
                (sub,) = decode(["(address,bool,bytes)[]"], data[4:])
                out = [(r is not None, r or b"") for r in (answer(t.lower(), cd) for t, _, cd in sub)]
                return "result", "0x" + encode(["(bool,bytes)[]"], [out]).hex()
            r = answer(to, data)
            return ("result", "0x" + r.hex()) if r is not None else ("error", {"code": 3, "message": "execution reverted"})
        return "error", {"code": -32601, "message": "method not found"}
    return fake_node(behave)


def test_canary_shot_is_precheck_only(tmp_path):
    net = _net(tmp_path)
    s = C.shot_for(net, "0x" + "ab" * 20)
    shot, legs = L.decode_liquidate(s.calldata())
    assert shot[5] == L.FLASH_NONE and shot[4] == 0 and shot[6] == 0 and shot[7] == 0 and list(legs) == []
    assert shot[0].lower() == net.tokens["WETH"].address.lower() and shot[1].lower() == net.tokens["GNO"].address.lower()


def test_pick_user_prefers_fewest_reserves(fake_node, tmp_path):
    """Канарейка — позиция с наименьшим числом резервов (газ precheck растёт с ними: 169k vs 330k на anvil), среди
    равных — крупнейший долг; HF < min_hf и долг 0 — не берём."""
    net = _net(tmp_path)
    users = {"0x" + "01" * 20: (5_000e8, 2.0, 0b11),          # 2 бита, $5k
             "0x" + "02" * 20: (90_000e8, 2.0, 0b1111111),    # 7 бит, крупнее, но дороже по газу
             "0x" + "03" * 20: (8_000e8, 1.05, 0b11),          # HF < 1.1
             "0x" + "04" * 20: (0, 99.0, 0b10),                # без долга
             "0x" + "05" * 20: (7_000e8, 3.0, 0b11)}           # 2 бита, $7k — победитель
    snap = tmp_path / "book.json.gz"
    with gzip.open(snap, "wt") as f:
        json.dump({"chain": 100, "borrowers": list(users)}, f)

    def answer(t, cd):
        u = "0x" + cd[16:36].hex()
        debt, hf, cfg = users[u]
        if cd[:4] == C.SEL_UAD:
            return encode(["uint256"] * 6, [0, int(debt), 0, 0, 0, int(hf * 1e18)])
        if cd[:4] == C.SEL_UCFG:
            return U(cfg)
    n = _node(fake_node, answer, {"eth_blockNumber": lambda p: hex(48_000_000)})
    pool = Pool([n.url], "t", timeout=5)
    u, debt, hf = C.pick_user(net, pool, pool, snap=snap)
    assert u.lower() == "0x" + "05" * 20 and debt == 7_000 and hf == 3.0


def test_setup_todo_lists_only_missing(fake_node, tmp_path):
    """--configure шлёт ровно недостающее: оператор, цели Curve / vault, allowance долга → POOL (почти-max — не трогаем)."""
    net = _net(tmp_path)
    v5, op = "0x" + "c5" * 20, "0x" + "0e" * 20
    reserves = [t.address for t in net.tokens.values()][:3]
    targets = P.swap_targets(net)
    assert len(targets) == 3                                          # Curve × 2 + vault sDAI; V3 — по колбэку
    have_tgt = {targets[0].lower(), targets[2].lower()}
    allow = {reserves[0].lower(): L.MAX, reserves[1].lower(): L.MAX - 10 ** 30, reserves[2].lower(): 0}

    def answer(t, cd):
        if t == net.aave_pool.lower() and cd[:4] == SEL("getReservesList()"):
            return encode(["address[]"], [reserves])
        if t == v5[2:] or t == v5:
            if cd[:4] == SEL("operators(address)"):
                return U(0)
            if cd[:4] == SEL("swapTargets(address)"):
                return U(int("0x" + cd[16:36].hex() in have_tgt))
        if cd[:4] == SEL("allowance(address,address)"):
            assert "0x" + cd[16:36].hex() == v5 and "0x" + cd[48:68].hex() == net.aave_pool.lower()
            return U(allow[t])
    n = _node(fake_node, answer)
    todo = P.setup_todo(net, Pool([n.url], "t", timeout=5), v5, op)
    assert todo == [f"setOperator {L.cs(op)}", f"setSwapTarget {L.cs(targets[1])}", f"approveSpender {L.cs(reserves[2])}"]
    # всё настроено → пусто (повторный --configure = 0 tx)
    have_tgt.add(targets[1].lower()); allow[reserves[2].lower()] = L.MAX
    n2 = _node(fake_node, lambda t, cd: U(1) if cd[:4] == SEL("operators(address)") else answer(t, cd))
    assert P.setup_todo(net, Pool([n2.url], "t", timeout=5), v5, op) == []


def test_code_check_matches_artifact_bytewise(fake_node, tmp_path):
    net = _net(tmp_path)
    v5, owner = "0x" + "c5" * 20, "0x" + "0a" * 20
    code = {"v": L.runtime_code(net.aave_pool, "", net.balancer_vault, L.cs(owner))}

    def answer(t, cd):
        return {SEL("owner()"): A(owner), SEL("POOL()"): A(net.aave_pool.lower()),
                SEL("BALANCER()"): A(net.balancer_vault.lower()), SEL("MORPHO()"): U(0)}.get(cd[:4])
    n = _node(fake_node, answer, {"eth_getCode": lambda p: code["v"]})
    pool = Pool([n.url], "t", timeout=5)
    ok, msg = P.code_check(net, pool, v5)
    assert ok, msg
    b = bytearray(bytes.fromhex(code["v"][2:]))
    b[100] ^= 1
    code["v"] = "0x" + b.hex()
    ok, msg = P.code_check(net, pool, v5)
    assert not ok and "≠ артефакт" in msg
    code["v"] = "0x"
    assert not P.code_check(net, pool, v5)[0]


def test_g0_classifies_aggregators():
    good = ["AccessControlledOCR2Aggregator 1.0.0", "AccessControlledOffchainAggregator 4.0.0"]
    bad = ["DualAggregator 1.0.0", "AccessControlledOCR2Aggregator SVR", ""]
    assert all(P.agg_ok(t) for t in good) and not any(P.agg_ok(t) for t in bad)


def test_deploy_script_syntax():
    r = subprocess.run(["bash", "-n", str(config.ROOT / "contracts/scripts/deploy_gnosis.sh")], capture_output=True)
    assert r.returncode == 0, r.stderr
