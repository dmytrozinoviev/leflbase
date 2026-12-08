"""Регрессии crash_promotion_worker — FIX-3.1 (аудит пролива 2026-06-05, Фаза 3).

Класс проигрышей «(а) позиция в БД, не в watchlist» ($90k, 514 ликвидаций):
на обвале позиции не доезжали до watchlist через hf_batch (2-3 req/s под общим
cold-slot), конкурент успевал первым (кейс 0xea4e84f8: watchlist опоздал на 6с, $15.3k).

Фикс: hf_worker на каждом PRICE_UPDATE зовёт record_price(asset, price); падение
≥ CRASH_DROP_PCT_PER_MIN от пика 60s-окна → триггер; воркер берёт admission-кандидатов
этого collateral из БД, on-chain HF Multicall3-батчами по 50 НАПРЯМУЮ (мимо hf_batch),
HF < HF_WATCHLIST_THRESHOLD → add_position в watchlist + positions_queue.

Эти регрессии фиксируют, что:
  • триггер (record_price) срабатывает на обвале ≥2%/мин и уважает cooldown;
  • _run_promotion промоутит ликвидируемых (HF<1.40) в watchlist за один проход;
  • HOT/WARM-разбивка по HF_MAINTAIN_THRESHOLD корректна;
  • уже-watchlisted и HF≥порога не промоутятся.

Не заменяет боевой пролив (промоушен под реальной нагрузкой не воспроизводится
оффлайн) — фиксирует, что логика промоушена не регрессирует.
Док: docs/fixesfromdashboard/2026-06-15_VERIFICATION_PROLIV_FIXES_OFFLINE_REPLAY.md §8-9
"""
import os
import sys
from unittest.mock import patch, MagicMock

import pytest

# Корень проекта в path (независимо от conftest) → import config / workers.*
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import workers.crash_promotion_worker as cpw
from config import HF_WATCHLIST_THRESHOLD, HF_MAINTAIN_THRESHOLD

pytestmark = pytest.mark.regression


@pytest.fixture(autouse=True)
def _reset_state():
    """Чистим in-memory состояние триггера между тестами."""
    with cpw._lock:
        cpw._price_window.clear()
        cpw._last_promo.clear()
    while not cpw._triggers.empty():
        try:
            cpw._triggers.get_nowait()
        except Exception:
            break
    yield


# ── helpers ───────────────────────────────────────────────────────────────────

def _accounts_fetcher(hf_map, debt=60_000.0, coll=100_000.0):
    """Фейковый AaveHFFetcher.fetch_batch: возвращает on-chain HF по hf_map."""
    def _fetch(batch):
        return [
            {"address": b, "hf": hf_map[b], "debt_usd": debt, "collateral_usd": coll}
            for b in batch if b in hf_map
        ]
    return _fetch


def _run_with_mocks(asset, price, drop, candidates, hf_map, watched=None):
    """Прогон _run_promotion с замоканными границами (RPC/DB/watchlist/очередь).

    Возвращает (add_position_calls, add_addresses_calls).
    """
    watched_set = set(watched or [])
    wl_snapshot = {"WETH/USDC": {b: object() for b in watched_set}} if watched_set else {}

    add_pos_calls: list[tuple[str, object]] = []
    add_addr_calls: list[tuple[list, object]] = []

    fetcher = MagicMock()
    fetcher.fetch_batch.side_effect = _accounts_fetcher(hf_map)

    with patch.object(cpw.db, "get_admission_candidates_by_collateral", return_value=candidates), \
         patch.object(cpw.db, "upsert_borrower"), \
         patch.object(cpw, "_wl_snapshot", return_value=wl_snapshot), \
         patch.object(cpw, "_get_cold_w3", return_value=MagicMock()), \
         patch.object(cpw, "_mark_cold_ok"), \
         patch.object(cpw, "AaveHFFetcher", return_value=fetcher), \
         patch.object(cpw, "add_position",
                      side_effect=lambda pair, b, pos: add_pos_calls.append((b, pos))), \
         patch.object(cpw, "add_addresses",
                      side_effect=lambda addrs, priority: add_addr_calls.append((list(addrs), priority))):
        cpw._run_promotion(asset, price, drop)

    return add_pos_calls, add_addr_calls


# ── Триггер: record_price ─────────────────────────────────────────────────────

class TestCrashTrigger:
    def test_drop_above_threshold_enqueues_trigger(self):
        asset = "WETH"
        cpw.record_price(asset, 1600.0)   # пик окна
        cpw.record_price(asset, 1595.0)
        cpw.record_price(asset, 1520.0)   # −5% от пика 1600 → триггер
        assert cpw._triggers.qsize() == 1
        a, price, drop = cpw._triggers.get_nowait()
        assert a == asset
        assert price == 1520.0
        assert abs(drop - (1600.0 - 1520.0) / 1600.0) < 1e-9
        assert drop >= config.CRASH_DROP_PCT_PER_MIN

    def test_small_drop_no_trigger(self):
        asset = "WETH"
        cpw.record_price(asset, 1600.0)
        cpw.record_price(asset, 1590.0)   # −0.6% < 2% → нет триггера
        assert cpw._triggers.empty()

    def test_cooldown_suppresses_second_crash(self):
        asset = "WBTC"
        cpw.record_price(asset, 60_000.0)
        cpw.record_price(asset, 58_000.0)   # −3.3% → триггер 1
        assert cpw._triggers.qsize() == 1
        cpw.record_price(asset, 57_000.0)   # ещё ниже, но в пределах cooldown
        assert cpw._triggers.qsize() == 1, "второй обвал в cooldown-окне не должен триггерить"

    def test_disabled_no_trigger(self):
        asset = "WETH"
        with patch.object(config, "CRASH_PROMOTION_ENABLED", False):
            cpw.record_price(asset, 1600.0)
            cpw.record_price(asset, 1500.0)   # −6.25%, но фича выключена
        assert cpw._triggers.empty()


# ── Промоушен: _run_promotion ─────────────────────────────────────────────────

class TestPromotion:
    def test_liquidatable_promoted_to_watchlist(self):
        asset = "WETH"
        cands = ["0x" + f"{i:040x}" for i in range(3)]
        hf_map = {cands[0]: 0.98, cands[1]: 1.05, cands[2]: 1.30}  # все < 1.40
        add_pos, add_addr = _run_with_mocks(asset, 1500.0, 0.05, cands, hf_map)

        promoted = {b for b, _ in add_pos}
        assert promoted == set(cands), "все HF<1.40 кандидаты должны попасть в watchlist"

        hot = {b for addrs, prio in add_addr if prio == cpw.PRIORITY_HOT for b in addrs}
        warm = {b for addrs, prio in add_addr if prio == cpw.PRIORITY_WARM for b in addrs}
        # HF < HF_MAINTAIN_THRESHOLD(1.10) → HOT; иначе WARM
        assert hot == {cands[0], cands[1]}     # 0.98, 1.05
        assert warm == {cands[2]}              # 1.30
        assert hot.isdisjoint(warm)

    def test_above_watchlist_threshold_not_promoted(self):
        asset = "WETH"
        cands = ["0x" + f"{i:040x}" for i in range(2)]
        hf_map = {cands[0]: 0.99, cands[1]: 1.55}  # второй выше порога
        add_pos, _ = _run_with_mocks(asset, 1500.0, 0.05, cands, hf_map)
        promoted = {b for b, _ in add_pos}
        assert promoted == {cands[0]}, "HF≥1.40 не должен промоутиться"

    def test_already_watchlisted_skipped(self):
        asset = "WETH"
        cands = ["0x" + f"{i:040x}" for i in range(3)]
        hf_map = {c: 0.95 for c in cands}
        # все уже в watchlist → fetch_batch не вызывается, нет промоушена
        add_pos, add_addr = _run_with_mocks(asset, 1500.0, 0.05, cands, hf_map, watched=cands)
        assert add_pos == []
        assert add_addr == []

    def test_no_db_candidates_early_return(self):
        asset = "WETH"
        add_pos, add_addr = _run_with_mocks(asset, 1500.0, 0.05, [], {})
        assert add_pos == []
        assert add_addr == []


# ── Синтетический каскад: триггер → промоушен за один cool-цикл ────────────────

class TestSyntheticCascade:
    def test_cascade_promotes_liquidatable_in_one_cycle(self):
        """N=25 заёмщиков HF>1.40 (вне watchlist) → обвал залога −5% → один проход
        crash_promotion промоутит всех ликвидируемых (on-chain HF<1.40)."""
        asset = "WETH"

        # 1) обвал актива → триггер
        cpw.record_price(asset, 1600.0)
        cpw.record_price(asset, 1595.0)
        cpw.record_price(asset, 1520.0)   # −5%
        assert cpw._triggers.qsize() == 1
        a, price, drop = cpw._triggers.get_nowait()
        assert a == asset and drop >= 0.05 - 1e-9

        # 2) 25 DB-кандидатов; on-chain HF после обвала:
        #    10 → 0.98 (HOT), 10 → 1.25 (WARM), 5 → 1.55 (не ликвидируемы)
        cands = ["0x" + f"{i:040x}" for i in range(25)]
        hf_map = {}
        for i, b in enumerate(cands):
            hf_map[b] = 0.98 if i < 10 else (1.25 if i < 20 else 1.55)

        add_pos, add_addr = _run_with_mocks(asset, price, drop, cands, hf_map)

        promoted = {b for b, _ in add_pos}
        assert len(promoted) == 20, "промоутятся только 20 HF<1.40 (5 с HF=1.55 — нет)"

        hot = {b for addrs, prio in add_addr if prio == cpw.PRIORITY_HOT for b in addrs}
        warm = {b for addrs, prio in add_addr if prio == cpw.PRIORITY_WARM for b in addrs}
        assert len(hot) == 10 and len(warm) == 10
        assert hot.isdisjoint(warm)
        assert promoted == hot | warm
        # ни один HF=1.55 не просочился
        assert all(hf_map[b] < HF_WATCHLIST_THRESHOLD for b in promoted)
