"""KT (02.11): в холодных пулах ключевые узлы — только запас; запасной ключ — по остатку суточного бюджета.

Было (RPC_BUDGET 02.11): Chainstack вторым в round-robin протокольного пула → morpho_refresh/Moonwell ходили
на ключ постоянно; после его кулдауна в голову вставал Infura #1 (695+287 вызовов за 10 мин); oracle-луп при
429 бесплатных уходил по кругу в Infura/dRPC и сидел там до сбоя; attack-путь «прилипал» к Chainstack.
"""
import json

import pytest

import config
from services import rpc_budget as rb
from services import rpc_tiers as rt

PN = "https://base-rpc.publicnode.com"
BL = "https://base-mainnet.public.blastapi.io"
TD = "https://base.gateway.tenderly.co"
BO = "https://mainnet.base.org"
CS1 = "https://base-mainnet.core.chainstack.com/k1"
CS2 = "https://base-mainnet.core.chainstack.com/k2"
IN1 = "https://base-mainnet.infura.io/v3/i1"
IN2 = "https://base-mainnet.infura.io/v3/i2"
DK = "https://lb.drpc.live/base/d1"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RPC_KEYS_FALLBACK_ONLY", True, raising=False)
    monkeypatch.setattr(config, "RPC_CHAINSTACK_1", CS1, raising=False)
    monkeypatch.setattr(config, "RPC_CHAINSTACK_2", CS2, raising=False)
    monkeypatch.setattr(config, "RPC_INFURA", IN1, raising=False)
    monkeypatch.setattr(config, "RPC_INFURA_2", IN2, raising=False)
    monkeypatch.setattr(config, "RPC_DRPC_KEY", DK, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_SEND_RESERVE_PCT", 20.0, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_STATE_FILE", str(tmp_path / "b.json"), raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_MATRIX_FILE", str(tmp_path / "m.jsonl"), raising=False)
    monkeypatch.setattr(rb, "_tg", lambda t: None)
    rb._label_cache.clear(); rb._init_prefixes(); rb._caps.clear()
    rb._day.clear(); rb._warned.clear(); rb._day_key[0] = ""
    rt._cache.clear()
    yield
    rb._caps.clear(); rb._day.clear(); rt._cache.clear()


def _spend(url, n):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": []}).encode()
    for _ in range(n):
        rb.admit(url, body)


def test_tiers():
    assert [rt.tier(u) for u in (PN, BL, TD, "https://base.drpc.org")] == [0, 0, 0, 0]
    assert [rt.tier(u) for u in (CS2, IN1, DK, "https://rpc.ankr.com/base/x", "https://api.zan.top/k")] == [1] * 5
    assert rt.tier(BO) == 2


def test_choose_keyless_head_then_least_loaded_key_then_last():
    urls = [PN, CS2, BL, IN1, IN2, BO]
    allv = [True] * 6
    picks = {rt.choose(urls, allv, spread=2, rr=r) for r in range(6)}
    assert picks == {0, 2}                                   # ключи и base.org не в голове
    only_keys = [False, True, False, True, True, True]
    rb._caps.update({"inf#1": 100, "inf#2": 100, "cs#2": 100})
    _spend(IN1, 50); _spend(IN2, 10); _spend(CS2, 30)
    assert rt.choose(urls, only_keys) == 4                   # inf#2 — наибольший остаток
    _spend(IN2, 70)                                          # inf#2 закрыт (= 80, мягкий порог)
    assert rt.choose(urls, only_keys) == 1                   # следующий по остатку — cs#2 (30%)
    assert rt.choose(urls, [False, False, False, False, False, True]) == 5   # base.org — последний
    assert rt.choose(urls, [False] * 6) is None


def test_disabled_returns_none_path(monkeypatch):
    monkeypatch.setattr(config, "RPC_KEYS_FALLBACK_ONLY", False, raising=False)
    assert not rt.enabled()


def test_protocol_pool_keys_idle_while_keyless_alive(monkeypatch):
    import services.rpc_protocol_pool as pp
    provs = [pp._Provider(n, u) for n, u in
             [("publicnode", PN), ("Chainstack", CS2), ("blastapi", BL), ("Tenderly", TD),
              ("Infura", IN1), ("Infura-2", IN2), ("base.org", BO)]]
    monkeypatch.setattr(pp, "_providers", provs)
    for _ in range(30):
        pp.get_protocol_w3()
    used = {p.name for p in provs if p.total_requests}
    assert used == {"publicnode", "blastapi", "Tenderly"}
    for p in provs:
        if p.name in ("publicnode", "blastapi", "Tenderly"):
            p.cooldown_until = 9e12
    rb._caps.update({"inf#1": 1000, "inf#2": 1000, "cs#2": 1000})
    _spend(IN1, 500); _spend(CS2, 300); _spend(IN2, 100)
    w3 = pp.get_protocol_w3()
    assert w3 is provs[5].w3                                 # Infura-2: наибольший остаток


def test_oracle_rotation_prefers_keyless_and_least_loaded_key():
    from workers import sniper_oracle as so
    pool = [BL, PN, TD, IN1, IN2, DK]
    so._logs_url_cool_until.clear()
    try:
        so._logs_url_cool_until[BL] = 9e12
        assert so._next_logs_idx(pool, 0, 1.0) == 1          # бесключевой publicnode, не ключ
        so._logs_url_cool_until[PN] = 9e12
        so._logs_url_cool_until[TD] = 9e12
        rb._caps.update({"inf#1": 1000, "inf#2": 1000})
        _spend(IN1, 400); _spend(IN2, 100)
        assert so._next_logs_idx(pool, 2, 1.0) == 5          # dRPC-key: 0 вызовов (ref 25k) — меньше всех
        assert so._head_retry_sec(IN1) == so._LOGS_KEY_HEAD_RETRY_SEC < so._LOGS_HEAD_RETRY_SEC
        assert so._head_retry_sec(PN) == so._LOGS_HEAD_RETRY_SEC
        so._logs_url_cool_until.pop(PN)
        assert so._preferred_logs_idx(pool, 1.0) == 1        # возврат к бесключевому
    finally:
        so._logs_url_cool_until.clear()


def test_attack_keyless_first_and_returns_from_key(monkeypatch):
    import services.rpc_protocol_pool as pp
    defs = [("Chainstack", CS2), ("publicnode", PN), ("blastapi", BL), ("dRPC-key", DK)]
    monkeypatch.setattr(pp, "_ATTACK_CANDIDATES", defs)
    monkeypatch.setattr(pp, "_ATTACK_URL_CANDIDATES", [u for _n, u in defs])
    monkeypatch.setattr(pp, "_attack_w3", None)
    monkeypatch.setattr(pp, "_attack_idx", 0)
    monkeypatch.setattr(pp, "_attack_cool", {})
    monkeypatch.setattr(pp, "_attack_at", 0.0)
    monkeypatch.setattr(config, "ATTACK_HEAD_RETRY_SEC", 0.0, raising=False)
    pp.get_attack_w3()
    assert pp.attack_endpoint_name() == "publicnode"         # было: Chainstack первым
    pp.get_attack_w3(rotate=True)
    assert pp.attack_endpoint_name() == "blastapi"
    pp.get_attack_w3(rotate=True)
    assert pp.attack_endpoint_name() in ("Chainstack", "dRPC-key")   # бесключевые остыли → ключ
    pp._attack_cool.clear()                                   # бесключевые ожили
    pp.get_attack_w3()                                        # ATTACK_HEAD_RETRY_SEC=0 → назад
    assert pp.attack_endpoint_name() == "publicnode"


# ── PG (02.11): опрос flashblocks — preconf не получает eth_getLogs; «все под блоком» → кто раньше выйдет ──
def _fb(monkeypatch, urls, fail):
    from services import flashblocks_feed as fb
    monkeypatch.setattr(fb, "_preconf_urls", lambda: list(urls))
    monkeypatch.setattr(fb, "_ep_cooldown", {})
    monkeypatch.setattr(fb, "_ep_stats", {})
    monkeypatch.setattr(fb, "_m_fail", {})
    monkeypatch.setattr(fb, "_m_block", {})
    hits = []

    def _at(session, url, method, params):
        hits.append(url)
        if url in fail:
            raise RuntimeError("429 Client Error: Too Many Requests")
        return []
    monkeypatch.setattr(fb, "_rpc_at", _at)
    return fb, hits


def test_preconf_never_gets_getlogs(monkeypatch):
    pre, bl = "https://mainnet-preconf.base.org", BL
    fb, hits = _fb(monkeypatch, [pre, bl], set())
    monkeypatch.setattr(config, "FLASHBLOCKS_METHOD_SKIP", "eth_getLogs=mainnet-preconf.base.org", raising=False)
    fb._rpc(None, "eth_getLogs", [{}])
    assert hits == [bl]
    hits.clear()
    fb._rpc(None, "eth_getBlockByNumber", ["pending", False])
    assert hits == [pre]                                   # другой метод preconf отдаёт — не трогаем


def test_all_method_blocked_falls_back_by_soonest_expiry(monkeypatch):
    import time as _t
    pre, bl, td = "https://pre.example", BL, TD
    fb, hits = _fb(monkeypatch, [pre, bl, td], set())
    monkeypatch.setattr(config, "FLASHBLOCKS_METHOD_SKIP", "", raising=False)
    now = _t.monotonic()
    fb._m_block.update({(pre, "eth_getLogs"): now + 500, (bl, "eth_getLogs"): now + 5, (td, "eth_getLogs"): now + 50})
    fb._rpc(None, "eth_getLogs", [{}])
    assert hits == [bl]                                    # было: откат к полному списку → preconf первым


def test_slow_key_last_among_keys():
    zan = "https://api.zan.top/node/v1/base/mainnet/k"
    urls = [IN1, zan]
    rb._caps.update({"inf#1": 1000})
    _spend(IN1, 500)                                       # inf#1 на 50%, Zan не тронут
    assert rt.choose(urls, [True, True]) == 0              # медленный Zan — только когда ключи кончились
