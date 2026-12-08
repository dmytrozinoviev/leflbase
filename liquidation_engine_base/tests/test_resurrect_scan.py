"""FIX-COVERAGE-RESURRECT (2026-08-02) — inactive-borrower sweep + deep-scan staleness escape.

Regression cover for the two blind spots measured on-chain on 2026-08-02:
  B) is_active=0 was a one-way door → 58 live borrowers ($1.18M debt) invisible.
  C) deep scan trusted a stale last_hf → 20 active rows below 1.40 never re-measured.
"""

import time
from unittest.mock import patch

import pytest

import config
import db.database as db


@pytest.fixture
def temp_db():
    """le-base (2026-08-04): tests share the engine's real Postgres `borrowers`
    table (schema.sql) instead of a throwaway SQLite file — truncate around
    each test for isolation, same effective guarantee as the old per-test
    SQLite file."""
    with db.get_connection() as conn:
        conn.execute("DELETE FROM borrowers")
    yield None
    with db.get_connection() as conn:
        conn.execute("DELETE FROM borrowers")


def _add(_temp_db, addr, *, active, last_seen, last_hf=2.0, symbol="WETH", cursor=None):
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO borrowers (address, first_seen, last_seen, last_hf, total_debt_usd,"
            " total_coll_usd, last_coll_symbol, is_active, last_resurrect_check)"
            " VALUES (?,?,?,?,0,0,?,?,?)",
            (addr, last_seen, last_seen, last_hf, symbol, 1 if active else 0, cursor),
        )


class TestResurrectionCandidates:
    def test_only_inactive_returned(self, temp_db):
        _add(temp_db, "0xAlive", active=True, last_seen="2026-08-01 00:00:00")
        _add(temp_db, "0xDead", active=False, last_seen="2026-08-01 00:00:00")

        got = db.get_resurrection_candidates(10)

        assert got == ["0xDead"], "the sweep must never re-probe active borrowers"

    def test_recently_deactivated_probed_first(self, temp_db):
        """First sweep has an all-NULL cursor, so last_seen DESC decides the order.

        A borrower deactivated last week is far likelier to have re-borrowed than one
        dormant since March — this is what puts the real resurrections in slice one.
        """
        _add(temp_db, "0xMarch", active=False, last_seen="2026-03-01 00:00:00")
        _add(temp_db, "0xYesterday", active=False, last_seen="2026-08-01 18:30:54")
        _add(temp_db, "0xJune", active=False, last_seen="2026-06-15 00:00:00")

        assert db.get_resurrection_candidates(10) == ["0xYesterday", "0xJune", "0xMarch"]

    def test_stamped_rows_rotate_to_the_back(self, temp_db):
        """Without this the same stalest slice is re-probed forever and the tail starves."""
        _add(temp_db, "0xA", active=False, last_seen="2026-08-01 00:00:00")
        _add(temp_db, "0xB", active=False, last_seen="2026-07-01 00:00:00")

        assert db.get_resurrection_candidates(1) == ["0xA"]
        db.mark_resurrect_checked(["0xA"])
        assert db.get_resurrection_candidates(1) == ["0xB"], "cursor did not advance"

    def test_stamping_never_reactivates(self, temp_db):
        """Only a real debt reading via hf_batch may flip is_active — not the sweep."""
        _add(temp_db, "0xDead", active=False, last_seen="2026-08-01 00:00:00")

        db.mark_resurrect_checked(["0xDead"])

        with db.get_connection() as conn:
            active = conn.execute(
                "SELECT is_active FROM borrowers WHERE address='0xDead'"
            ).fetchone()[0]
        assert active == 0, "sweep must not churn dead rows back into the watchlist"

    def test_empty_list_is_a_noop(self, temp_db):
        db.mark_resurrect_checked([])  # must not raise


class TestDeepScanStalenessEscape:
    def test_stale_row_included_despite_safe_hf(self, temp_db):
        """The regression: last_hf=1.6 is outside the WETH band (<1.4), so before the
        escape this row was excluded forever however far the real HF had drifted."""
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 10 * 86400))
        _add(temp_db, "0xStale", active=True, last_seen=old, last_hf=1.6, symbol="WETH")

        assert "0xStale" in db.get_deep_scan_borrowers()

    def test_fresh_safe_row_still_skipped(self, temp_db):
        """The escape is a staleness floor, not a widening of the HF bands — the
        deeply-safe base must still be skipped so the RPC burst stays bounded."""
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        _add(temp_db, "0xFreshSafe", active=True, last_seen=now, last_hf=1.6, symbol="WETH")

        assert "0xFreshSafe" not in db.get_deep_scan_borrowers()

    def test_inactive_stale_row_still_excluded(self, temp_db):
        """Deep scan stays is_active=1 only; inactive rows are the sweep's job."""
        old = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 30 * 86400))
        _add(temp_db, "0xDeadStale", active=False, last_seen=old, last_hf=1.6)

        assert "0xDeadStale" not in db.get_deep_scan_borrowers()


class TestResurrectScanWorker:
    """_resurrect_scan() forwards ONLY borrowers that actually carry debt."""

    def _run(self, candidates, accounts):
        import workers.position_refresh_worker as prw

        with patch.object(db, "get_resurrection_candidates", return_value=candidates), \
             patch.object(db, "mark_resurrect_checked") as stamp, \
             patch.object(prw, "_get_cold_w3"), \
             patch.object(prw, "_mark_cold_ok"), \
             patch.object(prw, "add_borrowers") as enqueue, \
             patch.object(prw, "AaveHFFetcher") as fetcher_cls:
            fetcher_cls.return_value.fetch_batch.return_value = accounts
            result = prw._resurrect_scan()
        return result, enqueue, stamp

    def test_only_borrowers_with_debt_are_enqueued(self):
        """fetch_batch drops totalDebtBase==0, so a row is re-activated exactly when it
        genuinely holds debt again — never the ~161k dead rows."""
        (probed, revived, debt, _dust), enqueue, stamp = self._run(
            candidates=["0xA", "0xB"],
            accounts=[{"address": "0xA", "debt_usd": 13155.0, "hf": 1.01}],
        )

        assert (probed, revived) == (2, 1)
        assert debt == pytest.approx(13155.0)
        assert enqueue.call_args[0][0] == ["0xA"]

    def test_all_probed_rows_are_stamped_not_just_revived(self):
        """Stamping only the revived ones would re-probe the same slice every cycle."""
        _, _, stamp = self._run(
            candidates=["0xA", "0xB"],
            accounts=[{"address": "0xA", "debt_usd": 5000.0, "hf": 1.2}],
        )

        assert sorted(stamp.call_args[0][0]) == ["0xA", "0xB"]

    def test_nothing_enqueued_when_all_stay_dead(self):
        (probed, revived, debt, _dust), enqueue, _ = self._run(
            candidates=["0xA", "0xB"], accounts=[]
        )

        assert (probed, revived, debt) == (2, 0, 0.0)
        enqueue.assert_not_called()

    def test_empty_candidate_set_short_circuits(self):
        import workers.position_refresh_worker as prw

        with patch.object(db, "get_resurrection_candidates", return_value=[]), \
             patch.object(prw, "_get_cold_w3") as w3:
            assert prw._resurrect_scan() == (0, 0, 0.0, 0)
            w3.assert_not_called(), "must not touch RPC when there is nothing to probe"

    def test_rpc_failure_does_not_stamp_the_batch(self):
        """An RPC error is not evidence a borrower is dead. Stamping on failure would
        rotate the row to the back and hide it for a full sweep."""
        import workers.position_refresh_worker as prw

        with patch.object(db, "get_resurrection_candidates", return_value=["0xA"]), \
             patch.object(db, "mark_resurrect_checked") as stamp, \
             patch.object(prw, "_get_cold_w3"), \
             patch.object(prw, "_on_cold_429", return_value=False), \
             patch.object(prw, "add_borrowers"), \
             patch.object(prw, "AaveHFFetcher") as fetcher_cls:
            fetcher_cls.return_value.fetch_batch.side_effect = Exception("boom")
            probed, revived, _, _ = prw._resurrect_scan()

        assert (probed, revived) == (0, 0)
        assert stamp.call_args[0][0] == []


class TestConfigKnobs:
    def test_sweep_is_enabled_and_bounded(self):
        assert config.RESURRECT_SCAN_ENABLED is True
        assert config.RESURRECT_SCAN_BATCH > 0
        assert config.RESURRECT_SCAN_INTERVAL_SEC > 0
        # Must match the hf_batch BUG-89 cap: >20 sub-calls per aggregate3 risks OOG
        # on free RPCs.
        assert config.RESURRECT_PROBE_CHUNK <= 20


class TestBackpressureRetry:
    """Regression for the 2026-08-02 live miss: the sweep paid for 200 multicalls, the
    queue silently discarded the whole batch, and the cursor still advanced — so those
    rows would not be re-probed for a full ~40h sweep."""

    def _run(self, accepted):
        import workers.position_refresh_worker as prw

        with patch.object(db, "get_resurrection_candidates", return_value=["0xA", "0xB"]), \
             patch.object(db, "mark_resurrect_checked") as stamp, \
             patch.object(prw, "_get_cold_w3"), \
             patch.object(prw, "_mark_cold_ok"), \
             patch.object(prw, "add_borrowers", return_value=accepted) as enqueue, \
             patch.object(prw, "AaveHFFetcher") as fetcher_cls:
            fetcher_cls.return_value.fetch_batch.return_value = [
                {"address": "0xA", "debt_usd": 500.0, "hf": 1.1}
            ]
            prw._resurrect_scan()
        return enqueue, stamp

    def test_revived_left_unstamped_when_batch_dropped(self):
        _, stamp = self._run(accepted=0)

        stamped = stamp.call_args[0][0]
        assert "0xA" not in stamped, "dropped revivals must be retried next cycle"
        assert "0xB" in stamped, "dead rows are still resolved — the probe IS the result"

    def test_everything_stamped_when_accepted(self):
        _, stamp = self._run(accepted=1)

        assert sorted(stamp.call_args[0][0]) == ["0xA", "0xB"]

    def test_enqueued_at_warm_not_cold(self):
        """COLD is dropped wholesale above qsize 5000 and the 2h deep scan queues 10000."""
        import queues.borrowers_queue as bq

        enqueue, _ = self._run(accepted=1)
        assert enqueue.call_args[1]["priority"] == bq.PRIORITY_WARM


class TestQueueReturnsAcceptedCount:
    def test_returns_number_enqueued(self):
        import queues.borrowers_queue as bq

        bq._q.queue.clear(); bq._in_queue.clear()
        assert bq.add_borrowers(["0x1", "0x2"], priority=bq.PRIORITY_WARM) == 2

    def test_returns_zero_on_soft_backpressure(self):
        import queues.borrowers_queue as bq

        bq._q.queue.clear(); bq._in_queue.clear()
        bq.add_borrowers([f"0x{i:040x}" for i in range(bq._BACKPRESSURE_THRESHOLD + 10)],
                         priority=bq.PRIORITY_WARM)
        assert bq.add_borrowers(["0xLate"], priority=bq.PRIORITY_COLD) == 0
        bq._q.queue.clear(); bq._in_queue.clear()

    def test_empty_input_returns_zero(self):
        import queues.borrowers_queue as bq

        assert bq.add_borrowers([]) == 0


class TestDustFloor:
    """Re-admitting dust re-opens the evict→re-queue→evict loop the C2 fix closed.

    Measured after the first two live sweeps (2026-08-02): 2056 of 2615 re-activated
    rows held < $1 of debt ($125 across all of them), and the resulting breakdown demand
    pushed watchlist liq_price p95 age from 633s to 1343s against a 120s budget.
    """

    def _run(self, accounts):
        import workers.position_refresh_worker as prw

        with patch.object(db, "get_resurrection_candidates",
                          return_value=[a["address"] for a in accounts] or ["0xX"]), \
             patch.object(db, "mark_resurrect_checked") as stamp, \
             patch.object(prw, "_get_cold_w3"), \
             patch.object(prw, "_mark_cold_ok"), \
             patch.object(prw, "add_borrowers", return_value=99) as enqueue, \
             patch.object(prw, "AaveHFFetcher") as fetcher_cls:
            fetcher_cls.return_value.fetch_batch.return_value = accounts
            result = prw._resurrect_scan()
        return result, enqueue, stamp

    def test_dust_is_not_resurrected(self):
        (_, revived, debt, dust), enqueue, _ = self._run(
            [{"address": "0xDust", "debt_usd": 0.02, "hf": 0.93}]
        )

        assert (revived, dust) == (0, 1)
        assert debt == 0.0
        enqueue.assert_not_called()

    def test_real_debt_still_resurrected(self):
        (_, revived, debt, dust), enqueue, _ = self._run(
            [{"address": "0xReal", "debt_usd": 16493.0, "hf": 1.185}]
        )

        assert (revived, dust) == (1, 0)
        assert enqueue.call_args[0][0] == ["0xReal"]

    def test_dust_is_still_stamped(self):
        """We got our answer for it — it just is not worth resurrecting. Leaving it
        unstamped would re-probe the same dust every cycle forever."""
        _, _, stamp = self._run([{"address": "0xDust", "debt_usd": 0.5, "hf": 1.0}])

        assert "0xDust" in stamp.call_args[0][0]

    def test_floor_is_stricter_than_engine_min_debt(self):
        """MIN_DEBT_USD=0.1 governs live positions we already track; this floor governs
        whether a row we previously judged dead is worth bringing back."""
        assert config.RESURRECT_MIN_DEBT_USD > config.MIN_DEBT_USD
