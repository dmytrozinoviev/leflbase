"""RBC (02.11): ключ под суточным потолком RPC_BUDGET — потребители уводят его из ротации.

Инцидент 02.11 10:05 UTC: BudgetExceeded("RPC_BUDGET: daily cap cs#2") не совпадал ни с одним маркером —
Moonwell _is_transport_error=False → тик падал без ротации (1.5k tick error, курсор стоял); резерв опроса
FLASHBLOCKS и oracle_logs/ORACLE_TX возвращались на cs#2 каждые 0.5–15 с.
"""
import json

import pytest

import config
from services import rpc_budget as rb

CS1 = "https://base-mainnet.core.chainstack.com/zzzz"
CS2 = "https://base-mainnet.core.chainstack.com/aaaa"
FREE = "https://base-mainnet.public.blastapi.io"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RPC_CHAINSTACK_1", CS1, raising=False)
    monkeypatch.setattr(config, "RPC_CHAINSTACK_2", CS2, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_SEND_RESERVE_PCT", 20.0, raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_STATE_FILE", str(tmp_path / "b.json"), raising=False)
    monkeypatch.setattr(config, "RPC_BUDGET_MATRIX_FILE", str(tmp_path / "m.jsonl"), raising=False)
    monkeypatch.setattr(rb, "_tg", lambda t: None)
    rb._label_cache.clear()
    rb._init_prefixes()
    rb._caps.clear()
    rb._day.clear(); rb._warned.clear(); rb._day_key[0] = ""
    yield
    rb._caps.clear()
    rb._day.clear()


def _close_cs2():
    rb._caps["cs#2"] = 10                     # soft = 8
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": []}).encode()
    for _ in range(8):
        rb.admit(CS2, body)
    with pytest.raises(rb.BudgetExceeded) as ei:
        rb.admit(CS2, body)
    return ei.value


def test_is_closed_tracks_soft_cap():
    assert not rb.is_closed(CS2)
    _close_cs2()
    assert rb.is_closed(CS2 + "/")
    assert not rb.is_closed(FREE)
    assert not rb.is_closed("")


def test_is_closed_follows_csk_rewrite(monkeypatch):
    from services import chainstack_failover as csk
    monkeypatch.setattr(csk, "rewrite", lambda u: CS2 + u[len(CS1):] if u.startswith(CS1) else u)
    _close_cs2()
    assert rb.is_closed(CS1)                   # пул держит URL #1, уходит он на #2


def test_budget_error_is_quota_for_all_classifiers():
    err = _close_cs2()
    from workers.moonwell_worker import _is_transport_error
    from services.rpc_protocol_pool import _is_quota_or_auth_error as pq
    from services.rpc_logs_pool import _is_quota_or_auth_error as lq
    from workers.sniper_oracle import _logs_cooldown_for, _LOGS_LIMIT_COOLDOWN_SEC
    assert _is_transport_error(err)            # Moonwell ротирует, а не роняет тик
    assert pq(str(err)) and lq(str(err))       # пулы: длинный кулдаун ключа
    assert "429" in str(err)                   # on_*_429: should_rotate
    assert _logs_cooldown_for(str(err)) == _LOGS_LIMIT_COOLDOWN_SEC


def test_oracle_logs_skip_closed_key():
    from workers import sniper_oracle as so
    pool = [CS2, FREE]
    so._logs_url_cool_until.clear()
    assert so._logs_idx_available(pool, 0, 0.0)
    _close_cs2()
    assert not so._logs_idx_available(pool, 0, 0.0)
    assert so._preferred_logs_idx(pool, 0.0) == 1
    assert so._next_logs_idx(pool, 1, 0.0) == 1


def test_flashblocks_skips_closed_key():
    from services import flashblocks_feed as ff
    ff._ep_cooldown.clear()
    assert ff._ep_available(CS2, 0.0)
    _close_cs2()
    assert not ff._ep_available(CS2, 0.0)
    assert ff._ep_available(FREE, 0.0)
