"""WS (15.10): тёплый старт Morpho — карта дискавери и watchlist со снимка после рестарта
(15.10 после 5 рестартов книга собиралась ~10 мин: census blue-api качал 342 рынка заново)."""

import time
from unittest.mock import patch

import config
import services.morpho_discovery as disc
import services.warm_start as ws
import workers.morpho_scan_worker as msw


def test_save_load_roundtrip_and_age():
    ws.save("t.json.gz", {"a": [1, 2]})
    data, age = ws.load("t.json.gz", 60)
    assert data == {"a": [1, 2]} and 0 <= age < 5
    assert ws.load("t.json.gz", -1)[0] is None                 # старше лимита
    assert ws.load("nope.json.gz", 60) == (None, None)


def test_scoping_snapshot_preload_maps_only_tracked_markets():
    with disc._mb_lock:
        disc._market_borrowers.clear()
        disc._market_borrowers.update({"m1": {"0xa", "0xb"}, "m2": {"0xc"}})
    disc._scoping_full.clear()
    assert disc.save_scoping_snapshot(force=True) == 0        # карта ещё не полная — не пишем
    disc._scoping_full.set()
    assert disc.save_scoping_snapshot(force=True) == 3
    with disc._mb_lock:
        disc._market_borrowers.clear()
    disc.preload_done.clear()
    with patch.object(disc, "_resolve_and_register_markets", lambda mids, w3: {"m1"}):
        n = disc.preload_scoping_snapshot(w3=object())
    assert n == 2 and disc.get_market_borrowers() == {"m1": {"0xa", "0xb"}}
    assert disc.preload_done.is_set()
    with disc._mb_lock:
        disc._market_borrowers.clear()


def test_preload_without_snapshot_is_cold_start_and_releases_refresh():
    disc.preload_done.clear()
    assert disc.preload_scoping_snapshot(w3=object()) == 0
    assert disc.preload_done.is_set()                          # refresh не ждёт зря


def test_preload_off_by_flag():
    disc.preload_done.clear()
    with patch.object(config, "MORPHO_WARM_START", False):
        assert disc.preload_scoping_snapshot(w3=object()) == 0
    assert disc.preload_done.is_set()


def test_watch_seed_orders_by_hf_and_slices(monkeypatch):
    ws.save(msw._WATCH_SNAP, {"0xfar": 1.09, "0xhot": 0.998, "0xwarm": 1.01, "0xbad": 0.0})
    monkeypatch.setattr(config, "MORPHO_WARM_START_BATCH", 2, raising=False)
    assert msw._load_watch_seed() == 4
    disc.preload_done.set()
    assert msw._seed_slice() == ["0xhot", "0xwarm"]            # HF по возрастанию; 0 → в конец
    assert msw._seed_slice() == ["0xfar", "0xbad"]
    assert msw._seed_slice() == []


def test_seed_waits_for_discovery_preload(monkeypatch):
    ws.save(msw._WATCH_SNAP, {"0xhot": 0.998})
    msw._load_watch_seed()
    disc.preload_done.clear()
    assert msw._seed_slice() == []                             # карта ещё не поднята
    msw._seed_stats["t0"] = time.time() - 301                  # но не дольше MORPHO_WARM_START_WAIT_SEC (WS2: 300 с)
    assert msw._seed_slice() == ["0xhot"]
    disc.preload_done.set()


def test_watch_snapshot_saved_from_watchlist(monkeypatch):
    msw._watch_last_save[0] = 0.0
    monkeypatch.setattr(msw._mwl, "snapshot", lambda: {"cbETH": {"0xa": object()}, "USDC": {"0xa": object(), "0xb": object()}})
    monkeypatch.setattr(msw, "tier_hf", lambda b, p: {"0xa": 1.003, "0xb": 1.05}[b])
    assert msw._save_watch_snapshot(time.time()) == 2
    data, _ = ws.load(msw._WATCH_SNAP, 60)
    assert data == {"0xa": 1.003, "0xb": 1.05}
    assert msw._save_watch_snapshot(time.time()) == 0          # не чаще раза в минуту
