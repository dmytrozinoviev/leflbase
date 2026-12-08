"""BR15 (2026-10-08, каскад 04:20 UTC): первые живые выстрелы le-base — дефекты своего движка.

BR15a: откат SVR_SHOT «я верхний?» + reset шёл двумя вызовами — снайпер на той же полосе брал nonce
       между ними → дыра (op 0x3F41272b: откатан 2, бэкраны 3/4 застряли). Атомарный release_if_top +
       резерв полос снайпера (SVR_SHOT_LANE_RESERVE).
BR15b: квитанция — отказ узла (403 publicnode) считался «tx не дошла»; все 4 выстрела receipt_timeout,
       две были в блоке. RECEIPT_ROTATE_ON_ERROR: следующий узел в пределах бюджета.
BR15c: confirm в каскаде — 429 на тех же узлах, что ест фон → skip confirm_rpc на $10.7k.
       MORPHO_CONFIRM_RESERVED_URLS: выделенный узел первым на каждом confirm."""
from __future__ import annotations

import time

import pytest
from eth_account import Account

import config
from cache import operator_pool as op_pool
from services import receipt_collector as rc
from workers import morpho_gate as mg
from workers import sniper_loop, svr_shot


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(config, "NONCE_SAFE_RESYNC", True, raising=False)
    svr_shot._shots.clear()
    yield
    svr_shot._shots.clear()


def _op(nonce):
    acct = Account.create()
    op_pool.register(acct, nonce)
    return acct


def _entry(op, borrower, key):
    n = op_pool.allocate_nonce_for(op)
    e = {"borrower": borrower, "operator": op, "nonce": n, "status": "signed", "key": key,
         "record": {}, "t_send": 0.0}
    svr_shot._shots.setdefault(key, {"asset": key[0], "round": key[1], "n_star": 1,
                                     "unlocked": True, "borrowers": [], "live": []})
    svr_shot._shots[key]["live"].append(e)
    svr_shot._shots[key]["borrowers"].append(borrower)
    return e


# ── BR15a: nonce ──────────────────────────────────────────────────────────────

def test_release_if_top_is_atomic_and_refuses_under_neighbour():
    op = _op(2)
    a, b = op_pool.allocate_nonce_for(op), op_pool.allocate_nonce_for(op)     # 2, 3
    assert not op_pool.release_if_top_for(op, a)          # над 2 стоит 3 — нельзя
    assert op_pool.release_if_top_for(op, b)
    assert op_pool.release_if_top_for(op, a)
    assert op_pool.get_nonce_for_address(op.address) == 2


def test_replay_0810_sniper_takes_nonce_between_check_and_release(monkeypatch):
    """04:21:03–04: SVR_SHOT 2 (0xcE19) и 3 (0x9ba0) на 0x3F41272b; откат 3, снайпер берёт 3, откат 2."""
    op = _op(2)
    e2 = _entry(op, "0xcE19Ea1E", ("cbXRP", 1615))
    e3 = _entry(op, "0x9ba0F69E", ("cbXRP", 1615))
    assert svr_shot._release(e3, "unlocked")
    sniper_nonce = op_pool.allocate_nonce_for(op)          # бэкран 0x67f3 — nonce 3
    assert sniper_nonce == 3
    assert not svr_shot._release(e2, "unlocked")           # подпёрт снайпером — не откатываем
    assert e2["status"] == "signed"                        # уйдёт в свой t_send, дыры нет
    assert op_pool.get_nonce_for_address(op.address) == 4
    assert op_pool._registry[op.address.lower()].free_count() == 0


def test_lane_reserve_skips_lane_with_signed_shot(monkeypatch, capsys):
    busy, idle = _op(2), _op(0)
    _entry(busy, "0xcE19Ea1E", ("cbXRP", 1615))
    monkeypatch.setattr(config, "SVR_SHOT_LANE_RESERVE", False)
    assert sniper_loop._lane_reserve([busy, idle]) == [busy, idle]
    assert "would_avoid held=1/2" in capsys.readouterr().out
    sniper_loop._lane_reserve_log_ts[0] = 0.0
    monkeypatch.setattr(config, "SVR_SHOT_LANE_RESERVE", True)
    assert sniper_loop._lane_reserve([busy, idle]) == [idle]
    assert "avoid held=1/2" in capsys.readouterr().out


def test_lane_reserve_all_busy_keeps_pool(monkeypatch):
    monkeypatch.setattr(config, "SVR_SHOT_LANE_RESERVE", True)
    a, b = _op(0), _op(0)
    _entry(a, "0x01", ("cbXRP", 1))
    _entry(b, "0x02", ("cbXRP", 1))
    assert sniper_loop._lane_reserve([a, b]) == [a, b]


def test_lane_reserve_ignores_sent_and_released():
    op = _op(0)
    e = _entry(op, "0x01", ("cbXRP", 1))
    e["status"] = "sent"
    assert svr_shot.held_operator_addresses() == set()


# ── BR15b: квитанции ─────────────────────────────────────────────────────────

class _HTTP403(Exception):
    pass


class _W3:
    def __init__(self, name, outcome, log):
        self.name, self.outcome, self.log = name, outcome, log
        self.eth = self

    def wait_for_transaction_receipt(self, h, timeout):
        self.log.append(self.name)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_receipt_node_error_rotates_within_budget(monkeypatch):
    log = []
    monkeypatch.setattr(config, "RECEIPT_ROTATE_ON_ERROR", True)
    monkeypatch.setattr(rc, "_receipt_urls", lambda: ["publicnode", "blastapi"])
    monkeypatch.setattr(rc, "_get_receipt_w3",
                        lambda timeout=6, rotate=False: _W3("blastapi", {"status": 1}, log))
    rec, w3 = rc._wait_receipt(_W3("publicnode", _HTTP403("403 Forbidden"), log), b"\x00", "0xdabf5514")
    assert rec == {"status": 1} and w3.name == "blastapi" and log == ["publicnode", "blastapi"]
    assert rc._hot_receipt_w3[0] is w3
    rc._hot_receipt_w3[0] = None


def test_receipt_off_keeps_old_behaviour(monkeypatch):
    monkeypatch.setattr(config, "RECEIPT_ROTATE_ON_ERROR", False)
    with pytest.raises(_HTTP403):
        rc._wait_receipt(_W3("publicnode", _HTTP403("403"), []), b"\x00", "0xdabf5514")


def test_receipt_real_timeout_is_not_rotated(monkeypatch):
    from web3.exceptions import TimeExhausted
    monkeypatch.setattr(config, "RECEIPT_ROTATE_ON_ERROR", True)
    monkeypatch.setattr(rc, "_get_receipt_w3", lambda **k: pytest.fail("ротация на таймауте"))
    with pytest.raises(TimeExhausted):
        rc._wait_receipt(_W3("publicnode", TimeExhausted("5s"), []), b"\x00", "0xc5884932")


def test_receipt_all_nodes_fail_ends_by_budget(monkeypatch):
    from web3.exceptions import TimeExhausted
    monkeypatch.setattr(config, "RECEIPT_ROTATE_ON_ERROR", True)
    monkeypatch.setattr(config, "RECEIPT_WAIT_SEC", 0.3)
    monkeypatch.setattr(rc, "_receipt_urls", lambda: ["a", "b"])
    monkeypatch.setattr(rc, "_get_receipt_w3",
                        lambda timeout=6, rotate=False: _W3("x", _HTTP403("403"), []))
    with pytest.raises(TimeExhausted):
        rc._wait_receipt(_W3("a", _HTTP403("403"), []), b"\x00", "0xcab66104")
    rc._hot_receipt_w3[0] = None


# ── BR15c: выделенный узел confirm ────────────────────────────────────────────

class _Node:
    def __init__(self, name, verdict=True):
        self.name, self.verdict, self.calls = name, verdict, 0

    def confirm_liquidatable(self, borrower, record, block_tag=None):
        self.calls += 1
        if self.verdict is None:
            raise RuntimeError("429 Too Many Requests")
        return (self.verdict, 1, {"hf": 0.99, "oracle_price": 1})


def _confirm_env(monkeypatch, nodes, reserved):
    monkeypatch.setattr(mg, "_get_confirm_fetchers", lambda: [(n.name, n, None) for n in nodes])
    monkeypatch.setattr(mg, "_reserved_names", set(reserved))
    monkeypatch.setattr(mg, "_CONFIRM_SPREAD_N", 4)
    monkeypatch.setattr(mg, "_CONFIRM_MAX_ENDPOINTS", 2)
    monkeypatch.setattr(mg, "_shadow_submit", lambda fn: fn(), raising=False)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_FRESH_GUARD", False, raising=False)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_NEG_CONFIRM", False, raising=False)
    monkeypatch.setattr(mg, "_resv_day", {"day": "", "req": 0, "capped": False})
    mg._rest_rr[0] = 0


def test_reserved_node_is_first_on_every_confirm(monkeypatch):
    ankr = _Node("Ankr")
    free = [_Node(n, None) for n in ("publicnode", "dRPC", "dRPC-key", "Tenderly")]
    _confirm_env(monkeypatch, free + [ankr], ["Ankr"])
    for _ in range(4):
        v, _p, _s, src = mg._confirm_sync("0xf1BC87Ff", {})
        assert v is True and src == "Ankr"
    assert ankr.calls == 4 and all(n.calls == 0 for n in free)


def test_reserved_node_down_falls_back_to_rotated_free(monkeypatch):
    ankr = _Node("Ankr", None)
    free = [_Node(n) for n in ("publicnode", "dRPC")]
    _confirm_env(monkeypatch, [ankr] + free, ["Ankr"])
    srcs = [mg._confirm_sync("0xf1BC87Ff", {})[3] for _ in range(2)]
    assert srcs == ["publicnode", "dRPC"] and ankr.calls == 2


def test_reserved_parse_bypasses_host_quarantine_only(monkeypatch):
    url = "https://rpc.ankr.com/base/k"
    assert mg._parse_confirm_override(f"Ankr={url}") == []                 # хост в карантине
    assert mg._parse_confirm_override(f"Ankr={url}", host_quarantine=False) == [("Ankr", url)]
    monkeypatch.setattr(config, "_DEAD_RPC_URLS", {url})
    assert mg._parse_confirm_override(f"Ankr={url}", host_quarantine=False) == []


def test_reserved_daily_cap_drops_node_and_alerts_once(monkeypatch):
    sent = []
    from tg import notifier
    monkeypatch.setattr(notifier, "send_direct", lambda t, chat_id=None: sent.append(t))
    ankr = _Node("Ankr")
    free = [_Node(n) for n in ("publicnode", "dRPC")]
    _confirm_env(monkeypatch, free + [ankr], ["Ankr"])
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 3, raising=False)
    srcs = [mg._confirm_sync("0xf1BC87Ff", {})[3] for _ in range(6)]
    assert srcs[:3] == ["Ankr"] * 3 and "Ankr" not in srcs[3:]
    assert ankr.calls == 3 and len(sent) == 1
    st = mg.get_reserved_stats()
    assert st["req_today"] == 3 and st["cap"] == 3 and st["capped"] is True


def test_reserved_cap_resets_on_new_utc_day(monkeypatch):
    ankr = _Node("Ankr")
    _confirm_env(monkeypatch, [_Node("publicnode"), ankr], ["Ankr"])
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 1, raising=False)
    monkeypatch.setattr(mg, "_resv_day", {"day": "2026-10-07", "req": 1, "capped": True})
    assert mg._confirm_sync("0xf1BC87Ff", {})[3] == "Ankr"
    assert mg.get_reserved_stats()["req_today"] == 1


def test_reserved_cap_zero_is_unlimited(monkeypatch):
    ankr = _Node("Ankr")
    _confirm_env(monkeypatch, [_Node("publicnode"), ankr], ["Ankr"])
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 0, raising=False)
    for _ in range(5):
        assert mg._confirm_sync("0xf1BC87Ff", {})[3] == "Ankr"


# ── BR15d: незабранные исключения широкой отправки ─────────────────────────────

def test_broadcast_neighbours_of_winner_exceptions_retrieved(monkeypatch):
    import asyncio, gc
    from workers import sniper_broadcast as sb
    urls = [f"https://n{i}.example/rpc" for i in range(8)]

    async def fake_send(session, url, raw_tx):
        await asyncio.sleep(0.01)
        if url == urls[3]:
            return "0xabc"
        raise ValueError("RPC error: already known")

    monkeypatch.setattr(sb, "_send_http_aio", fake_send)
    monkeypatch.setattr(sb, "_BROADCAST_URLS_PRIMARY", urls)
    monkeypatch.setattr(sb, "_BROADCAST_URLS_FALLBACK", [])
    monkeypatch.setattr(sb, "_aio_http_sessions", {u: object() for u in urls})
    monkeypatch.setattr(sb, "_wss_senders", [])
    leaked = []

    async def run():
        asyncio.get_running_loop().set_exception_handler(lambda l, c: leaked.append(c.get("message")))
        for _ in range(20):
            h, w, _e = await sb._do_broadcast_aio(b"\x01")
            assert h == "0xabc" and w == urls[3]
        await asyncio.sleep(0.05)
        gc.collect()
        await asyncio.sleep(0)

    asyncio.run(run())
    assert not [m for m in leaked if m and "never retrieved" in m]


# ── BR15c-cold: keepalive выделенного узла ─────────────────────────────────────

class _W3Node:
    def __init__(self):
        self.calls = 0
        node = self

        class _Eth:
            @property
            def block_number(self):
                node.calls += 1
                return 1
        self.eth = _Eth()


class _KF:
    def __init__(self):
        self.w3 = _W3Node()


def test_keepalive_touches_only_idle_reserved_and_counts_cap(monkeypatch):
    monkeypatch.setattr(mg, "_reserved_names", {"Ankr"})
    monkeypatch.setattr(mg, "_resv_day", {"day": "", "req": 0, "capped": False})
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_DAILY_CAP", 0, raising=False)
    ankr, free = _KF(), _KF()
    fs = [("Ankr", ankr, None), ("publicnode", free, None)]
    mg._resv_last_use[0] = 0.0
    assert mg._resv_keepalive_tick(fs, 45) == 1 and ankr.w3.calls == 1 and free.w3.calls == 0
    assert mg._resv_keepalive_tick(fs, 45) == 0                      # только что тронут
    assert mg.get_reserved_stats()["req_today"] == 1


def test_confirm_use_resets_keepalive_timer(monkeypatch):
    ankr = _Node("Ankr")
    _confirm_env(monkeypatch, [_Node("publicnode"), ankr], ["Ankr"])
    mg._resv_last_use[0] = 0.0
    mg._confirm_sync("0xf1BC87Ff", {})
    assert time.time() - mg._resv_last_use[0] < 1.0


def test_keepalive_off_by_default(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC", 0.0, raising=False)
    assert mg.start_reserved_keepalive() is False
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC", 45.0, raising=False)
    monkeypatch.setattr(config, "MORPHO_CONFIRM_RESERVED_URLS", "", raising=False)
    assert mg.start_reserved_keepalive() is False
