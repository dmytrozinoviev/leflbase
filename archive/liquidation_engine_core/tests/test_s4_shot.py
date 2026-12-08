"""S4: выстрел — размер по правилам пула, маршруты по графу, кодек AaveLiquidatorV5, Shooter против локального узла."""
from types import SimpleNamespace

from eth_abi import decode, encode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3 import shot as S
from core import config
from core.rpc import Pool
from triggers.chainlink_ocr.decode import Transmit
from triggers.chainlink_ocr.detect import Detection, Hit
from triggers.chainlink_ocr.override import fake_agg

ETH_AGG = "0x89baf01d6e78b1f76922096f711430db2defbba2"


def _net(tmp_path, **env):
    p = tmp_path / "t.env"
    p.write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    net = config.load("gnosis", p)
    net.liquidator = ""          # S4 проверяет виртуальный контракт (до деплоя); с 16.10 в toml — адрес S5b
    return net


def _addr(net, sym):
    return net.tokens[sym].address.lower()


def _reserves(net):
    mk = lambda sym, rid, dec, lt, bonus: H.Reserve(_addr(net, sym), sym, rid, "0x" + f"{rid:02x}" * 20,   # noqa: E731
                                                     "0x" + f"{rid + 16:02x}" * 20, dec, lt - 300, lt, bonus,
                                                     True, False, False, True, 1000)
    rs = [mk("WETH", 0, 18, 8250, 10600), mk("USDCe", 1, 6, 7800, 10500), mk("GNO", 2, 18, 5000, 11000)]
    return {r.asset: r for r in rs}


def _prices(net):
    return {_addr(net, "WETH"): 2000 * 10 ** 8, _addr(net, "USDCe"): 10 ** 8, _addr(net, "GNO"): 100 * 10 ** 8}


def _pos(net, coll, debt, emode=0, user="0x" + "ab" * 20):
    p = H.Position(user, 1, 0, 0, 0, 0, emode)
    p.coll = {_addr(net, s): v for s, v in coll.items()}
    p.debt = {_addr(net, s): v for s, v in debt.items()}
    return p


def _total(net, pos, prices, rs):
    return sum(v * prices[a] // 10 ** rs[a].decimals for a, v in pos.debt.items())


# ── размер ──────────────────────────────────────────────────────────────────────────────────────
def test_plan_close_factor_full_and_collateral_cap(tmp_path):
    net = _net(tmp_path)
    rs, px, W, U = _reserves(net), _prices(net), _addr(net, "WETH"), _addr(net, "USDCe")
    pos = _pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6})
    tot = _total(net, pos, px, rs)
    p = S.plan_pair(pos, int(0.97e18), tot, W, U, px, rs, {})
    assert p.why == "close50" and p.cover == L.MAX and p.debt_amt == 7_500 * 10 ** 6
    assert p.coll_amt == 3_975 * 10 ** 15                         # 3.75 WETH × 1.06
    assert p.seized == p.coll_amt - 225 * 10 ** 14                # доля казны: 10% бонуса 0.225 WETH
    assert p.exp_base == (p.seized * 2000 * 10 ** 8 // 10 ** 18) - 7500 * 10 ** 8 - 375 * 10 ** 6   # − премия флеша 0.05%

    full = S.plan_pair(pos, int(0.94e18), tot, W, U, px, rs, {})   # HF ≤ 0.95 → 100%
    assert full.why == "full" and full.debt_amt == 15_000 * 10 ** 6 and full.cover == L.MAX

    small = _pos(net, {"WETH": 10 ** 18}, {"USDCe": 1_500 * 10 ** 6})   # < $2 000 → 100% и при HF 0.97
    assert S.plan_pair(small, int(0.97e18), 1_500 * 10 ** 8, W, U, px, rs, {}).debt_amt == 1_500 * 10 ** 6

    thin = _pos(net, {"WETH": 5 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6})  # залога не хватает на бонус
    c = S.plan_pair(thin, int(0.5e18), 15_000 * 10 ** 8, W, U, px, rs, {})
    assert c.why == "coll_cap" and c.coll_amt == 5 * 10 ** 18 and abs(c.debt_amt - 9_433_962_264) <= 1


def test_plan_dust_rule_cuts_size_instead_of_revert(tmp_path):
    net = _net(tmp_path)
    rs, px = _reserves(net), _prices(net)
    W, U = _addr(net, "WETH"), _addr(net, "USDCe")
    pos = _pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 2_100 * 10 ** 6, "GNO": 20 * 10 ** 18})   # долг $2 100 + $2 000
    p = S.plan_pair(pos, int(0.97e18), _total(net, pos, px, rs), W, U, px, rs, {})
    # 50% от $4 100 = $2 050 оставили бы $50 долга USDC.e < $1 000 → пул ревертит MUST_NOT_LEAVE_DUST
    assert p.why == "dust" and p.cover == p.debt_amt
    assert (2_100 * 10 ** 6 - p.debt_amt) * 10 ** 8 // 10 ** 6 >= 1_000 * 10 ** 8
    assert p.debt_amt > 1_000 * 10 ** 6


def test_plan_emode_bonus_and_pairs_order(tmp_path):
    net = _net(tmp_path)
    rs, px = _reserves(net), _prices(net)
    W, U, G = _addr(net, "WETH"), _addr(net, "USDCe"), _addr(net, "GNO")
    em = {1: H.EMode(1, 9000, 9300, 10200, 1 << 0, 1 << 1)}          # WETH в категории: бонус 2%
    pos = _pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 1_000 * 10 ** 6}, emode=1)
    p = S.plan_pair(pos, int(0.9e18), 1_000 * 10 ** 8, W, U, px, rs, em)
    assert p.coll_amt == 51 * 10 ** 16                                # 0.5 WETH × 1.02
    pos2 = _pos(net, {"WETH": 10 * 10 ** 18, "GNO": 100 * 10 ** 18}, {"USDCe": 3_000 * 10 ** 6})
    pl = S.plan_pairs(pos2, int(0.9e18), 3_000 * 10 ** 8, px, rs, {})
    assert [(x.coll_sym, x.debt_sym) for x in pl] == [("GNO", "USDCe"), ("WETH", "USDCe")]   # бонус GNO 10% > 6%
    assert S.plan_pair(pos2, int(0.9e18), 1, G, W, px, rs, {}) is None                       # долга WETH нет


# ── маршруты ────────────────────────────────────────────────────────────────────────────────────
def test_routes_graph_hops_and_liquidity_order(tmp_path):
    net = _net(tmp_path)
    g = S.edges(net)
    W, U, D, X = (_addr(net, s) for s in ("WETH", "USDCe", "sDAI", "WXDAI"))
    rs = S.routes(g, W, U, max_hops=4, limit=500)
    labels = [r.names for r in rs]
    assert ("v3_wstETH_WETH_5", "v3_wstETH_sDAI_5", "v3_USDCe_sDAI_1") in labels          # путь GA победителя
    assert len(rs[0].hops) == min(len(r.hops) for r in rs)
    assert all(len(set(r.names)) == len(r.names) for r in rs)
    red = S.routes(g, D, X, 1)[0].hops[0]
    dep = S.routes(g, X, D, 1)[0].hops[0]
    vault = net.tokens["sDAI"].address
    assert (red.kind, red.target, red.token_out) == (L.HOP_ERC4626, vault, net.tokens["WXDAI"].address)   # redeem
    assert (dep.kind, dep.target, dep.token_out) == (L.HOP_ERC4626, vault, vault)                         # deposit
    c_fw = [r for r in S.routes(g, U, D, 1) if r.names == ("curve_USDCe_sDAI",)][0].hops[0]
    c_bw = [r for r in S.routes(g, D, U, 1) if r.names == ("curve_USDCe_sDAI",)][0].hops[0]
    assert decode(["int128", "int128"], c_fw.data) == (0, 1) and decode(["int128", "int128"], c_bw.data) == (1, 0)
    assert S.routes(g, W, W) == [S.Route((), ())]
    # ликвидность: пул без денег отпадает; путь, который держит размер, — раньше более короткого тонкого
    cap = {f"{n}>{_addr(net, s)}": 1e6 for n, p in net.pools.items() for s in (p.a, p.b)}
    cap["v3_GNO_USDCe_30>" + U] = 0.0
    cap["v3_wstETH_sDAI_5>" + D] = 500.0
    rr = S.routes(g, W, U, 4, 50, cap, size_usd=10_000)
    assert rr and all("v3_GNO_USDCe_30" not in r.names for r in rr)
    necks = [min(cap.get(f"{n}>{h.token_out.lower()}", 0) for n, h in zip(r.names, r.hops)) for r in rr]
    first_thin = next(i for i, n in enumerate(necks) if n < 10_000)
    assert all(n >= 10_000 for n in necks[:first_thin]) and all(n < 10_000 for n in necks[first_thin:])
    assert set(S.swap_targets(net)) == {p.address for p in net.pools.values() if p.kind in ("curve", "erc4626")}


# ── контракт ────────────────────────────────────────────────────────────────────────────────────
def test_runtime_code_immutables_and_slots(tmp_path):
    net = _net(tmp_path)
    a = L.artifact()
    owner = "0x" + "77" * 20
    code = bytes.fromhex(L.runtime_code(net.aave_pool, "", net.balancer_vault, owner)[2:])
    base = bytes.fromhex(a["deployed"][2:])
    assert len(code) == len(base)
    want = {"POOL": net.aave_pool, "MORPHO": "0x0", "BALANCER": net.balancer_vault, "owner": owner}
    touched = set()
    for name, starts in a["immutables"].items():
        for st in starts:
            assert int.from_bytes(code[st:st + 32], "big") == int(want[name], 16)
            touched |= set(range(st, st + 32))
    assert all(code[i] == base[i] for i in range(len(code)) if i not in touched)
    op = "0x" + "0" * 39 + "1"
    assert L.map_slot(op, 0) == "0x" + keccak(bytes(31) + b"\x01" + bytes(32)).hex()
    st = L.virtual_state(net, op, ["0x" + "22" * 20])[L.VIRTUAL]
    assert len(st["stateDiff"]) == 2 and st["code"].startswith("0x")


def test_shot_calldata_probe_and_reverts():
    s = L.Shot("0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20, L.MAX, 10 ** 9, L.FLASH_POOL, 5, 77,
               [[L.Hop(L.HOP_V3, "0x" + "44" * 20, "0x" + "22" * 20)]])
    shot, legs = L.decode_liquidate(s.calldata())
    assert shot[3] == L.MAX and shot[6] == 5 and shot[7] == 77 and legs[0][0] == 0 and legs[0][1][0][0] == 0
    assert L.decode_liquidate(s.calldata(L.PROBE))[0][6] == L.PROBE
    err = L.SEL_PROFIT_TOO_LOW + encode(["uint256", "uint256"], [1_000, L.PROBE + 800])
    assert L.probe_profit(err) == 200
    assert L.probe_profit(L.SEL_PROFIT_TOO_LOW + encode(["uint256", "uint256"], [0, L.PROBE + 800])) == -800
    assert L.probe_profit(L.SEL_PROFIT_TOO_LOW + encode(["uint256", "uint256"], [1, 5])) is None   # не проба
    hx = "0x" + err.hex()
    for e in ({"code": 3, "message": "execution reverted", "data": hx},           # anvil / geth
              {"code": -32015, "message": "VM execution error.", "data": "Reverted " + hx},   # Nethermind
              {"code": -32000, "message": "x", "data": {"data": hx}}):
        assert L.revert_data(e) == err
    assert L.describe_revert(keccak(text="BadHop()")[:4]) == "BadHop"
    assert L.describe_revert(keccak(text="Error(string)")[:4] + encode(["string"], ["BAL#528"])) == "Error: BAL#528"
    lg = [{"address": L.VIRTUAL, "topics": [L.EV_LIQUIDATED], "data": "0x" + encode(["uint256"] * 3, [1, 2, 3]).hex()}]
    assert L.parse_logs(lg, L.VIRTUAL) == {"liquidated": (1, 2, 3)}


# ── Shooter против локального узла ──────────────────────────────────────────────────────────────
_AGG3 = keccak(text="aggregate3((address,bool,bytes)[])")[:4]


class _Book:
    def __init__(self, net, positions):
        self.reserves, self.emodes, self.base_unit = _reserves(net), {}, 10 ** 8
        self.positions = {p.user: p for p in positions}


class _Op:
    address = "0x" + "0e" * 20

    def __init__(self):
        self.n, self.signed = 100, []

    def take_nonce(self):
        self.n += 1
        return self.n - 1

    def sign(self, **kw):
        self.signed.append(kw)
        return b"\x02raw", "0x" + f"{kw['nonce']:064x}"

    def reset_nonce(self):
        pass


class _Sender:
    def __init__(self):
        self.sent = []

    def broadcast(self, raw):
        self.sent.append(raw)
        return SimpleNamespace(ok=True, nonce_too_low=False, summary=lambda: {"ok": True})


def _sim_node(fake_node, profit_of, log, fail=False):
    """aggregate3 (снимок ликвидности) — богатые пулы; liquidate — ProfitTooLow(profit_of(shot, legs)) или 503."""
    def behave(m, p):
        if m != "eth_call":
            return "error", {"code": -32601, "message": "method not found"}
        tx = p[0]
        data = bytes.fromhex(tx["data"][2:])
        if data[:4] == _AGG3:
            (sub,) = decode(["(address,bool,bytes)[]"], data[4:])
            return "result", "0x" + encode(["(bool,bytes)[]"], [[(True, (10 ** 30).to_bytes(32, "big"))] * len(sub)]).hex()
        if fail:
            return "http", 503
        shot, legs = decode(["(address,address,address,uint256,uint256,uint8,uint256,uint256)",
                             "(uint256,(uint8,address,address,bytes)[])[]"], data[4:])
        log.append((tx, p[1], p[2] if len(p) > 2 else None, p[3] if len(p) > 3 else None, shot, legs))
        r = profit_of(shot, legs)
        if r is None:
            return "error", {"code": 3, "message": "execution reverted",
                             "data": "0x" + (keccak(text="SwapFailed()")[:4]).hex()}
        owed = shot[4] * 10005 // 10000
        got = owed + r
        err = L.SEL_PROFIT_TOO_LOW + encode(["uint256", "uint256"], [got, owed + shot[6]])
        return "error", {"code": 3, "message": "execution reverted", "data": "0x" + err.hex()}
    return fake_node(behave)


def _det(net, users, hf=int(0.97e18), debt_base=15_000 * 10 ** 8, price=1_500_000_000):
    tr = Transmit("0x" + "aa" * 32, ETH_AGG, 190_000_000_000, 10, "ocr2", 3, price)
    return Detection(48_000_001, 1_800_000_005, [tr], hits=[Hit(u, hf, int(1.01e18), 0, debt_base) for u in users],
                     prices=_prices(net), t_seen=0)


def test_shooter_picks_best_route_gas_eq_transmit_and_nonces(fake_node, tmp_path):
    net = _net(tmp_path, MODE="live")
    u1, u2 = "0x" + "a1" * 20, "0x" + "a2" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u1),
                       _pos(net, {"WETH": 2 * 10 ** 18}, {"USDCe": 3_000 * 10 ** 6}, user=u2)])
    log = []
    # профит: путь через curve_USDCe_sDAI — лучший; размер u1 больше → профит больше
    def profit_of(shot, legs):
        names = [h[1].lower() for leg in legs for h in leg[1]]
        best = net.pools["curve_USDCe_sDAI"].address.lower() in names
        return (300 if best else 100) * 10 ** 6 * (2 if shot[2].lower() == u1 else 1)
    node = _sim_node(fake_node, profit_of, log)
    op, snd = _Op(), _Sender()
    liq = "0x" + "c0" * 20
    sh = S.Shooter(net, book, operator=op, sender=snd, pool=Pool([node.url], "sim", timeout=3), log=lambda m: None,
                   liquidator=L.cs(liq))
    outs = sh.on_detection(_det(net, [u2, u1]))
    o1, o2 = sorted(outs, key=lambda o: o.user != u1)
    assert o1.verdict == o2.verdict == "shot" and o1.sent and o2.sent and len(snd.sent) == 2
    assert "curve_USDCe_sDAI" in o1.best.route.names and abs(o1.best.usd - 600) < 1e-6
    tx, block, state, bo, shot, _ = log[0]
    assert block == hex(48_000_000) and tx["from"] == op.address and tx["to"].lower() == liq
    assert ETH_AGG in state and liq not in {k.lower() for k in state}                        # контракт развёрнут: без кода
    assert state[ETH_AGG]["code"] == fake_agg(190_000_000_000, 1_800_000_005)
    assert bo == {"number": hex(48_000_001), "time": hex(1_800_000_005)} and shot[6] == L.PROBE
    k1, k2 = op.signed                                                          # крупный — первым nonce
    assert k1["nonce"] == 100 and k2["nonce"] == 101 and o1.nonce == 100
    assert k1["max_fee"] == k1["max_prio"] == 1_500_000_000                     # δ = 0: цена transmit
    assert k1["to"] == L.cs(liq) and k1["gas"] == min(net.gas_limit, sh.gas_base + sh.gas_hop * len(o1.best.route.hops))
    sent_shot, _ = L.decode_liquidate(k1["data"])
    assert sent_shot[6] == int(600 * 10 ** 6 * 0.3) and sent_shot[7] == 1_800_000_005 + 10   # minProfit, deadline
    assert sent_shot[4] == int(7_500 * 10 ** 6 * 1.001) + 1                     # флеш = долг close50 × запас
    again = sh.on_detection(_det(net, [u1]))                                     # тот же pn — дубль, без отправки
    assert again[0].verdict == "dup" and len(snd.sent) == 2


def test_shooter_sim_mode_virtual_contract_blind_and_no_route(fake_node, tmp_path):
    net = _net(tmp_path)                                                         # MODE=sim, контракта нет
    u = "0x" + "a1" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u)])
    log = []
    node = _sim_node(fake_node, lambda s, l: 50 * 10 ** 6, log)
    sh = S.Shooter(net, book, pool=Pool([node.url], "sim", timeout=3), log=lambda m: None)
    o = sh.on_detection(_det(net, [u]))[0]
    assert o.verdict == "shot" and not o.sent and not o.tx and sh.target == L.VIRTUAL
    tx, _, state, _, _, _ = log[0]
    assert tx["to"].lower() == L.VIRTUAL and state[L.VIRTUAL]["code"].startswith("0x")       # виртуальный контракт
    assert len(state[L.VIRTUAL]["stateDiff"]) == 1 + len(S.swap_targets(net))

    # все симуляции — реверт: вердикт «нет пути», не стреляем
    node2 = _sim_node(fake_node, lambda s, l: None, [])
    sh2 = S.Shooter(net, book, pool=Pool([node2.url], "sim", timeout=3), log=lambda m: None)
    o2 = sh2.on_detection(_det(net, [u]))[0]
    assert o2.verdict == "no_route" and o2.best is None and all(s.status == "revert" for s in o2.sims)
    assert any("SwapFailed" in s.err for s in o2.sims)

    # сбой узлов на всех симуляциях — не вердикт: выстрел вслепую коротким путём, minProfit от плана
    node3 = _sim_node(fake_node, None, [], fail=True)
    net3 = _net(tmp_path, MODE="live")
    op, snd = _Op(), _Sender()
    sh3 = S.Shooter(net3, book, operator=op, sender=snd, pool=Pool([node3.url], "sim", timeout=3, cooldown_s=0),
                    log=lambda m: None, liquidator=L.cs("0x" + "c0" * 20))
    o3 = sh3.on_detection(_det(net, [u]))[0]
    assert o3.blind and o3.verdict == "shot" and o3.sent and len(snd.sent) == 1
    assert o3.best.shot.min_profit == int(o3.best.plan.exp_base * 10 ** 6 // 10 ** 8 * 0.3)
    assert o3.best.route.hops == S.routes(sh3.graph, o3.best.plan.coll, o3.best.plan.debt, sh3.max_hops, sh3.max_routes,
                                         sh3.cap, sh3.usd(o3.best.plan.coll, o3.best.plan.seized, _prices(net)))[0].hops


def test_shooter_second_wave_sizes_when_exit_thin(fake_node, tmp_path):
    net = _net(tmp_path)
    u = "0x" + "a1" * 20
    book = _Book(net, [_pos(net, {"WETH": 10 * 10 ** 18}, {"USDCe": 15_000 * 10 ** 6}, user=u)])
    # выход держит ≈ $2 000: при размере больше — убыток, растущий с размером
    def profit_of(shot, legs):
        debt = shot[4] / 1.001 / 10 ** 6
        return int((0.05 * debt - max(0.0, debt - 2_000) * 0.2) * 10 ** 6)
    node = _sim_node(fake_node, profit_of, [])
    sh = S.Shooter(net, book, pool=Pool([node.url], "sim", timeout=3), log=lambda m: None)
    o = sh.on_detection(_det(net, [u]))[0]
    assert o.verdict == "shot" and o.best.plan.why in ("close50", "full") and o.best.shot.debt_to_cover != L.MAX
    assert o.best.plan.debt_amt < 7_500 * 10 ** 6 and o.best.usd > 0
