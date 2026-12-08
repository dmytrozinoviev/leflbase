"""R1 RPC-ревизии 27.09 (docs/2026-09-27_RPC_REVISION.md §1.2) — `morpho_attack` вхолостую.

С 28.08 единственным attack-кандидатом был mainnet.base.org (Lava пуст), `rotate=True`
возвращал его же, и каждый проход обрывался на 429 без единой строки в логе воркера.
Проверяем три свойства фикса:
  1. base.org в attack-кандидатах нет;
  2. оборванный проход → счётчик `failed` растёт, следующий проход идёт на ДРУГОЙ URL;
  3. ошибка attack-клиента не остужает одноимённого провайдера протокольного пула.
"""

import pytest

import config


@pytest.fixture
def pool(monkeypatch):
    import services.rpc_protocol_pool as rpp
    defs = [("A", "https://a.example"), ("B", "https://b.example"), ("C", "https://c.example")]
    monkeypatch.setattr(rpp, "_ATTACK_CANDIDATES", defs)
    monkeypatch.setattr(rpp, "_ATTACK_URL_CANDIDATES", [u for _n, u in defs])
    monkeypatch.setattr(rpp, "_attack_w3", None)
    monkeypatch.setattr(rpp, "_attack_idx", 0)
    monkeypatch.setattr(rpp, "_attack_cool", {})   # KT: кулдауны attack-узлов — свои на каждый тест
    monkeypatch.setattr(rpp, "_attack_at", 0.0)
    return rpp


def _url(w3):
    return w3.provider.endpoint_uri


def test_base_org_is_not_an_attack_candidate():
    import services.rpc_protocol_pool as rpp
    if config.RPC_NATIVE:
        assert config.RPC_NATIVE not in rpp._ATTACK_URL_CANDIDATES
    assert all("base.org" not in u for u in rpp._ATTACK_URL_CANDIDATES)


def test_rotation_moves_to_a_different_endpoint(pool):
    first = pool.get_attack_w3()
    assert pool.attack_endpoint_name() == "A"
    second = pool.get_attack_w3(rotate=True)
    assert _url(second) != _url(first)
    assert pool.attack_endpoint_name() == "B"


def test_failed_sweep_counts_and_rotates(pool, monkeypatch):
    import workers.morpho_attack_refresh as mar

    monkeypatch.setattr(mar, "_stats", {k: 0 for k in mar._stats})
    monkeypatch.setattr(mar, "_select_near_liq", lambda now: ["0x" + "1" * 40])
    monkeypatch.setattr(mar._feeder, "_scoping_map", lambda: {"m1": {"0x" + "1" * 40}})

    class _Boom:
        def fetch_multi_user_positions_ex(self, *a, **k):
            raise RuntimeError("429 Too Many Requests")

    pool.get_attack_w3()                      # эндпоинт A
    nxt = mar._sweep(_Boom(), 0.0)
    assert mar._stats["sweeps"] == 1
    assert mar._stats["failed"] == 1
    assert mar._stats["ok"] == 0
    assert _url(nxt.w3) == "https://b.example"   # следующий проход — на другом узле


def test_ok_sweep_publishes(pool, monkeypatch):
    import workers.morpho_attack_refresh as mar

    b = "0x" + "2" * 40
    monkeypatch.setattr(mar, "_stats", {k: 0 for k in mar._stats})
    monkeypatch.setattr(mar, "_select_near_liq", lambda now: [b])
    monkeypatch.setattr(mar._feeder, "_scoping_map", lambda: {"m1": {b}})
    published = []
    monkeypatch.setattr(mar._feeder, "_publish",
                        lambda rec, who: published.append(who) or True)
    monkeypatch.setattr(mar, "_notify_update", lambda a: None)

    class _Ok:
        def fetch_multi_user_positions_ex(self, *a, **k):
            return {b: [{"collateral_symbol": "WETH"}]}, set()

    f = _Ok()
    assert mar._sweep(f, 0.0) is f
    assert mar._stats["ok"] == 1 and mar._stats["failed"] == 0
    assert mar._stats["published"] == 1 and mar._stats["liq"] == 1
    assert published == [b]


def test_attack_client_error_does_not_cool_pool_provider(pool, monkeypatch):
    """Attack-клиент на том же URL, что провайдер пула, — ошибка чужая (foreign)."""
    if not pool._providers:
        pytest.skip("пустой протокольный пул")
    target = pool._providers[0]
    monkeypatch.setattr(pool, "_ATTACK_CANDIDATES", [(target.name, target.url)])
    monkeypatch.setattr(pool, "_ATTACK_URL_CANDIDATES", [target.url])
    monkeypatch.setattr(pool, "_attack_w3", None)
    w3 = pool.get_attack_w3()
    assert w3 is not target.w3
    errs_before = target.total_errors
    foreign_before = pool._health["foreign_errors"]
    assert pool.on_protocol_429(RuntimeError("429 Too Many Requests"), w3) is False
    assert target.total_errors == errs_before
    assert pool._health["foreign_errors"] == foreign_before + 1
