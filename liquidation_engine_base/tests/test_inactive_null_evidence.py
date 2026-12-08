"""FIX-INACTIVE-NULL-EVIDENCE (2026-08-02).

Root cause behind FIX-COVERAGE-RESURRECT: mark_borrower_inactive() is a permanent
removal (get_deep_scan_borrowers filters is_active=1), and the guard deciding it
collapsed "never measured" (NULL) into "no debt" via `float(None or 0) > 100`.

Measured on the live DB 2026-08-02: 65,207 of ~161k inactive rows had NULL
total_debt_usd AND NULL last_hf — blacklisted before ever being looked at.
"""

import pytest

import db.database as db
from workers.position_breakdown_worker import (
    _should_blacklist_on_empty_positions as decide,
    _UNTRACKED_PAIR_DEBT_FLOOR_USD as FLOOR,
)


class TestNeverMeasuredIsNotDead:
    """The regression: absence of evidence must not read as evidence of zero debt."""

    def test_null_debt_is_not_blacklisted(self):
        blacklist, why = decide({"total_debt_usd": None})

        assert blacklist is False
        assert "never measured" in why

    def test_missing_row_is_not_blacklisted(self):
        blacklist, why = decide(None)

        assert blacklist is False
        assert "never measured" in why

    def test_unparseable_debt_is_not_blacklisted(self):
        """Garbage is not proof of zero either — stay conservative."""
        blacklist, _ = decide({"total_debt_usd": "junk"})

        assert blacklist is False

    def test_db_row_null_behaves_like_dict(self):
        """DB reads return a DictRow (psycopg2), not a plain dict — the guard must
        handle both, and a NULL column surfaces as None through either accessor."""
        with db.get_connection() as conn:
            conn.execute("INSERT INTO borrowers (address, first_seen, last_seen) "
                         "VALUES ('0xNULLEVIDENCE', ?, ?)", (db._now(), db._now()))
            row = conn.execute(
                "SELECT address, total_debt_usd FROM borrowers WHERE address = ?",
                ("0xNULLEVIDENCE",),
            ).fetchone()
            conn.execute("DELETE FROM borrowers WHERE address = ?", ("0xNULLEVIDENCE",))

        assert decide(row)[0] is False


class TestMeasuredRowsStillDecided:
    """The original BUG-90 behaviour must survive the fix."""

    def test_measured_zero_debt_is_blacklisted(self):
        blacklist, why = decide({"total_debt_usd": 0.0})

        assert blacklist is True
        assert "repaid" in why

    def test_debt_above_floor_is_untracked_pair_not_dead(self):
        blacklist, why = decide({"total_debt_usd": FLOOR + 1})

        assert blacklist is False
        assert "untracked pair" in why

    def test_debt_at_floor_is_treated_as_repaid(self):
        """Boundary is exclusive: the guard blacklists at exactly the floor."""
        assert decide({"total_debt_usd": FLOOR})[0] is True

    @pytest.mark.parametrize("debt", [0.0, 1.0, 99.0])
    def test_dust_below_floor_still_blacklisted(self, debt):
        """Unchanged from BUG-90/C2: dust must stay evictable or breakdown loops
        forever (evict → deep scan re-queue → evict)."""
        assert decide({"total_debt_usd": debt})[0] is True


class TestReasonIsLoggable:
    def test_every_branch_returns_a_nonempty_reason(self):
        for row in (None, {"total_debt_usd": None}, {"total_debt_usd": 0.0},
                    {"total_debt_usd": 1e6}, {"total_debt_usd": "x"}):
            _, why = decide(row)
            assert isinstance(why, str) and why
