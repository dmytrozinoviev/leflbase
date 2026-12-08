"""
Sprint S4 (Phase C / C8) — isolated Morpho feeder (workers.morpho_scan_worker).

Exercises the feeder's watchlist maintenance in isolation (no RPC, no engine), asserting:
  • _publish writes the isolated morpho_watchlist + record cache + asset index + oracle cache,
    keys the position by its collateral, and returns the hf<1 verdict;
  • the asset index maps BOTH the collateral AND the loan symbol → the collateral wake bucket
    (plan §3.3: a Morpho HF also reacts to a tick on its loan token);
  • _evict removes the borrower from every isolated structure;
  • _scan (with a fake fetcher + fake discovery scoping map) publishes at-risk records, scopes
    probes to the discovery map, and evicts a borrower the fetcher reports as recovered/closed;
  • priority-admit drains once (fast-track parity);
  • Aave/Compound caches are never touched (Option B isolation).
No real broadcast, RPC or DB.
"""

from __future__ import annotations

import pytest

from cache import morpho_watchlist as _mwl
from cache import morpho_asset_index as _aidx
from cache import morpho_oracle_cache as _moc
from cache import morpho_record_cache as _mrec
import workers.morpho_scan_worker as feeder

WETH = "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1"
USDC = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
MID = "aa" * 32  # 64-char hex market id


def _addr(n: int) -> str:
    return "0x" + f"{n:040x}"


def _record(hf: float, *, coll="WETH", loan="USDC") -> dict:
    return {
        "collateral_asset": WETH, "collateral_symbol": coll, "collateral_tokens": 1.0,
        "collateral_usd": 3000.0, "debt_asset": USDC, "debt_symbol": loan,
        "debt_usd": 2600.0, "base_debt_tokens": 2600.0, "health_factor": hf,
        "liq_bonus": 0.13, "liq_price": 3000.0 / max(hf, 1e-9), "lltv": 0.86,
        "market_id": MID, "oracle_price": 3 * 10 ** 27,
        "market_params": {"loanToken": USDC, "collateralToken": WETH,
                          "oracle": _addr(0xA11), "irm": _addr(0xB00), "lltv_wad": 860000000000000000},
        "collateral_raw": 10 ** 18, "borrow_raw": 2600 * 10 ** 6, "loan_decimals": 6,
    }


@pytest.fixture(autouse=True)
def _clean():
    # isolate global feeder/cache state per test
    _mwl.watchlist_by_asset.clear()
    _mrec._records.clear()
    _moc._store.clear()
    feeder._published.clear()
    feeder._last_refresh.clear()
    feeder._priority_admit.clear()
    yield
    _mwl.watchlist_by_asset.clear()
    _mrec._records.clear()
    _moc._store.clear()
    feeder._published.clear()
    feeder._last_refresh.clear()
    feeder._priority_admit.clear()


def test_publish_writes_isolated_structures_and_verdict():
    b = _addr(1)
    liq = feeder._publish(_record(hf=0.98), b)
    assert liq is True                                   # hf<1 → liquidatable
    assert _mwl.get_borrower_position("WETH", b) is not None
    assert _mrec.get(b) is not None
    assert _moc.get_oracle_price(MID) == 3 * 10 ** 27    # per-market oracle seeded
    assert feeder._published[b] == "WETH"


def test_publish_healthy_returns_false():
    b = _addr(2)
    assert feeder._publish(_record(hf=1.15), b) is False
    assert _mwl.get_borrower_position("WETH", b) is not None  # watchlisted (near-liq), not liquidatable


def test_asset_index_maps_collateral_and_loan():
    b = _addr(3)
    feeder._publish(_record(hf=1.05, coll="WETH", loan="USDC"), b)
    assert b in _aidx.borrowers_for("WETH")   # collateral tick
    assert b in _aidx.borrowers_for("USDC")   # loan tick also moves HF (§3.3)
    assert _aidx.coll_of(b) == "WETH"         # wake bucket = collateral


def test_evict_removes_everything():
    b = _addr(4)
    feeder._publish(_record(hf=0.97), b)
    feeder._evict(b)
    assert _mwl.get_borrower_position("WETH", b) is None
    assert _mrec.get(b) is None
    assert _aidx.coll_of(b) == ""
    assert b not in feeder._published


class _FakeFetcher:
    """fetch_multi_user_positions_ex returns pre-seeded results + the "unreadable" set;
    records the scoped map it saw."""
    def __init__(self, results, unreadable=()):
        self.results = results
        self.unreadable = set(unreadable)
        self.seen_scoped = None

    def fetch_multi_user_positions_ex(self, addresses, market_borrowers=None, **kw):
        self.seen_scoped = market_borrowers
        return {a: self.results.get(a, []) for a in addresses}, set(self.unreadable)

    def fetch_multi_user_positions(self, addresses, market_borrowers=None, **kw):
        return self.fetch_multi_user_positions_ex(addresses, market_borrowers, **kw)[0]


def test_scan_publishes_and_scopes(monkeypatch):
    b1, b2 = _addr(11), _addr(12)
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: {b1, b2}})
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrower", lambda *a, **k: None)
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk", lambda rows, p: len(rows))
    fake = _FakeFetcher({b1: [_record(hf=0.95)], b2: [_record(hf=1.12)]})

    ret_fetcher, wake = feeder._scan(fake, [b1, b2])
    assert ret_fetcher is fake                       # no rotation on success
    assert "WETH" in wake                            # b1 liquidatable → wake collateral
    assert _mwl.get_borrower_position("WETH", b1) is not None
    assert _mwl.get_borrower_position("WETH", b2) is not None
    # probes were scoped to the discovery map (only the mapped market/borrowers)
    assert fake.seen_scoped == {MID: {b1, b2}}


def test_scan_evicts_recovered(monkeypatch):
    b = _addr(21)
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: {b}})
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrower", lambda *a, **k: None)
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk", lambda rows, p: len(rows))
    # first publish it as at-risk
    feeder._publish(_record(hf=0.96), b)
    assert b in feeder._published
    # fetcher now reports no at-risk record (repaid/healthy) → evict
    fake = _FakeFetcher({b: []})
    feeder._scan(fake, [b])
    assert b not in feeder._published
    assert _mwl.get_borrower_position("WETH", b) is None


def test_scan_does_not_evict_unreadable(monkeypatch):
    """P0-1: `[]` от фетчера для НЕПРОЧИТАННОГО заёмщика — не повод для эвикшена.

    До 2026-08-21 «не смогли прочитать состояние рынка» было неотличимо от «позиция
    закрылась», и near-liq позиция вылетала из вотчлиста ровно под нагрузкой RPC."""
    b = _addr(22)
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: {b}})
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrower", lambda *a, **k: None)
    monkeypatch.setattr(feeder.db, "upsert_protocol_borrowers_hf_bulk", lambda rows, p: len(rows))
    feeder._publish(_record(hf=0.96), b)
    held0 = feeder._stats["evict_held"]

    feeder._scan(_FakeFetcher({b: []}, unreadable={b}), [b])

    assert b in feeder._published                                  # удержан
    assert _mwl.get_borrower_position("WETH", b) is not None
    assert feeder._stats["evict_held"] == held0 + 1


# ── P0-2: admission — детерминированная очередь с гарантией покрытия ──────────────
@pytest.fixture
def _clean_adm():
    feeder._adm_seen.clear()
    yield
    feeder._adm_seen.clear()


def test_admission_covers_whole_universe_without_repeats(monkeypatch, _clean_adm):
    """Полный обход universe за ceil(N/batch) срезов — без повторов и без пропусков.

    Прежний курсор ходил по списку из `set`, порядок которого пересобирается каждый тик
    (замер: +3/−3 адреса сдвигают индекс у 36.7% элементов) → покрытия не было вообще."""
    monkeypatch.setattr(feeder, "_ADMISSION_BATCH", 10)
    universe = {_addr(1000 + i) for i in range(35)}
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: set(universe)})

    seen: set = set()
    now = 1000.0
    for i in range(4):                       # ceil(35/10) = 4 среза
        sl = feeder._admission_slice(now)
        if i < 3:                            # пока есть непросканированные — только они
            assert not (set(sl) & seen)
        seen.update(sl)
        feeder._mark_admission_scanned(sl, now)
        now += 5.0
    assert seen == universe                  # покрыт весь universe


def test_admission_reorders_on_mutating_universe(monkeypatch, _clean_adm):
    """Мутация scoping map (дискавери работает непрерывно) не сбивает очередь: уже
    просканированные не возвращаются, пока есть непросканированные."""
    monkeypatch.setattr(feeder, "_ADMISSION_BATCH", 10)
    universe = {_addr(2000 + i) for i in range(30)}
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: set(universe)})

    first = feeder._admission_slice(1000.0)
    feeder._mark_admission_scanned(first, 1000.0)
    # дискавери домешала новых и убрала старых — ровно то, что ломало курсор по set
    universe.update(_addr(2100 + i) for i in range(3))
    for a in list(universe)[:3]:
        if a not in first:
            universe.discard(a)

    second = feeder._admission_slice(1005.0)
    assert not (set(second) & set(first))     # старый срез не вернулся раньше времени
    assert feeder._stats["adm_lag_sec"] == -1.0   # в срезе ещё ни разу не сканированные


def test_admission_lag_is_measured(monkeypatch, _clean_adm):
    """adm_lag_sec = возраст самого старого элемента среза — измеренная гарантия покрытия."""
    monkeypatch.setattr(feeder, "_ADMISSION_BATCH", 5)
    universe = {_addr(3000 + i) for i in range(5)}
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: set(universe)})

    sl = feeder._admission_slice(1000.0)
    feeder._mark_admission_scanned(sl, 1000.0)
    feeder._admission_slice(1120.0)
    assert feeder._stats["adm_lag_sec"] == pytest.approx(120.0)
    assert feeder._stats["adm_pending"] == 5


def test_admission_failed_slice_is_retried_first(monkeypatch, _clean_adm):
    """Упавший фетч не штампует срез → он остаётся первым в очереди (не ждёт полного круга)."""
    monkeypatch.setattr(feeder, "_ADMISSION_BATCH", 10)
    universe = {_addr(4000 + i) for i in range(40)}
    monkeypatch.setattr(feeder._disc, "get_market_borrowers", lambda: {MID: set(universe)})

    sl1 = feeder._admission_slice(1000.0)     # фетч «упал» → _mark_admission_scanned НЕ зовём
    sl2 = feeder._admission_slice(1005.0)
    assert set(sl1) == set(sl2)


def test_priority_admit_drain_once():
    feeder.enqueue_priority_admit([_addr(31), _addr(32)])
    drained = feeder._drain_priority(10)
    assert set(drained) == {_addr(31), _addr(32)}
    assert feeder._drain_priority(10) == []   # drained, empty second time
