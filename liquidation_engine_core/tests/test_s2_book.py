"""S2 (15.10): книга Aave V3 — формула HF ревизии 11 на реальных позициях, разбор конфигов, слежение по блокам."""
import json
from pathlib import Path

from eth_utils import keccak

from adapters.aave_v3 import book as B
from adapters.aave_v3 import hf as H
from core import config
from core.rpc import Pool

FX = Path(__file__).parent / "fixtures" / "s2_aave_gnosis_positions.json"
POOL = "0xb50201558b00496a145fe76f7424749556e326d8"
CONF = "0x7304979ec9e4eaa0273b6a037a31c4e9e5a75d16"
ATOK = "0x" + "a1" * 20


def _fx():
    d = json.loads(FX.read_text())
    res = {a: H.Reserve(**r) for a, r in d["reserves"].items()}
    em = {int(k): H.EMode(**v) for k, v in d["emodes"].items()}
    pos = [H.Position(**dict(p, hf=int(p["hf"]))) for p in d["positions"]]
    return res, em, {a: int(v) for a, v in d["prices"].items()}, pos


# ── математика ──────────────────────────────────────────────────────────────────────────────────
def test_local_hf_equals_pool_on_real_positions():
    res, em, px, pos = _fx()
    assert len(pos) == 40 and sum(1 for p in pos if p.emode) >= 15
    for p in pos:
        coll, debt, hf = H.local_account(p, res, em, px)
        assert (coll, debt) == (p.coll_base, p.debt_base), p.user
        assert hf == p.hf, p.user                     # ревизия 11: точно, без округления среднего LT


def test_old_rounded_avg_lt_formula_would_miss():
    """Формула 3.0–3.3 (целый средний LT) на тех же позициях расходится — фикстура это различает."""
    res, em, px, pos = _fx()
    miss = 0
    for p in pos:
        e = em.get(p.emode)
        c = lt = 0
        for a, bal in p.coll.items():
            r = res[a]
            v = bal * px[a] // 10 ** r.decimals
            c += v
            lt += v * (e.lt if e and e.is_coll(r.id) else r.lt)
        miss += H.wad_div(H.percent_mul(c, lt // c), p.debt_base) != p.hf
    assert miss > 0


def test_emode_bonus_and_lt():
    res, em, _, pos = _fx()
    p = next(p for p in pos if p.emode and any(em[p.emode].is_coll(res[a].id) for a in p.coll))
    a = next(a for a in p.coll if em[p.emode].is_coll(res[a].id))
    assert H.liq_bonus(p, a, res, em) == em[p.emode].bonus
    p0 = next(p for p in pos if not p.emode)
    a0 = next(iter(p0.coll))
    assert H.liq_bonus(p0, a0, res, em) == res[a0].bonus


def test_parse_reserve_config_bits():
    cfg = 8000 | 8250 << 16 | 10500 << 32 | 18 << 48 | 1 << 56 | 1 << 58 | 1 << 60 | 1000 << 152
    c = H.parse_reserve_config(cfg)
    assert c == {"ltv": 8000, "lt": 8250, "bonus": 10500, "decimals": 18, "active": True, "frozen": False,
                 "borrowing": True, "paused": True, "liq_fee": 1000}


def test_user_config_bits():
    cfg = 0b1110       # резерв 0: только залог; резерв 1: долг + залог
    assert H.is_collateral(cfg, 0) and not H.is_borrowing(cfg, 0)
    assert H.is_collateral(cfg, 1) and H.is_borrowing(cfg, 1)


# ── логи ────────────────────────────────────────────────────────────────────────────────────────
def _bloom(addrs):
    b = bytearray(256)
    for a in addrs:
        h = keccak(bytes.fromhex(a[2:]))
        for i in (0, 2, 4):
            bit = ((h[i] << 8) | h[i + 1]) & 2047
            b[255 - bit // 8] |= 1 << (bit % 8)
    return "0x" + b.hex()


def test_bloom_and_topic_addr():
    bl = _bloom([POOL])
    assert B.bloom_has(bl, POOL) and not B.bloom_has(bl, CONF)
    assert B.topic_addr("0x" + "0" * 24 + "ab" * 20) == "0x" + "ab" * 20
    assert B.topic_addr("0x" + "ff" * 32) is None
    assert B.topic_addr("0x" + "0" * 64) is None
    assert B.BORROW == "0xb3d084820fb1a9decffb176436bd02558d15fac9b0ddfed8c465bc7359d7dce0"


# ── слежение по блокам против локального узла ──────────────────────────────────────────────────
def _t(a):
    return "0x" + "0" * 24 + a[2:]


class Chain:
    """Цепь для FakeNode: блоки по номеру, логи по хешу; сценарии сбоев."""

    def __init__(self):
        self.blocks = {}
        self.logs = {}
        self.head = 0
        self.fail_logs = set()      # хеши, на которые узел отвечает сбоем
        self.empty_logs = set()     # хеши, на которые узел отвечает [] (тихая потеря)

    def add(self, n, logs=(), parent=None, bloom_addrs=None):
        h = "0x%064x" % (n * 1000 + len(self.blocks))
        ph = parent or (self.blocks[n - 1]["hash"] if n - 1 in self.blocks else "0x" + "00" * 32)
        addrs = bloom_addrs if bloom_addrs is not None else {x["address"] for x in logs}
        self.blocks[n] = {"number": hex(n), "hash": h, "parentHash": ph, "logsBloom": _bloom(addrs)}
        self.logs[h] = list(logs)
        self.head = max(self.head, n)
        return h

    def behave(self, m, p):
        if m == "eth_blockNumber":
            return "result", hex(self.head)
        if m == "eth_getBlockByNumber":
            return "result", self.blocks.get(int(p[0], 16))
        if m == "eth_getLogs":
            h = p[0]["blockHash"]
            if h in self.fail_logs:
                return "http", 503
            return "result", [] if h in self.empty_logs else self.logs[h]
        return "error", {"code": -32601, "message": "method not found"}


def _book(urls, tmp_path):
    net = config.load("gnosis", tmp_path / "none.env")
    b = B.Book(net, read=Pool(urls, "read", timeout=2, cooldown_s=0), logs=Pool(urls, "logs", timeout=2, cooldown_s=0),
               snap_path=tmp_path / "book.json.gz", log=lambda m: None)
    b.configurator = CONF
    b._watch_addrs = [POOL, CONF, ATOK]
    b.refreshed = []
    b.refresh = lambda users, block, prices=None: b.refreshed.append((block, set(users))) or len(users)
    b.load_reserves = lambda block: b.refreshed.append((block, "reserves"))
    b.full_refresh = lambda block: b.refreshed.append((block, "full"))
    b.scan_borrowers = lambda lo, hi: b.refreshed.append(((lo, hi), "scan")) or set()
    b._t_full = b._t_reserves = float("inf")          # периодика не мешает тесту
    return b


def _start(b, c, n):
    b.block, b.hash = n, c.blocks[n]["hash"]
    b.stats["first_block"] = n


def test_follow_new_borrower_dirty_users_and_configurator(fake_node, tmp_path):
    c = Chain()
    u_old, u_new, u_other = "0x" + "11" * 20, "0x" + "22" * 20, "0x" + "33" * 20
    c.add(100)
    c.add(101, [{"address": POOL, "topics": [B.BORROW, _t(ATOK), _t(u_new), "0x" + "0" * 64]},
                {"address": ATOK, "topics": ["0x" + "dd" * 32, _t(u_old), _t(u_other)]}])
    c.add(102, [{"address": CONF, "topics": ["0x" + "ee" * 32, _t(ATOK)]}])
    c.add(103)
    n = fake_node(c.behave)
    b = _book([n.url], tmp_path)
    b.borrowers = {u_old}
    _start(b, c, 100)
    assert b.step() == 3
    assert b.block == 103 and b.skipped() == 0 and b.stats["followed"] == 3
    assert u_new in b.borrowers and u_other not in b.borrowers   # u_other не брал в долг — не трекаем
    assert (101, {u_old, u_new}) in b.refreshed
    assert (102, "reserves") in b.refreshed


def test_failed_logs_do_not_advance_then_recover(fake_node, tmp_path):
    c = Chain()
    c.add(100)
    h = c.add(101, [{"address": POOL, "topics": [B.BORROW, _t(ATOK), _t("0x" + "44" * 20), "0x" + "0" * 64]}])
    c.add(102)
    c.fail_logs.add(h)
    n = fake_node(c.behave)
    b = _book([n.url], tmp_path)
    _start(b, c, 100)
    assert b.step() == 0 and b.block == 100          # блок 101 не обработан — стоим, не перескакиваем
    c.fail_logs.clear()
    assert b.step() == 2 and b.block == 102 and b.skipped() == 0
    assert "0x" + "44" * 20 in b.borrowers


def test_silent_empty_logs_rechecked_on_all_nodes(fake_node, tmp_path):
    """Узел 1 молча отдал [] при блуме с адресом пула → спросили всех, логи взяли у узла 2."""
    u = "0x" + "55" * 20
    lg = [{"address": POOL, "topics": [B.BORROW, _t(ATOK), _t(u), "0x" + "0" * 64]}]
    c1, c2 = Chain(), Chain()
    for c in (c1, c2):
        c.add(100)
        c.add(101, lg)
    c1.empty_logs.add(c1.blocks[101]["hash"])
    n1, n2 = fake_node(c1.behave), fake_node(c2.behave)
    b = _book([n1.url, n2.url], tmp_path)
    _start(b, c1, 100)
    assert b.step() == 1
    assert u in b.borrowers and b.stats["bloom_rechecks"] == 1 and b.stats["bloom_recovered"] == 1


def test_bloom_false_positive_accepts_empty(fake_node, tmp_path):
    c = Chain()
    c.add(100)
    c.add(101, [], bloom_addrs={POOL})                # блум «есть», логов нет ни у кого
    n = fake_node(c.behave)
    b = _book([n.url], tmp_path)
    _start(b, c, 100)
    assert b.step() == 1 and b.stats["bloom_rechecks"] == 1 and b.block == 101
    assert b.stats["bloom_recovered"] == 0               # ложный блум — не «тихая потеря»


def test_reorg_rescans_and_full_refresh(fake_node, tmp_path):
    c = Chain()
    c.add(100)
    c.add(101, parent="0x" + "99" * 32)              # родитель не наш блок 100
    n = fake_node(c.behave)
    b = _book([n.url], tmp_path)
    _start(b, c, 100)
    assert b.step() == 1
    assert b.stats["reorgs"] == 1 and b.block == 101 and b.skipped() == 0
    assert ((100 - B.REORG_DEPTH, 101), "scan") in b.refreshed and (101, "full") in b.refreshed


def test_big_gap_catches_up_by_range(fake_node, tmp_path):
    c = Chain()
    for i in range(100, 200):
        c.add(i)
    n = fake_node(c.behave)
    b = _book([n.url], tmp_path)
    _start(b, c, 100)
    b.step()
    assert b.block == 199 and b.skipped() == 0 and b.stats["followed"] == 0
    assert ((101, 199), "scan") in b.refreshed and (199, "full") in b.refreshed


# ── окна Borrow ─────────────────────────────────────────────────────────────────────────────────
def test_scan_borrowers_splits_failed_and_capped_windows(fake_node, tmp_path):
    seen = []

    def behave(m, p):
        f = p[0]
        lo, hi = int(f["fromBlock"], 16), int(f["toBlock"], 16)
        seen.append((lo, hi))
        if hi - lo >= 500:
            return "error", {"code": -32005, "message": "query returned more than 10000 results"}
        if lo <= 1000 <= hi and hi - lo >= 50:
            return "result", [{"topics": [B.BORROW, _t(ATOK), _t("0x" + "77" * 20)]}] * B.LOG_CAP   # «обрезано»
        if lo <= 1000 <= hi:
            return "result", [{"topics": [B.BORROW, _t(ATOK), _t("0x" + "66" * 20)]}]
        return "result", []

    n = fake_node(behave)
    net = config.load("gnosis", tmp_path / "none.env")
    b = B.Book(net, read=Pool([n.url], "r", timeout=2), logs=Pool([n.url], "l", timeout=2, cooldown_s=0),
               snap_path=tmp_path / "s.json.gz", log=lambda m: None)
    b.logs_window = 2000
    users = b.scan_borrowers(1, 3999, workers=1)
    assert users == {"0x" + "66" * 20}
    covered = sorted(x for x in seen if x[1] - x[0] < 500 and not (x[0] <= 1000 <= x[1] and x[1] - x[0] >= 50))
    # каждое число 1..3999 покрыто ровно одним принятым окном
    pts = [0] * 4000
    for lo, hi in covered:
        for x in range(lo, hi + 1):
            pts[x] += 1
    assert pts[1:] == [1] * 3999


def test_snapshot_roundtrip_and_foreign_ignored(tmp_path):
    net = config.load("gnosis", tmp_path / "none.env")
    b = B.Book(net, read=Pool(["http://127.0.0.1:9"], "r"), logs=Pool(["http://127.0.0.1:9"], "l"),
               snap_path=tmp_path / "book.json.gz", log=lambda m: None)
    b.borrowers, b.block, b.hash = {"0x" + "12" * 20}, 555, "0xab"
    b.save_snapshot()
    d = b._load_snapshot()
    assert d["block"] == 555 and d["borrowers"] == ["0x" + "12" * 20]
    b.pool_addr = "0x" + "00" * 19 + "01"
    assert b._load_snapshot() is None


def test_block_logs_retries_block_not_found(fake_node, tmp_path, monkeypatch):
    """NF (24.10): заголовок пришёл раньше, чем узлы logs увидели блок — короткий повтор, не BookError."""
    calls = []

    def behave(method, params):
        calls.append(method)
        if method == "eth_getLogs" and len(calls) == 1:
            return "error", {"code": -32001, "message": "block not found: hash 0xab"}
        return "result", []

    n = fake_node(behave)
    net = config.load("gnosis", tmp_path / "none.env")
    b = B.Book(net, read=Pool([n.url], "r", timeout=2), logs=Pool([n.url], "l", timeout=2, cooldown_s=0),
               snap_path=tmp_path / "s.json.gz", log=lambda m: None)
    monkeypatch.setattr(B, "_NF_SLEEP_S", 0.0)
    assert b._block_logs({"hash": "0xab", "number": "0x10", "logsBloom": "0x" + "00" * 256}) == []
    assert b.stats["logs_nf_retry"] == 1 and calls.count("eth_getLogs") == 2
