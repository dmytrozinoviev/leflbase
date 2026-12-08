"""
Sprint S2 (Phase C / C5) — Morpho 4-layer discovery + eviction.

Deterministic, offline (no network / DB / RPC): exercises the authoritative on-chain layer's
pure logic — topic/marketId decoding, idToMarketParams resolution with the COLLATERAL_WHITELIST
filter (§3.5) registered into the fetcher registry, the borrowShares>0 active filter + census
upsert + scoping map, the "evict по borrowShares==0" eviction, the fetcher's discovery helper
active_borrowers, and the graceful no-ops (blue-api census down, deploy-block unknown). Nothing
writes to a real DB / fires.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from eth_abi import encode as abi_encode
from web3 import Web3

import config
import services.morpho_discovery as d
import services.morpho_census_api as census
import services.morpho_positions_fetcher as mf
from services.morpho_positions_fetcher import MorphoPositionsFetcher, clear_markets, get_market_params

WETH = "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1"
USDC = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
EXOTIC = "0x00000000000000000000000000000000DeaDBeef"  # not in COLLATERAL_WHITELIST
ORACLE = "0x0000000000000000000000000000000000000A11"
IRM = "0x0000000000000000000000000000000000000B00"
LLTV_86 = 860000000000000000

A1 = Web3.to_checksum_address("0x" + "1" * 40)
A2 = Web3.to_checksum_address("0x" + "2" * 40)
A3 = Web3.to_checksum_address("0x" + "3" * 40)


def _mid(tag: str) -> str:
    return Web3.keccak(text=tag).hex()


def _topic_of_addr(addr: str) -> bytes:
    return bytes(12) + bytes.fromhex(addr[2:])


def _topic_of_mid(mid_hex: str) -> bytes:
    return bytes.fromhex(mid_hex)


@pytest.fixture(autouse=True)
def _clean():
    clear_markets()
    with d._mb_lock:
        d._market_borrowers.clear()
    yield
    clear_markets()
    with d._mb_lock:
        d._market_borrowers.clear()


# ── topic / marketId decoding ─────────────────────────────────────────────────────
def test_event_topics_are_canonical():
    assert d._BORROW_TOPIC == "0x" + Web3.keccak(
        text="Borrow(bytes32,address,address,address,uint256,uint256)").hex()
    assert d._REPAY_TOPIC == "0x" + Web3.keccak(
        text="Repay(bytes32,address,address,uint256,uint256)").hex()
    assert d._LIQUIDATE_TOPIC == "0x" + Web3.keccak(
        text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()


def test_topic_and_market_id_decode():
    assert d._topic_addr(_topic_of_addr(A1)) == A1
    mid = _mid("m")
    assert d._market_id_hex(_topic_of_mid(mid)) == mid
    assert d._market_id_hex("0x" + mid) == mid       # 0x-prefixed str
    assert len(d._market_id_hex(_topic_of_mid(mid))) == 64


# ── scoping map ────────────────────────────────────────────────────────────────────
def test_map_and_unmap_borrowers():
    d._map_borrowers({"aa": {A1, A2}, "bb": {A2}})
    assert d.get_market_borrowers() == {"aa": {A1, A2}, "bb": {A2}}
    d._unmap_borrower(A2)
    assert d.get_market_borrowers() == {"aa": {A1}, "bb": set()}


# ── idToMarketParams resolution + whitelist filter (§3.5) ───────────────────────────
def _fake_resolver_w3(market_map: dict):
    """w3 whose contract(...).functions.idToMarketParams(bytes).call() returns market_map[mid]."""
    w3 = MagicMock()

    def _id_to(market_bytes):
        handle = MagicMock()
        handle.call.return_value = market_map.get(market_bytes.hex())
        return handle

    w3.eth.contract.return_value.functions.idToMarketParams.side_effect = _id_to
    return w3


def test_resolve_registers_only_whitelisted_collateral(monkeypatch):
    monkeypatch.setattr(config, "COLLATERAL_WHITELIST", {WETH: {"symbol": "WETH", "decimals": 18}})
    monkeypatch.setattr(d, "_acquire_proto_slot", lambda: None)
    monkeypatch.setattr(d, "_on_proto_429", lambda e: False)

    good, bad = _mid("weth-usdc"), _mid("exotic-usdc")
    w3 = _fake_resolver_w3({
        good: [USDC, WETH, ORACLE, IRM, LLTV_86],
        bad:  [USDC, EXOTIC, ORACLE, IRM, LLTV_86],
    })

    tracked = d._resolve_and_register_markets({good, bad}, w3)
    assert tracked == {good}                       # exotic collateral dropped (no swap leg)
    assert good in get_market_params()
    assert bad not in get_market_params()
    assert get_market_params()[good]["collateralToken"] == WETH


def test_resolve_is_idempotent_for_known_markets(monkeypatch):
    monkeypatch.setattr(config, "COLLATERAL_WHITELIST", {WETH: {"symbol": "WETH", "decimals": 18}})
    monkeypatch.setattr(d, "_acquire_proto_slot", lambda: None)
    monkeypatch.setattr(d, "_on_proto_429", lambda e: False)
    mid = _mid("weth-usdc")
    w3 = _fake_resolver_w3({mid: [USDC, WETH, ORACLE, IRM, LLTV_86]})
    assert d._resolve_and_register_markets({mid}, w3) == {mid}
    # already known → no RPC contract call, still tracked
    w3b = MagicMock()
    assert d._resolve_and_register_markets({mid}, w3b) == {mid}
    w3b.eth.contract.assert_not_called()


# ── census upsert: only active (borrowShares>0) borrowers, mapped + persisted ─────────
def test_filter_and_upsert_keeps_only_active(monkeypatch):
    fake_fetcher = MagicMock()
    # (active, unread): A2 has repaid → not active; всё прочитано
    fake_fetcher.active_borrowers_ex.return_value = ({A1}, set())
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    upserted = {}
    monkeypatch.setattr(d.db, "upsert_protocol_borrowers_bulk",
                        lambda addrs, proto: (upserted.__setitem__(proto, list(addrs)), len(addrs))[1])

    n = d._filter_and_upsert({"aa": {A1, A2}})
    assert n == 1
    assert upserted["morpho"] == [A1]
    # only the active borrower entered the scoping map
    assert d.get_market_borrowers() == {"aa": {A1}}


def test_filter_and_upsert_keeps_unreadable_in_scoping_map(monkeypatch):
    """B2 (2026-08-28): приём в скоупинг-карту fail-CLOSED.

    Раньше здесь звался `active_borrowers` БЕЗ `_ex` — непрочитанный адрес молча выпадал
    из `active` и, значит, из кандидатского универсума: под 429/402 (а пул в них больше
    половины времени) заёмщик просто не попадал в вотчлист, и заметить это было нечем."""
    fake_fetcher = MagicMock()
    fake_fetcher.active_borrowers_ex.return_value = ({A1}, {A2})   # A2 НЕ прочитан
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    monkeypatch.setattr(d.db, "upsert_protocol_borrowers_bulk", lambda addrs, proto: len(addrs))

    n = d._filter_and_upsert({"aa": {A1, A2}})
    assert n == 1                                  # в census идёт только заведомо живой
    assert d.get_market_borrowers() == {"aa": {A1, A2}}   # непрочитанный ОСТАЁТСЯ кандидатом


def test_filter_and_upsert_all_unreadable_maps_nothing_to_census(monkeypatch):
    """Всё нечитаемо → 0 в census, но кандидаты сохранены (не «долгов нет»)."""
    fake_fetcher = MagicMock()
    fake_fetcher.active_borrowers_ex.return_value = (set(), {A1, A2})
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    called = {"n": 0}
    monkeypatch.setattr(d.db, "upsert_protocol_borrowers_bulk",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))

    assert d._filter_and_upsert({"aa": {A1, A2}}) == 0
    assert called["n"] == 0
    assert d.get_market_borrowers() == {"aa": {A1, A2}}


def test_filter_and_upsert_empty_noop(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(d.db, "upsert_protocol_borrowers_bulk",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    assert d._filter_and_upsert({}) == 0
    assert called["n"] == 0


# ── eviction: checked − active = closed (borrowShares==0) → mark inactive ─────────────
def test_evict_closed_marks_only_zero_share(monkeypatch):
    d._map_borrowers({"aa": {A1, A2, A3}})
    fake_fetcher = MagicMock()
    # ({market → active}, unread): A2, A3 now borrowShares==0, всё прочитано
    fake_fetcher.active_pairs_ex.return_value = ({"aa": {A1}}, set())
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    evicted = []
    monkeypatch.setattr(d.db, "mark_protocol_borrower_inactive",
                        lambda addr, proto: evicted.append((addr, proto)))

    n = d._evict_closed({"aa": {A1, A2, A3}})
    assert n == 2
    assert set(evicted) == {(A2, "morpho"), (A3, "morpho")}
    # evicted borrowers removed from the scoping map; the still-active one stays
    assert d.get_market_borrowers() == {"aa": {A1}}


def test_evict_closed_keeps_unreadable(monkeypatch):
    """P0-1: заёмщик, чьё состояние не прочиталось, НЕ считается закрытым.

    `checked − active` раньше включал батчи, упавшие по RPC, — флапающий провайдер
    выселял живых заёмщиков из census и вотчлиста."""
    d._map_borrowers({"aa": {A1, A2, A3}})
    fake_fetcher = MagicMock()
    fake_fetcher.active_pairs_ex.return_value = ({"aa": {A1}}, {A3})   # A3 не прочитан
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    evicted = []
    monkeypatch.setattr(d.db, "mark_protocol_borrower_inactive",
                        lambda addr, proto: evicted.append((addr, proto)))

    n = d._evict_closed({"aa": {A1, A2, A3}})
    assert n == 1
    assert evicted == [(A2, "morpho")]
    assert d.get_market_borrowers() == {"aa": {A1, A3}}   # A3 остался под наблюдением


def test_evict_closed_is_per_market(monkeypatch):
    """B3 (2026-08-28): закрытие долга в ОДНОМ рынке не выселяет заёмщика из остальных.

    `_unmap_borrower` шёл по ВСЕМ рынкам, плюс `mark_protocol_borrower_inactive` и
    `evict_borrower` — мультирыночный заёмщик (ровно такой был у промаха 28.08:
    cbADA/USDC + cbDOGE/USDC) выпадал целиком до следующего census, то есть на 24 часа."""
    d._map_borrowers({"aa": {A1, A2}, "bb": {A1}})
    fake_fetcher = MagicMock()
    # A1 закрыл долг в "aa", но ЖИВ в "bb"; A2 закрыл единственный свой рынок
    fake_fetcher.active_pairs_ex.return_value = ({"bb": {A1}}, set())
    monkeypatch.setattr(d, "MorphoPositionsFetcher", lambda w3: fake_fetcher)
    monkeypatch.setattr(d, "get_cold_w3", lambda: None)
    evicted = []
    monkeypatch.setattr(d.db, "mark_protocol_borrower_inactive",
                        lambda addr, proto: evicted.append((addr, proto)))

    n = d._evict_closed({"aa": {A1, A2}, "bb": {A1}})
    assert n == 1                                   # выселен только A2
    assert evicted == [(A2, "morpho")]
    assert d.get_market_borrowers() == {"bb": {A1}}  # A1 жив в "bb", "aa" опустел


# ── fetcher discovery helper: active_borrowers (borrowShares>0), best-effort ──────────
def _agg3(items):
    return abi_encode(["(bool,bytes)[]"], [[(bool(s), bytes(b)) for s, b in items]])


def _pos(borrow_shares, collateral=10**18):
    return abi_encode(["uint256", "uint128", "uint128"], [0, borrow_shares, collateral])


def test_fetcher_active_borrowers_filters_zero_shares():
    mid = _mid("m")
    w3 = MagicMock()
    # position batch for [A1, A2] (ordered): A1 has debt, A2 repaid (0 shares)
    w3.eth.call.return_value = _agg3([(True, _pos(500)), (True, _pos(0))])
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    assert f.active_borrowers({mid: [A1, A2]}) == {A1}


def test_fetcher_active_borrowers_best_effort_on_rpc_failure():
    """Discovery must survive a flaky provider — a failing market's batch is skipped, no raise."""
    w3 = MagicMock()
    w3.eth.call.side_effect = RuntimeError("429 too many requests")
    f = MorphoPositionsFetcher(w3, skip_throttle=True)
    assert f.active_borrowers({_mid("m"): {A1}}) == set()   # swallowed, never raises


# ── blue-api census: graceful no-op when the API is down/empty (§3.8) ─────────────────
def test_census_run_once_graceful_when_api_down(monkeypatch):
    # 2026-08-28: тест ссылался на `_fetch_borrowers`, которого нет с перехода на
    # per-market census (`_fetch_market_borrowers` → {market_id → borrowers}).
    monkeypatch.setattr(census, "_fetch_market_borrowers", lambda: {})
    called = {"upsert": 0, "prune": 0}
    monkeypatch.setattr(census.db, "upsert_protocol_borrowers_bulk",
                        lambda *a, **k: called.__setitem__("upsert", called["upsert"] + 1))
    monkeypatch.setattr(census.db, "mark_protocol_borrower_inactive",
                        lambda *a, **k: called.__setitem__("prune", called["prune"] + 1))
    assert census.run_once() == 0
    assert called == {"upsert": 0, "prune": 0}   # nothing touched the DB


def test_census_zombie_prune_guarded_on_small_response(monkeypatch):
    """A small (<100) response must never mass-evict a live census (partial-failure guard)."""
    addrs = [Web3.to_checksum_address("0x" + f"{i:040x}") for i in range(1, 6)]
    monkeypatch.setattr(census, "_fetch_market_borrowers", lambda: {"aa": set(addrs)})
    # сид скоупинг-карты — отдельный путь (ходит в RPC), здесь проверяется prune-guard
    monkeypatch.setattr(d, "ingest_census_markets", lambda mb: 0)
    monkeypatch.setattr(census.db, "upsert_protocol_borrowers_bulk", lambda a, p: len(a))
    monkeypatch.setattr(census.db, "set_scanner_state", lambda *a, **k: None)
    pruned = {"n": 0}
    monkeypatch.setattr(census.db, "mark_protocol_borrower_inactive",
                        lambda *a, **k: pruned.__setitem__("n", pruned["n"] + 1))
    # get_protocol_borrowers must NOT even be consulted when the response is small
    monkeypatch.setattr(census.db, "get_protocol_borrowers",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("prune ran on small response")))
    assert census.run_once() == 5
    assert pruned["n"] == 0


# ── deep backfill: graceful skip when the deploy block is unknown (0) ─────────────────
def test_deep_backfill_skips_when_deploy_block_unknown(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_DEPLOY_BLOCK", 0)
    monkeypatch.setattr(d.db, "get_scanner_state", lambda k: None)
    guard = MagicMock(side_effect=AssertionError("must not touch RPC when deploy block unknown"))
    monkeypatch.setattr(d, "_get_logs_w3", guard)
    d.morpho_deep_backfill_worker()   # returns cleanly, no RPC


def test_deep_backfill_skips_when_census_healthy(monkeypatch):
    monkeypatch.setattr(config, "MORPHO_DEPLOY_BLOCK", 100)
    monkeypatch.setattr(d.db, "get_scanner_state", lambda k: None)
    monkeypatch.setattr(d.db, "count_protocol_borrowers", lambda p: 999)
    guard = MagicMock(side_effect=AssertionError("must not scan when census already healthy"))
    monkeypatch.setattr(d, "_get_logs_w3", guard)
    d.morpho_deep_backfill_worker()
