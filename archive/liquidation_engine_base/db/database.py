from datetime import datetime, timedelta
import os
import pathlib
import time

from contextlib import contextmanager
import psycopg2
import psycopg2.extras
import psycopg2.pool
from web3 import Web3

import config


SCHEMA_PATH = pathlib.Path(__file__).parent / "schema.sql"

# NUMERIC (from ROUND(...::numeric, N) — Postgres's ROUND has no double-precision
# overload) would otherwise come back as Decimal, and this codebase mixes those
# results with plain floats (e.g. tg/bot.py profit math) — Decimal - float raises
# TypeError. Cast NUMERIC → float at the driver level, once, matching sqlite3's
# (untyped) float behavior everywhere instead of patching every call site.
psycopg2.extensions.register_type(psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "DEC2FLOAT",
    lambda value, curs: float(value) if value is not None else None,
))

# le-base (Base fork, 2026-08-04): SQLite → Postgres. v3/Arbitrum's SQLite
# file-lock model caused three separate documented production incidents
# (FIX-WAL-LOCK, FIX-DB-LOCK-30S, the 2026-05-29 rsync-WAL prod-DB destruction)
# — all single-writer contention that Postgres's MVCC removes structurally.
# No PRAGMA/busy_timeout/journal_mode equivalent is needed here for that reason.
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql:///liquidation_engine_base?host=localhost"
)

_POOL: "psycopg2.pool.ThreadedConnectionPool | None" = None


def _pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _POOL
    if _POOL is None:
        _POOL = psycopg2.pool.ThreadedConnectionPool(2, 32, dsn=DATABASE_URL)
    return _POOL


# ─────────────────────────────────────────────
# Timestamp helpers — ISO-8601 strings for human-readable DB
# ─────────────────────────────────────────────

def _now() -> str:
    """Current local time as 'YYYY-MM-DD HH:MM:SS'."""
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _since_hours(hours: float) -> str:
    """ISO string for N hours ago."""
    return (datetime.now() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')


def _from_unix(ts: float) -> str:
    """Convert unix timestamp float to ISO string (for external callers that still use time.time())."""
    return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')


class _PGConnection:
    """sqlite3.Connection-shaped wrapper around a pooled psycopg2 connection.

    Every call site in this module (155+) was written against sqlite3's
    `conn.execute(sql, params) -> Cursor` convenience shortcut, which psycopg2
    doesn't have (it requires an explicit `conn.cursor()`). Rather than touch
    every call site, this wrapper reproduces that shortcut, translates `?`
    positional placeholders to psycopg2's `%s` in the query text (SQL text in
    this codebase never otherwise contains a literal `?`), and uses
    psycopg2.extras.DictCursor so rows support sqlite3.Row's dual access
    (`row[0]`, `row["col"]`, and `dict(row)`), all verified equivalent.
    """

    def __init__(self, raw):
        self._raw = raw

    def execute(self, query: str, params=()):
        cur = self._raw.cursor(cursor_factory=psycopg2.extras.DictCursor)
        cur.execute(query.replace("?", "%s"), params)
        return cur

    def executemany(self, query: str, seq_of_params):
        cur = self._raw.cursor()
        cur.executemany(query.replace("?", "%s"), seq_of_params)
        return cur

    def executescript(self, script: str):
        cur = self._raw.cursor()
        cur.execute(script)
        cur.close()

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()


@contextmanager
def get_connection():
    raw = _pool().getconn()
    conn = _PGConnection(raw)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        _pool().putconn(raw)


def init_db():
    """Fresh install only — le-base starts cold, so the schema is just applied
    once. (v3/Arbitrum's init_db() replayed ~20 exception-swallowing `ALTER
    TABLE ADD COLUMN` blocks to evolve a live production DB over time; that
    history has been folded directly into schema.sql's CREATE TABLE statements
    since there's no existing data to migrate.) `schema_migrations` is in
    place for whenever a REAL future migration is needed."""
    schema = SCHEMA_PATH.read_text()
    with get_connection() as conn:
        conn.executescript(schema)
    _migrate()
    from services.url_mask import mask_dsn   # BR2b (F10): без пароля в журнале
    print(f"[DB] initialized at {mask_dsn(DATABASE_URL)}")


# Первая НАСТОЯЩАЯ миграция le-base. `init_db` выше применяет schema.sql целиком, но
# `CREATE TABLE IF NOT EXISTS` существующую таблицу не меняет — на живой БД Virginia
# новая колонка появится только отсюда. Версии монотонны, каждая идемпотентна и
# записывается в `schema_migrations` ПОСЛЕ успешного применения.
#
# ⚠️ Индексы по мигрируемым колонкам создавать ТОЛЬКО здесь, никогда в schema.sql:
# на свежей БД порядок совпадёт, на живой — CREATE INDEX выполнится раньше ALTER
# и уронит запуск ([[reference-dashboard-schema-migration-order]]).
_MIGRATIONS: list = [
    # v1 (G4, пролив 2026-09-02): роутер vs солвер в missed_liquidations.
    (1, ["ALTER TABLE missed_liquidations ADD COLUMN IF NOT EXISTS solver TEXT"]),
]


def _migrate() -> None:
    try:
        with get_connection() as conn:
            done = {r[0] for r in conn.execute(
                "SELECT version FROM schema_migrations").fetchall()}
    except Exception as e:
        print(f"[DB] migrate: не смог прочитать schema_migrations ({e}) — пропускаю")
        return
    for version, statements in _MIGRATIONS:
        if version in done:
            continue
        try:
            with get_connection() as conn:
                for sql in statements:
                    conn.execute(sql)
                conn.execute("INSERT INTO schema_migrations (version) VALUES (?)",
                             (version,))
            print(f"[DB] migration {version} applied")
        except Exception as e:
            # Не роняем старт движка из-за телеметрической колонки, но и не молчим:
            # незамеченная неудачная миграция — это писатель, падающий на каждой строке.
            print(f"[DB] ⚠️ migration {version} FAILED: {type(e).__name__}: {e}")


# ─────────────────────────────────────────────
# Borrowers
# ─────────────────────────────────────────────

def get_borrower(address: str):
    """Return single borrower row by address, or None."""
    with get_connection() as conn:
        return conn.execute(
            "SELECT address, first_seen, last_seen, last_hf, total_debt_usd FROM borrowers WHERE address = ?",
            (address,),
        ).fetchone()


def upsert_borrower(
    address: str,
    hf: float,
    debt_usd: float,
    coll_usd: float,
    coll_price: float | None = None,
    debt_price: float | None = None,
    coll_symbol: str | None = None,
):
    """Upsert borrower row.

    coll_price/debt_price: USD price of the borrower's primary collateral/debt at
    the moment `hf` was measured. Used as the HF-projection baseline by the
    admission queries (get_admission_candidates_by_*). When None (callers that
    don't know the symbols — borrow_scanner, liquidation_call_monitor), the
    existing baseline is preserved via COALESCE so it is never wiped to 0.

    coll_symbol: primary collateral symbol (e.g. "WETH", "ARB"). Used by the
    asset-aware deep scan to pick a per-asset HF threshold. When None, the prior
    value is preserved via COALESCE (never wiped).
    """
    now = _now()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO borrowers
                (address, first_seen, last_seen, last_hf, total_debt_usd, total_coll_usd,
                 last_coll_price, last_debt_price, last_coll_symbol, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            ON CONFLICT(address) DO UPDATE SET
                last_seen        = excluded.last_seen,
                last_hf          = excluded.last_hf,
                total_debt_usd   = excluded.total_debt_usd,
                total_coll_usd   = excluded.total_coll_usd,
                last_coll_price  = COALESCE(excluded.last_coll_price, borrowers.last_coll_price),
                last_debt_price  = COALESCE(excluded.last_debt_price, borrowers.last_debt_price),
                last_coll_symbol = COALESCE(excluded.last_coll_symbol, borrowers.last_coll_symbol),
                is_active        = 1
            """,
            (address, now, now, hf, debt_usd, coll_usd, coll_price, debt_price, coll_symbol),
        )


def insert_borrowers_bulk(addresses: list[str], now: str) -> int:
    """
    ON CONFLICT DO NOTHING для списка адресов — не перезаписывает существующие HF/debt данные.
    Используется subgraph_sync и scan_historical для массового импорта.
    Возвращает кол-во реально вставленных строк (не existed).
    """
    rows = [(addr, now, now) for addr in addresses]
    with get_connection() as conn:
        cur = conn.executemany(
            "INSERT INTO borrowers (address, first_seen, last_seen, is_active) VALUES (?, ?, ?, 1) "
            "ON CONFLICT (address) DO NOTHING",
            rows,
        )
        return cur.rowcount


def mark_borrower_inactive(address: str):
    with get_connection() as conn:
        conn.execute(
            "UPDATE borrowers SET is_active = 0 WHERE address = ?",
            (address,),
        )


def get_active_borrowers(limit: int | None = None, max_hf: float | None = None) -> list[str]:
    sql = "SELECT address FROM borrowers WHERE is_active = 1"
    if max_hf is not None:
        # Step 1 (2026-05-29): skip the deeply-safe over-collateralized base. last_hf<=0
        # means never scanned → always include so the scan can discover it. Index
        # idx_borrowers_hf keeps this cheap.
        sql += f" AND (last_hf <= 0 OR last_hf < {float(max_hf)})"
    if limit is not None:
        # F17a: cap deep_scan re-queue volume; freshest borrowers first.
        sql += f" ORDER BY last_seen DESC LIMIT {int(limit)}"
    with get_connection() as conn:
        rows = conn.execute(sql).fetchall()
    return [row["address"] for row in rows]


def get_deep_scan_borrowers(limit: int | None = None) -> list[str]:
    """Asset-aware deep-scan candidate set (2026-05-29 RPC free-pool drain fix).

    Applies a per-asset HF threshold so the 2h deep scan re-queues only borrowers
    that could plausibly drift into liquidation before the next scan:
      - LOW-VOL collateral (ETH/BTC + ETH-tracking LSTs) → narrow band (DEEP_SCAN_HF_LOW_VOL).
        These can't crash ~30% in 2h; LST depeg is caught real-time via attack_window_refresh.
      - HIGH-VOL alts (ARB/AAVE/LINK/GMX) → wide band (DEEP_SCAN_HF_HIGH_VOL). They can drop
        30%+ fast, so keep the discovery safety net broad.
      - Unclassified collateral (last_coll_symbol NULL, not yet populated by hf_batch) →
        flat fallback (DEEP_SCAN_HF_DEFAULT); savings ramp up as symbols populate.
      - Never-scanned rows (last_hf<=0) → always included so the scan discovers them.

    Replaces get_active_borrowers(limit=10000) in the deep scan; the broad ETH/BTC base
    (HF≥2.0) is excluded → no more 500-request burst overflowing arb1 onto the free pool.
    """
    low_syms = sorted(config.DEEP_SCAN_LOW_VOL_COLLATERAL)
    placeholders = ",".join("?" for _ in low_syms)
    base = (
        "SELECT address FROM borrowers WHERE is_active = 1 AND ("
        "  last_hf IS NULL OR last_hf <= 0"  # never scanned → discover + populate symbol
        # FIX 2026-06-19: was `last_hf <= 0` only — NULL last_hf (9.9k never-scanned rows)
        # evaluates NULL<=0 → NULL → falsy, so they were silently EXCLUDED from discovery
        # despite the intent. NULL IS NULL catches them → они наконец дискаверятся.
        f" OR (last_coll_symbol IN ({placeholders}) AND last_hf < {float(config.DEEP_SCAN_HF_LOW_VOL)})"
        f" OR (last_coll_symbol IS NOT NULL AND last_coll_symbol NOT IN ({placeholders}) AND last_hf < {float(config.DEEP_SCAN_HF_HIGH_VOL)})"
        f" OR (last_coll_symbol IS NULL AND last_hf < {float(config.DEEP_SCAN_HF_DEFAULT)})"
        # FIX-COVERAGE-RESURRECT part C (2026-08-02): staleness escape. Every band above
        # is evaluated against a POSSIBLY STALE last_hf, so a row frozen at 1.6 stays
        # excluded from the WETH band (<1.4) however far the real HF has since drifted.
        # Measured 2026-08-02: 20 active rows unscanned >2 weeks were actually below 1.40
        # on-chain ($143k debt, one at HF 1.02). Anything unscanned longer than
        # DEEP_SCAN_MAX_STALE_DAYS is re-measured regardless of what its stale HF claims —
        # this is a floor on staleness, not a widening of the HF bands, so the deeply-safe
        # base is still skipped for the first DEEP_SCAN_MAX_STALE_DAYS of every cycle.
        f" OR last_seen < (NOW() AT TIME ZONE 'UTC') - INTERVAL '{float(config.DEEP_SCAN_MAX_STALE_DAYS)} days'"
        ")"
    )
    params = low_syms + low_syms
    with get_connection() as conn:
        if limit is None:
            rows = conn.execute(base, params).fetchall()
            return [row["address"] for row in rows]
        # Stalest-first rotation (FIX coverage-gap 2026-06-19). The old freshest-first cap
        # (ORDER BY last_seen DESC LIMIT) permanently STARVED the stale tail once the
        # eligible set exceeded `limit`: eligible ~13.5k (≈9.9k never-scanned NULL rows
        # included after the NULL fix above) vs cap 10k → the same freshest 10k got
        # re-scanned every cycle while ~79% of active borrowers went >7 days without a
        # re-scan, so genuine near-liq drifters (e.g. WETH/WETH HF=1.0028, $90k debt)
        # never entered the watchlist.
        #
        # Re-scanning the FRESHEST is low value (their HF was just measured; watchlisted
        # near-liq are kept fresh independently by the price/attack-refresh path). So order
        # OLDEST-first (NULL = never-scanned sorts as oldest via COALESCE): each 2h cycle
        # drains the stalest `limit`, those get last_seen=now and rotate to the back, the
        # next-stalest surface next cycle → full base covered in a few cycles, no starvation.
        # Total stays capped at `limit` → RPC burst size unchanged, only ordering.
        rows = conn.execute(
            # last_seen is NOT NULL (schema.sql) so no COALESCE fallback is needed —
            # the SQLite-era COALESCE(last_seen, '0') would fail in Postgres anyway,
            # since '0' can't parse as a TIMESTAMP literal regardless of whether the
            # NULL branch is ever hit.
            f"{base} ORDER BY last_seen ASC LIMIT {int(limit)}", params
        ).fetchall()
        return [r["address"] for r in rows]


def get_resurrection_candidates(limit: int) -> list[str]:
    """FIX-COVERAGE-RESURRECT (2026-08-02): inactive borrowers due for a re-check.

    mark_borrower_inactive() is otherwise a one-way door — get_deep_scan_borrowers()
    filters is_active=1, so a borrower who repays leaves our universe permanently and
    is invisible when they re-borrow. Rotates oldest-checked-first (NULL = never
    checked sorts first) so a capped slice per cycle sweeps the whole inactive base.

    Secondary sort is last_seen DESC — on the first sweep every row has a NULL cursor,
    so this is what decides who gets probed first, and a borrower deactivated last week
    is far likelier to have re-borrowed than one dormant since March. The 58 live
    resurrections measured on 2026-08-02 all sat inside the 1370 rows deactivated after
    06-15, i.e. the very front of this ordering — reached in the first slice, not in 40h.
    """
    with get_connection() as conn:
        rows = conn.execute(
            # Postgres ASC defaults to NULLS LAST (opposite of the SQLite-era
            # COALESCE(..., '0') trick this replaced) — NULLS FIRST makes
            # never-checked rows sort first, as intended.
            "SELECT address FROM borrowers WHERE is_active = 0 "
            "ORDER BY last_resurrect_check ASC NULLS FIRST, last_seen DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [row["address"] for row in rows]


def mark_resurrect_checked(addresses: list[str]):
    """Advance the rotation cursor for probed inactive rows.

    Stamps ALL probed addresses, not just the resurrected ones — otherwise the same
    stalest slice would be re-probed every cycle and the tail would starve (the exact
    failure mode the 2026-06-19 deep-scan oldest-first fix addressed). Deliberately
    does NOT touch is_active: only a real debt reading via hf_batch → upsert_borrower
    may re-activate a row, so dead borrowers never churn back into the watchlist.
    """
    if not addresses:
        return
    now = _now()
    with get_connection() as conn:
        conn.executemany(
            "UPDATE borrowers SET last_resurrect_check = ? WHERE address = ?",
            [(now, a) for a in addresses],
        )


def get_all_borrower_addresses() -> list[str]:
    """All known borrowers (active + inactive). Used by subgraph_sync to avoid
    re-queuing historical inactive addresses as 'fresh'."""
    with get_connection() as conn:
        rows = conn.execute("SELECT address FROM borrowers").fetchall()
    return [row["address"] for row in rows]


def upsert_protocol_borrower(
    address: str,
    protocol: str,
    hf: float = 0.0,
    debt_usd: float = 0.0,
    coll_usd: float = 0.0,
    is_liquidatable: int = 0,
):
    """Upsert a borrower for a non-Aave protocol (Radiant, Compound, Spark, ...)."""
    try:
        address = Web3.to_checksum_address(address)
    except Exception:
        pass
    import time as _time
    now = _now()
    hf_ts = _time.time() if hf > 0 else 0.0
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO protocol_borrowers
                (address, protocol, first_seen, last_seen, last_hf, is_liquidatable,
                 debt_usd, coll_usd, is_active, hf_updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(address, protocol) DO UPDATE SET
                last_seen       = excluded.last_seen,
                last_hf         = CASE WHEN excluded.last_hf > 0 THEN excluded.last_hf ELSE protocol_borrowers.last_hf END,
                hf_updated_at   = CASE WHEN excluded.last_hf > 0 THEN excluded.hf_updated_at ELSE protocol_borrowers.hf_updated_at END,
                is_liquidatable = CASE WHEN excluded.last_hf > 0 THEN excluded.is_liquidatable ELSE protocol_borrowers.is_liquidatable END,
                debt_usd        = CASE WHEN excluded.debt_usd > 0 THEN excluded.debt_usd ELSE protocol_borrowers.debt_usd END,
                coll_usd        = CASE WHEN excluded.coll_usd > 0 THEN excluded.coll_usd ELSE protocol_borrowers.coll_usd END,
                is_active       = 1
            """,
            (address, protocol, now, now, hf, is_liquidatable, debt_usd, coll_usd, hf_ts),
        )


_UPSERT_HF_SQL = """
    INSERT INTO protocol_borrowers
        (address, protocol, first_seen, last_seen, last_hf, is_liquidatable,
         debt_usd, coll_usd, is_active, hf_updated_at)
    VALUES %s
    ON CONFLICT(address, protocol) DO UPDATE SET
        last_seen       = excluded.last_seen,
        last_hf         = CASE WHEN excluded.last_hf > 0 THEN excluded.last_hf ELSE protocol_borrowers.last_hf END,
        hf_updated_at   = CASE WHEN excluded.last_hf > 0 THEN excluded.hf_updated_at ELSE protocol_borrowers.hf_updated_at END,
        is_liquidatable = CASE WHEN excluded.last_hf > 0 THEN excluded.is_liquidatable ELSE protocol_borrowers.is_liquidatable END,
        debt_usd        = CASE WHEN excluded.debt_usd > 0 THEN excluded.debt_usd ELSE protocol_borrowers.debt_usd END,
        coll_usd        = CASE WHEN excluded.coll_usd > 0 THEN excluded.coll_usd ELSE protocol_borrowers.coll_usd END,
        is_active       = 1
"""


def upsert_protocol_borrowers_hf_bulk(rows: list, protocol: str) -> int:
    """MRB (18.11): то же, что upsert_protocol_borrower на каждую строку, но ОДНОЙ транзакцией и одним
    INSERT … VALUES … ON CONFLICT (execute_values). rows — [(address, hf, debt_usd, coll_usd, is_liquidatable)].
    Было: ~700 отдельных транзакций с commit за цикл morpho_refresh (≈12 с) — CPU потока и Postgres.
    Дубли адреса в пачке схлопываются (последний выигрывает — как при последовательных upsert'ах; Postgres
    не даёт ON CONFLICT обновить одну строку дважды за оператор). Возвращает число записанных строк."""
    if not rows:
        return 0
    import time as _time
    now = _now()
    t = _time.time()
    by_addr: dict = {}
    for address, hf, debt_usd, coll_usd, is_liq in rows:
        try:
            a = Web3.to_checksum_address(address)
        except Exception:
            a = address
        hf = float(hf)
        by_addr[a] = (a, protocol, now, now, hf, int(is_liq), float(debt_usd), float(coll_usd), 1,
                      t if hf > 0 else 0.0)
    with get_connection() as conn:
        cur = conn._raw.cursor()
        psycopg2.extras.execute_values(cur, _UPSERT_HF_SQL, list(by_addr.values()), page_size=1000)
        cur.close()
    return len(by_addr)


def upsert_protocol_borrowers_bulk(addresses: list, protocol: str) -> int:
    """Bulk-upsert addresses into a protocol census in ONE transaction (subgraph sync /
    deep backfill). Seeds identity only (no HF/debt) and reactivates known rows; existing
    HF/debt data is preserved. Returns the number of rows written. Idempotent."""
    if not addresses:
        return 0
    now = _now()
    rows = []
    for a in addresses:
        try:
            rows.append((Web3.to_checksum_address(a), protocol, now, now))
        except Exception:
            continue
    if not rows:
        return 0
    with get_connection() as conn:
        conn.executemany(
            """
            INSERT INTO protocol_borrowers
                (address, protocol, first_seen, last_seen, last_hf, is_liquidatable,
                 debt_usd, coll_usd, is_active, hf_updated_at)
            VALUES (?, ?, ?, ?, 0.0, 0, 0.0, 0.0, 1, 0.0)
            ON CONFLICT(address, protocol) DO UPDATE SET
                last_seen = excluded.last_seen,
                is_active = 1
            """,
            rows,
        )
    return len(rows)


def get_protocol_borrowers(protocol: str, active_only: bool = True) -> list[str]:
    """Return borrower addresses for a given protocol."""
    with get_connection() as conn:
        if active_only:
            rows = conn.execute(
                "SELECT address FROM protocol_borrowers WHERE protocol=? AND is_active=1",
                (protocol,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT address FROM protocol_borrowers WHERE protocol=?",
                (protocol,),
            ).fetchall()
    return [row["address"] for row in rows]


def get_protocol_zero_debt_borrowers(protocol: str, limit: int = 500) -> list[str]:
    """Return active borrowers with debt_usd=0 — candidates for zombie pruning."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT address FROM protocol_borrowers "
            "WHERE protocol=? AND is_active=1 AND debt_usd=0 LIMIT ?",
            (protocol, limit),
        ).fetchall()
    return [row["address"] for row in rows]


def count_protocol_borrowers(protocol: str) -> int:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM protocol_borrowers WHERE protocol=? AND is_active=1",
            (protocol,),
        ).fetchone()
    return row[0]


def get_protocol_top_positions(protocol: str, limit: int = 5) -> list[dict]:
    """Return top N active protocol borrowers with lowest HF (most at risk).
    Only returns rows where last_hf > 0 (has been computed by scanner)."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT address, last_hf, debt_usd, coll_usd, is_liquidatable
            FROM protocol_borrowers
            WHERE protocol=? AND is_active=1 AND last_hf >= 0.001 AND debt_usd > 0
              AND (last_hf >= 1.0 OR is_liquidatable = 1)
            ORDER BY last_hf ASC, debt_usd DESC
            LIMIT ?
            """,
            (protocol, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def get_protocol_hf_buckets(protocol: str, fresh_sec: float = 300.0) -> dict:
    """Return HF distribution buckets for active protocol borrowers with known HF.

    fresh_sec: positions with hf_updated_at older than this are counted in
               stale_liquidatable (shown with ⚠️ in TG instead of as real alerts).
               Default 300s — any scan cycle that completed within 5 min is fresh.
    """
    import time as _t
    cutoff = _t.time() - fresh_sec
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT last_hf, hf_updated_at, is_liquidatable FROM protocol_borrowers "
            "WHERE protocol=? AND is_active=1 AND last_hf > 0 AND debt_usd > 0",
            (protocol,),
        ).fetchall()
    buckets = {
        "<1.00": 0, "1.00-1.02": 0, "1.02-1.05": 0, "1.05-1.10": 0, "1.10+": 0,
        "total_with_hf": 0,
        "stale_liquidatable": 0,  # HF<1 but not confirmed liquidatable or data stale
    }
    for row in rows:
        hf = row[0]
        hf_ts = row[1] or 0.0
        is_liq_flag = row[2]
        is_fresh = hf_ts >= cutoff
        buckets["total_with_hf"] += 1
        if hf < 1.00:
            if is_fresh and is_liq_flag:
                # Fresh scan + scanner confirmed liquidatable (is_liquidatable=1).
                # BUG-C33: cold pool false positives have is_liquidatable=0 → stale bucket.
                buckets["<1.00"] += 1
            else:
                buckets["stale_liquidatable"] += 1
        elif hf < 1.02:
            buckets["1.00-1.02"] += 1
        elif hf < 1.05:
            buckets["1.02-1.05"] += 1
        elif hf < 1.10:
            buckets["1.05-1.10"] += 1
        else:
            buckets["1.10+"] += 1
    return buckets


def mark_protocol_borrower_inactive(address: str, protocol: str):
    with get_connection() as conn:
        conn.execute(
            "UPDATE protocol_borrowers SET is_active=0 WHERE address=? AND protocol=?",
            (address, protocol),
        )


def get_recently_added_borrowers(seconds: int = 600) -> list[str]:
    """Return active borrowers added to DB in the last `seconds` seconds.
    Used by position_refresh_worker fast-track to immediately pick up
    borrowers discovered by scan_historical without waiting for deep scan."""
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT address FROM borrowers WHERE is_active=1 "
            "AND first_seen > (NOW() AT TIME ZONE 'UTC') + (? || ' seconds')::interval",
            (f"-{seconds}",),
        ).fetchall()
    return [row["address"] for row in rows]


def get_accrual_scan_candidates(
    hf_min: float,
    hf_max: float,
    min_debt_usd: float,
    limit: int = 400,
) -> list[str]:
    """Return active borrowers with last_hf in [hf_min, hf_max) and total_debt_usd >= min_debt_usd.

    Used by interest_accrual_scanner (Audit#82 Gap A) for time-triggered re-fetch
    of borrowers ABOVE the watchlist threshold that may become liquidatable through
    Aave variableDebt interest accrual without any price movement.

    Sorted by last_hf ASC (most at-risk first), then total_debt_usd DESC (largest
    debt first — highest absolute accrual rate = highest probability of crossing).
    """
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT address FROM borrowers
            WHERE is_active = 1
              AND last_hf IS NOT NULL
              AND last_hf >= ?
              AND last_hf < ?
              AND total_debt_usd IS NOT NULL
              AND total_debt_usd >= ?
            ORDER BY last_hf ASC, total_debt_usd DESC
            LIMIT ?
            """,
            (hf_min, hf_max, min_debt_usd, limit),
        ).fetchall()
    return [row["address"] for row in rows]


def get_near_threshold_borrowers_by_collateral(collateral_symbol: str, hf_max: float = 2.0) -> list[str]:
    """Return active borrowers with given collateral and last_hf < hf_max.

    Used by hf_worker on significant price drops: borrowers above the watchlist
    threshold (last_hf > 1.30) can fall directly to HF < 1.0 between deep scans.
    Pushing them through hf_batch_worker re-checks current HF and adds to watchlist
    if they have crossed the threshold.

    Uses borrowers.last_hf (updated by hf_batch_worker, reliable) filtered by
    positions.collateral_symbol (from last deep scan, stable across 7200s window).
    """
    # FIX-2026-05-14-P2: ORDER BY last_hf ASC — most-at-risk borrowers first.
    # hf_batch_worker is rate-limited to ~2 req/s on the cold pool; if we queue a
    # 5k-row scan unsorted, an HF=1.99 borrower can land before an HF=1.32 one and
    # delay the actual at-risk re-check by minutes. Sort ensures the few borrowers
    # within striking distance of the 1.30 watchlist threshold are scanned first.
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT b.address, b.last_hf
            FROM borrowers b
            JOIN positions p ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.collateral_symbol = ?
              AND b.last_hf IS NOT NULL
              AND b.last_hf > 0
              AND b.last_hf < ?
            ORDER BY b.last_hf ASC
            """,
            (collateral_symbol, hf_max),
        ).fetchall()
    return [row["address"] for row in rows]


def get_near_threshold_borrowers_by_debt(debt_symbol: str, hf_max: float = 2.0) -> list[str]:
    """Return active borrowers with given debt token and last_hf < hf_max.

    Debt-side counterpart to get_near_threshold_borrowers_by_collateral.
    When debt token price rises, HF = debt_liq_price / debt_price drops.
    Used by hf_worker on significant price rises for non-stablecoin debt assets
    (WETH, WBTC) to immediately re-scan non-watchlist borrowers that could have
    fallen below the liquidation threshold between deep scan cycles.
    """
    # FIX-2026-05-14-P2: ORDER BY last_hf ASC (same rationale as collateral variant).
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT b.address, b.last_hf
            FROM borrowers b
            JOIN positions p ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.debt_symbol = ?
              AND b.last_hf IS NOT NULL
              AND b.last_hf > 0
              AND b.last_hf < ?
            ORDER BY b.last_hf ASC
            """,
            (debt_symbol, hf_max),
        ).fetchall()
    return [row["address"] for row in rows]


def get_position_symbols(addresses: list[str]) -> dict[str, tuple[str, str]]:
    """Return {borrower: (collateral_symbol, debt_symbol)} for the given addresses.

    For multi-collateral borrowers (several positions rows) the dominant collateral
    (highest collateral_usd) is chosen — it drives the HF projection baseline.
    Borrowers without a positions row are absent from the result.
    """
    if not addresses:
        return {}
    placeholders = ",".join("?" * len(addresses))
    out: dict[str, tuple[str, str, float]] = {}
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT borrower, collateral_symbol, debt_symbol, collateral_usd
            FROM positions
            WHERE borrower IN ({placeholders})
            """,
            tuple(addresses),
        ).fetchall()
    for r in rows:
        prev = out.get(r["borrower"])
        cu = r["collateral_usd"] or 0.0
        if prev is None or cu > prev[2]:
            out[r["borrower"]] = (r["collateral_symbol"], r["debt_symbol"], cu)
    return {b: (c, d) for b, (c, d, _) in out.items()}


def get_admission_candidates_by_collateral(
    collateral_symbol: str,
    current_price: float,
    margin: float = 1.32,
    limit: int = 400,
) -> list[str]:
    """Borrowers (above the watchlist threshold) whose HF a collateral price DROP to
    `current_price` would project below `margin` — i.e. within striking distance of
    the watchlist threshold given the size of the move.

    Projection: HF_proj = last_hf * (current_price / last_coll_price).
    HF_proj < margin  ⟺  last_hf * current_price < margin * last_coll_price  (no division).

    Replaces the old raw-last_hf mass scan: a 1% move only surfaces borrowers with
    last_hf < ~1.31, a 5% move surfaces last_hf < ~1.37 — scan size scales with the
    move instead of always dragging the full last_hf<1.30/1.40 set into hf_batch.

    Requires last_coll_price > 0 (set by hf_batch_worker / position_breakdown). Rows
    without a baseline yet are skipped — covered by the slow revalidation + deep scan.
    """
    if current_price <= 0:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT b.address, b.last_hf
            FROM borrowers b
            JOIN positions p ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.collateral_symbol = ?
              AND b.last_hf > 0
              AND (
                    (b.last_coll_price > 0 AND b.last_hf * ? < ? * b.last_coll_price)
                 OR (COALESCE(b.last_coll_price, 0) <= 0 AND b.last_hf < ?)
              )
            ORDER BY b.last_hf ASC
            LIMIT ?
            """,
            (collateral_symbol, current_price, margin, margin, limit),
        ).fetchall()
    return [row["address"] for row in rows]


def get_admission_candidates_by_debt(
    debt_symbol: str,
    current_price: float,
    margin: float = 1.32,
    limit: int = 400,
) -> list[str]:
    """Debt-side counterpart: a debt-token price RISE to `current_price` drops HF.

    Projection: HF_proj = last_hf * (last_debt_price / current_price).
    HF_proj < margin  ⟺  last_hf * last_debt_price < margin * current_price.

    Requires last_debt_price > 0.
    """
    if current_price <= 0:
        return []
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT b.address, b.last_hf
            FROM borrowers b
            JOIN positions p ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.debt_symbol = ?
              AND b.last_hf > 0
              AND (
                    (b.last_debt_price > 0 AND b.last_hf * b.last_debt_price < ? * ?)
                 OR (COALESCE(b.last_debt_price, 0) <= 0 AND b.last_hf < ?)
              )
            ORDER BY b.last_hf ASC
            LIMIT ?
            """,
            (debt_symbol, margin, current_price, margin, limit),
        ).fetchall()
    return [row["address"] for row in rows]


def get_near_liquidation_positions(hf_threshold: float, hours: int = 24) -> list[dict]:
    """
    Return positions with HF < hf_threshold updated within the last `hours`.
    Used for warm start on restart — instantly repopulates watchlist_cache
    without waiting for position_breakdown_worker to re-fetch everything.
    Only returns positions for ACTIVE borrowers (is_active=1) — filters out
    ghost positions for repaid/liquidated borrowers that still have stale HF in DB.
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT p.borrower, p.collateral_symbol, p.collateral_asset, p.collateral_tokens,
                   p.debt_asset, p.debt_symbol, p.debt_usd, p.liq_price, p.liq_bonus,
                   p.health_factor, COALESCE(p.debt_liq_price, 0.0) AS debt_liq_price
            FROM positions p
            JOIN borrowers b ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.health_factor < ?
              AND p.updated_at > ?
            ORDER BY p.health_factor ASC
            """,
            (hf_threshold, since),
        ).fetchall()
    return [dict(row) for row in rows]


def get_debt_side_candidates(
    stablecoin_symbols: list,
    hf_threshold: float = 1.30,
    hours: int = 168,
) -> list[str]:
    """Return active borrower addresses with non-stablecoin debt and HF < hf_threshold.

    Used for debt-side watchlist bootstrap: if WETH/WBTC price rises, these
    borrowers may become liquidatable before the next deep scan (7200s).

    Args:
        stablecoin_symbols: list of stablecoin symbols to exclude (USDC, USDT, DAI, ...)
        hf_threshold: only include borrowers with health_factor < this value
        hours: only include positions updated within the last N hours (default 7 days)
    """
    if not stablecoin_symbols:
        return []
    placeholders = ",".join("?" * len(stablecoin_symbols))
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT p.borrower
            FROM positions p
            JOIN borrowers b ON p.borrower = b.address
            WHERE b.is_active = 1
              AND p.debt_symbol NOT IN ({placeholders})
              AND p.debt_symbol != ''
              AND p.health_factor < ?
              AND p.health_factor > 0
              AND p.debt_usd >= 1.0
              AND p.updated_at > ?
            GROUP BY p.borrower
            ORDER BY MIN(p.health_factor) ASC
            """,
            (*stablecoin_symbols, hf_threshold, since),
        ).fetchall()
    return [row["borrower"] for row in rows]


def mark_positions_repaid(borrower: str) -> None:
    """Set health_factor=9999 and debt_usd=0 for all positions of a repaid borrower.
    Called when position_breakdown_worker gets positions=[] (no active Aave positions).
    Prevents ghost positions from appearing in get_near_liquidation_positions on restart."""
    with get_connection() as conn:
        conn.execute(
            "UPDATE positions SET health_factor = 9999.0, debt_usd = 0.0 WHERE borrower = ?",
            (borrower,),
        )


def count_borrowers() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) FROM borrowers").fetchone()
    return row[0]


def count_active_borrowers() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) FROM borrowers WHERE is_active = 1").fetchone()
    return row[0]


# ─────────────────────────────────────────────
# Positions
# ─────────────────────────────────────────────

def upsert_position(borrower: str, data: dict):
    now = _now()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO positions (
                borrower, collateral_asset, collateral_symbol,
                collateral_tokens, collateral_usd,
                debt_asset, debt_symbol, debt_usd,
                liq_price, liq_bonus, health_factor, updated_at, debt_liq_price
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(borrower, collateral_asset, debt_asset) DO UPDATE SET
                collateral_tokens = excluded.collateral_tokens,
                collateral_usd    = excluded.collateral_usd,
                debt_usd          = excluded.debt_usd,
                liq_price         = excluded.liq_price,
                health_factor     = excluded.health_factor,
                updated_at        = excluded.updated_at,
                debt_liq_price    = excluded.debt_liq_price
            """,
            (
                borrower,
                data["collateral_asset"], data["collateral_symbol"],
                data["collateral_tokens"], data["collateral_usd"],
                data["debt_asset"], data["debt_symbol"], data["debt_usd"],
                data["liq_price"], data["liq_bonus"], data["health_factor"],
                now, data.get("debt_liq_price", 0.0) or 0.0,
            ),
        )


# ─────────────────────────────────────────────
# Opportunities
# ─────────────────────────────────────────────

def insert_opportunity(data: dict) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO opportunities (
                timestamp, borrower, collateral_symbol, debt_symbol,
                debt_to_cover_usd, expected_profit_usd, pgr, score, liq_bonus,
                eth_price_usd, gas_price_gwei
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                _now(),
                data["borrower"],
                data["collateral_symbol"], data["debt_symbol"],
                data["debt_to_cover_usd"], data["expected_profit_usd"],
                data["pgr"], data["score"], data["liq_bonus"],
                data.get("eth_price_usd"), data.get("gas_price_gwei"),
            ),
        )
        return cur.fetchone()[0]


def mark_opportunity_executed(opportunity_id: int):
    with get_connection() as conn:
        conn.execute(
            "UPDATE opportunities SET executed = 1 WHERE id = ?",
            (opportunity_id,),
        )


# ─────────────────────────────────────────────
# Executions
# ─────────────────────────────────────────────

def insert_execution(data: dict) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO executions (
                opportunity_id, attempt_id, timestamp, path, borrower,
                collateral_symbol, debt_symbol,
                debt_to_cover_usd, expected_profit_usd, pgr, score,
                tx_hash, gas_used, gas_price_gwei, gas_cost_usd,
                success, error, elapsed_ms,
                detect_to_decision_ms, queue_ms, precheck_ms,
                revert_category, revert_reason,
                competitor_address, competitor_block_diff, competitor_ahead_ms,
                competitor_gas_price_gwei
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                data.get("opportunity_id"),
                data.get("attempt_id"),
                _now(),
                data.get("path", "unknown"),
                data.get("borrower", ""),
                data.get("collateral_symbol", ""), data.get("debt_symbol", ""),
                data.get("debt_to_cover_usd", 0), data.get("expected_profit_usd", data.get("profit_usd", 0)),
                data.get("pgr", 0), data.get("score", 0),
                data.get("tx_hash"),
                data.get("gas_used"),
                data.get("gas_price_gwei"),
                data.get("gas_cost_usd"),
                1 if data.get("success") else 0,
                data.get("error"),
                data.get("elapsed_ms"),
                data.get("detect_to_decision_ms"),
                data.get("queue_ms"),
                data.get("precheck_ms"),
                data.get("revert_category"),
                data.get("revert_reason"),
                data.get("competitor_address"),
                data.get("competitor_block_diff"),
                data.get("competitor_ahead_ms"),
                data.get("competitor_gas_price_gwei"),
            ),
        )
        return cur.fetchone()[0]


def get_scorer_history() -> dict:
    """
    Returns historical stats for the scorer's competition and revert components.
    Used by decision_worker on each scoring call.
    """
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*)                                                        AS n_total,
                ROUND((AVG(elapsed_ms) / 1000.0)::numeric, 2)                  AS avg_ttc_sec,
                ROUND(
                    (
                        CAST(SUM(CASE WHEN success=0 THEN 1 ELSE 0 END) AS REAL)
                        / NULLIF(COUNT(*), 0)
                    )::numeric,
                    4
                )                                                               AS revert_rate
            FROM executions
            """
        ).fetchone()
    if row and row["n_total"]:
        return {
            "n_samples":    row["n_total"],
            "avg_ttc_sec":  row["avg_ttc_sec"],
            "revert_rate":  row["revert_rate"],
        }
    return {"n_samples": 0, "avg_ttc_sec": None, "revert_rate": None}


def get_revert_breakdown(hours: int = 24) -> dict:
    """Breakdown of reverts by category for last N hours."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT COALESCE(revert_category, 'unknown') AS cat, COUNT(*) AS n
            FROM executions
            WHERE timestamp >= ? AND success = 0
            GROUP BY cat
            ORDER BY n DESC
            """,
            (since,),
        ).fetchall()
    return {row["cat"]: row["n"] for row in rows}


def get_total_profit_alltime() -> float:
    """Sum of expected_profit_usd for all successful executions ever."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT ROUND(SUM(expected_profit_usd)::numeric, 2) FROM executions WHERE success=1"
        ).fetchone()
    return float(row[0] or 0)


def get_execution_stats(hours: int = 24) -> dict:
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT
                COUNT(*)                                              AS total_attempts,
                SUM(success)                                          AS total_success,
                COUNT(*) - SUM(success)                               AS total_reverts,
                ROUND(AVG(CASE WHEN success=1 THEN expected_profit_usd END)::numeric, 2)
                                                                      AS avg_profit,
                ROUND(SUM(CASE WHEN success=1 THEN expected_profit_usd ELSE 0 END)::numeric, 2)
                                                                      AS total_profit,
                ROUND(SUM(CASE WHEN success=0 THEN gas_cost_usd ELSE 0 END)::numeric, 2)
                                                                      AS total_gas_lost,
                ROUND(AVG(elapsed_ms)::numeric, 0)                    AS avg_elapsed_ms
            FROM executions
            WHERE timestamp >= ?
            """,
            (since,),
        ).fetchone()
    return dict(row)


# ─────────────────────────────────────────────
# Kill switch queries
# ─────────────────────────────────────────────

def _path_filter(path: str | None, exclude_path: str | None) -> tuple[str, list]:
    """KS-MW (23.10): фильтр executions по пути исполнения — у Moonwell свой kill switch."""
    if path:
        return " AND path = ?", [path]
    if exclude_path:
        return " AND path <> ?", [exclude_path]
    return "", []


def get_consecutive_reverts(since: float = 0.0, path: str | None = None,
                            exclude_path: str | None = None) -> int:
    """Count consecutive real reverts since `since` unix timestamp.

    NOT_LIQUIDATABLE is excluded — it means our cached data was stale
    (position actually had HF >= 1.0 on-chain) and is not a systematic
    execution failure. It resets the consecutive streak just like a success.
    path / exclude_path — только этот путь / все, кроме него (KS-MW).
    """
    since_str = _from_unix(since) if since > 0 else '1970-01-01 00:00:00'
    _pq, _pp = _path_filter(path, exclude_path)
    # BR4 (J3, F11): KILL_STREAK_FIX — без `LIMIT 20` (серия длиннее 20 не доходила до порога
    # выше 20 — каскадный множитель) и `competitor` (проигранная гонка, MorphoSkipped 2/3)
    # сбрасывает серию, как not_liquidatable: 5 проигрышей Atlas подряд в каскаде иначе дают
    # паузу 5 мин посреди каскада. Выборка ограничена сессией (since) — строк немного.
    _fix = bool(getattr(config, "KILL_STREAK_FIX", False))
    _resets = ("not_liquidatable", "competitor") if _fix else ("not_liquidatable",)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT success, revert_category FROM executions "
            "WHERE timestamp >= ?" + _pq + " ORDER BY timestamp DESC" + ("" if _fix else " LIMIT 20"),
            (since_str, *_pp),
        ).fetchall()
    count = 0
    for row in rows:
        cat = row["revert_category"] or ""
        if row["success"] == 1 or cat in _resets:
            break  # success or not_liquidatable (+competitor под KILL_STREAK_FIX) reset the streak
        if cat:
            count += 1
        # success=0 with no category = pre-check rejection (no TX sent), skip without resetting
    return count


def get_daily_loss_usd(exclude_categories: tuple = (), path: str | None = None,
                       exclude_path: str | None = None, since: float = 0.0) -> float:
    """Rolling-24h gas loss from failed TXs.

    FIX-2.5 (2026-06-10): exclude_categories — категории ревертов, чей газ НЕ
    считается в kill-switch pause-триггер. not_liquidatable/competitor = race-loss
    (стрельба в oracle-гонке / конкурент успел) — это цена участия в рынке, а не
    системная поломка; глушить бот на 45 мин в каскад из-за них нельзя (аудит
    пролива 06-05, C7). Технические категории (swap_oog, contract_revert, ...)
    по-прежнему останавливают.
    since (unix) — KS-RACE: окно не раньше этого момента (счёт гонок с конца прошлой паузы).
    """
    since_str = _since_hours(24)
    if since > 0:
        since_str = max(since_str, _from_unix(since))
    q = (
        "SELECT COALESCE(SUM(gas_cost_usd), 0.0) FROM executions "
        "WHERE timestamp >= ? AND success = 0"
    )
    params: list = [since_str]
    if exclude_categories:
        placeholders = ",".join("?" for _ in exclude_categories)
        q += f" AND COALESCE(revert_category, '') NOT IN ({placeholders})"
        params.extend(exclude_categories)
    _pq, _pp = _path_filter(path, exclude_path)
    q += _pq
    params.extend(_pp)
    with get_connection() as conn:
        row = conn.execute(q, params).fetchone()
    return float(row[0]) if row else 0.0


def get_daily_win_usd(path: str | None = None, since: float = 0.0) -> float:
    """MKS (06.11): rolling-24h чистый выигрыш успешных TX пути (ожидаемая прибыль − газ) — kill switch Moonwell
    глушит гонки только по ЧИСТОМУ убытку (как VTB у VT6): проигранные гонки, покрытые взятыми, не пауза."""
    since_str = _since_hours(24)
    if since > 0:
        since_str = max(since_str, _from_unix(since))
    q = ("SELECT COALESCE(SUM(COALESCE(expected_profit_usd, 0) - COALESCE(gas_cost_usd, 0)), 0.0) FROM executions "
         "WHERE timestamp >= ? AND success = 1")
    params: list = [since_str]
    _pq, _pp = _path_filter(path, None)
    q += _pq
    params.extend(_pp)
    with get_connection() as conn:
        row = conn.execute(q, params).fetchone()
    return max(0.0, float(row[0])) if row else 0.0


def get_avg_pgr(hours: int = 24) -> float:
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT AVG(pgr) FROM opportunities WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    return float(row[0]) if row and row[0] else 0.0


def count_opportunities(hours: int = 24) -> int:
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM opportunities WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    return row[0] or 0


def get_competitor_stats(hours: int = 168) -> list[dict]:
    """Top competitors who beat us, ordered by frequency. Default: last 7 days."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                competitor_address,
                COUNT(*)                        AS times,
                AVG(competitor_ahead_ms)        AS avg_ahead_ms,
                MIN(competitor_ahead_ms)        AS min_ahead_ms,
                AVG(competitor_gas_price_gwei)  AS avg_gas_gwei
            FROM executions
            WHERE revert_category = 'competitor'
              AND competitor_address IS NOT NULL
              AND timestamp >= ?
            GROUP BY competitor_address
            ORDER BY times DESC
            LIMIT 5
            """,
            (since,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_competitor_stats_from_missed(hours: int = 168) -> list[dict]:
    """Competitor stats aggregated from missed_liquidations table (on-chain liquidations by others).

    Fallback source when executions.revert_category='competitor' is empty.
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                competitor             AS competitor_address,
                COUNT(*)               AS times,
                NULL                   AS avg_ahead_ms,
                AVG(competitor_gas_gwei) AS avg_gas_gwei
            FROM missed_liquidations
            WHERE competitor IS NOT NULL
              AND competitor NOT IN ('', 'unknown')
              -- FIX-ATLAS-MISS: Atlas/SVR — не конкурент-серчер, а рекаптур протокола
              -- BR5: NULL («не проверено») — не конкурент; без флага NULL не бывает
              AND is_atlas = 0
              AND timestamp >= ?
            GROUP BY competitor
            ORDER BY times DESC
            LIMIT 5
            """,
            (since,),
        ).fetchall()
    return [dict(row) for row in rows]


def insert_kill_switch(reason: str):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO kill_switch_log (reason, triggered_at) VALUES (?, ?)",
            (reason, _now()),
        )


# ─────────────────────────────────────────────
# Scanner state
# ─────────────────────────────────────────────

def get_scanner_state(key: str) -> str | None:
    with get_connection() as conn:
        row = conn.execute(
            "SELECT value FROM scanner_state WHERE key = ?",
            (key,),
        ).fetchone()
    return row["value"] if row else None


def set_scanner_state(key: str, value):
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO scanner_state (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )


# ─────────────────────────────────────────────
# Market data collection
# ─────────────────────────────────────────────

def insert_price_update(symbol: str, price: float, interval_ms: float | None, source: str):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO price_updates (timestamp, symbol, price, interval_ms, source) VALUES (?, ?, ?, ?, ?)",
            (_now(), symbol, price, interval_ms, source),
        )


def insert_pipeline_latency(rpc_type: str, latency_ms: float):
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO pipeline_latency (timestamp, rpc_type, latency_ms) VALUES (?, ?, ?)",
            (_now(), rpc_type, latency_ms),
        )


def purge_old_telemetry(days: int = 7) -> dict:
    """
    Delete telemetry rows older than `days` from high-volume tables.
    Runs nightly at midnight + once at startup.

    Tables purged:
      pipeline_latency — RPC latency logs (~125k rows/day, 974 MB without rotation)
      price_updates    — price tick history (~17k rows/day, 122 MB without rotation)
      orderflow_signals — DEX flow signals (~2.5k rows/day, 15 MB)

    Does NOT run VACUUM — Postgres autovacuum reclaims space in the background,
    no manual step needed (unlike SQLite, which required an explicit VACUUM).
    """
    cutoff = f"(NOW() AT TIME ZONE 'UTC') - INTERVAL '{days} days'"
    deleted = {}
    with get_connection() as conn:
        for table in ("pipeline_latency", "price_updates", "orderflow_signals"):
            cur = conn.execute(f"DELETE FROM {table} WHERE timestamp < {cutoff}")
            deleted[table] = cur.rowcount
    total = sum(deleted.values())
    print(
        f"[DB_PURGE] deleted {total:,} rows older than {days}d — "
        + " | ".join(f"{t}:{n:,}" for t, n in deleted.items() if n)
    )
    return deleted


def _atlas_db_value(data: dict):
    """BR5 (порт E1): значение колонки is_atlas. Под ATLAS_TRI_STATE явный None = «не проверено»
    (NULL); без флага и без ключа — как было (0/1)."""
    v = data.get("is_atlas")
    if v is None and "is_atlas" in data and getattr(config, "ATLAS_TRI_STATE", False):
        return None
    return 1 if v else 0


def insert_missed_liquidation(data: dict):
    with get_connection() as conn:
        # Audit36 dedup: (borrower, liq_block) uniquely identifies one on-chain liquidation.
        # Three workers write here independently — skip if already recorded.
        liq_block = data.get("liq_block")
        if liq_block:
            existing = conn.execute(
                "SELECT id, is_atlas FROM missed_liquidations WHERE borrower = ? AND liq_block = ? LIMIT 1",
                (data["borrower"], liq_block),
            ).fetchone()
            if existing:
                # BR5: первый писатель мог не знать правды (сбой RPC → NULL). Более точный
                # вердикт второго поднимает метку: NULL → 0/1, 0 → 1. Обратно — никогда.
                if getattr(config, "ATLAS_TRI_STATE", False) and "is_atlas" in data:
                    new = _atlas_db_value(data)
                    old = existing["is_atlas"]
                    if new is not None and (old is None or (new == 1 and old != 1)):
                        conn.execute("UPDATE missed_liquidations SET is_atlas = ? WHERE id = ?",
                                     (new, existing["id"]))
                return
        conn.execute(
            """
            INSERT INTO missed_liquidations (
                timestamp, borrower, collateral_symbol, debt_symbol,
                debt_usd, liq_price, watchlist_duration_sec,
                liq_block, competitor, competitor_gas_gwei, reason,
                was_pre_computed, pre_computed_age_sec,
                estimated_profit_usd, would_be_filtered, filter_reason,
                reason_not_in_db, is_atlas, solver
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now(),
                data["borrower"],
                data.get("collateral_symbol", ""),
                data.get("debt_symbol", ""),
                data.get("debt_usd"),
                data.get("liq_price"),
                data.get("watchlist_duration_sec"),
                liq_block,
                data.get("competitor"),
                data.get("competitor_gas_gwei"),
                data.get("reason"),
                data.get("was_pre_computed", 0),
                data.get("pre_computed_age_sec"),
                data.get("estimated_profit_usd"),
                data.get("would_be_filtered"),
                data.get("filter_reason"),
                data.get("reason_not_in_db"),
                _atlas_db_value(data),
                data.get("solver"),
            ),
        )


def update_missed_atlas_verdict(borrower: str, liq_block: int, is_atlas: int,
                                router: str | None = None, gas_gwei: float | None = None) -> int:
    """BR5: доразметка NULL → 0/1 (morpho_discovery). Трогает только строки без метки —
    вердикт писателя с транзакцией на руках не перетирается. Заодно — роутер вместо
    фолбэка на солвера и газ, которых без tx не было."""
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE missed_liquidations SET is_atlas = ?, "
            "competitor = COALESCE(?, competitor), "
            "competitor_gas_gwei = COALESCE(competitor_gas_gwei, ?) "
            "WHERE borrower = ? AND liq_block = ? AND is_atlas IS NULL",
            (1 if is_atlas else 0, router, gas_gwei, borrower, liq_block),
        )
        return cur.rowcount


# ── Phase 6C: Decision misses (persistent) ──────────────────────────────────

def insert_decision_miss(data: dict) -> None:
    """Persist a decision-level reject for threshold tuning analysis."""
    try:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO decision_misses (
                    timestamp, reason, borrower, collateral_symbol, debt_symbol,
                    debt_usd, hf, expected_profit, pgr,
                    threshold_profit, threshold_pgr, gas_cost_usd
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(),
                    data["reason"],
                    data["borrower"],
                    data["collateral_symbol"],
                    data["debt_symbol"],
                    data["debt_usd"],
                    data["hf"],
                    data.get("expected_profit"),
                    data.get("pgr"),
                    data.get("threshold_profit"),
                    data.get("threshold_pgr"),
                    data.get("gas_cost_usd"),
                ),
            )
    except Exception:
        pass  # never block hot path on DB error


def get_decision_miss_stats(hours: float = 24.0) -> dict:
    """
    Aggregate decision miss stats for last N hours.

    Returns:
        total, by_reason, by_pair, total_missed_profit, avg_missed_profit,
        profit_histogram (buckets of missed profit ranges)
    """
    cutoff = _since_hours(hours)
    with get_connection() as conn:
        # Total
        total = conn.execute(
            "SELECT COUNT(*) FROM decision_misses WHERE timestamp > ?",
            (cutoff,),
        ).fetchone()[0]

        if total == 0:
            return {
                "total": 0, "by_reason": {}, "by_pair": [],
                "total_missed_profit": 0.0, "avg_missed_profit": 0.0,
                "profit_histogram": [],
            }

        # By reason
        rows = conn.execute(
            "SELECT reason, COUNT(*) as cnt FROM decision_misses WHERE timestamp > ? GROUP BY reason ORDER BY cnt DESC",
            (cutoff,),
        ).fetchall()
        by_reason = {r["reason"]: r["cnt"] for r in rows}

        # By pair
        rows = conn.execute(
            """SELECT collateral_symbol || '/' || debt_symbol as pair, COUNT(*) as cnt,
                      ROUND(AVG(expected_profit)::numeric, 2) as avg_profit,
                      ROUND(SUM(expected_profit)::numeric, 2) as total_profit
               FROM decision_misses WHERE timestamp > ? AND expected_profit IS NOT NULL
               GROUP BY pair ORDER BY cnt DESC LIMIT 10""",
            (cutoff,),
        ).fetchall()
        by_pair = [dict(r) for r in rows]

        # Total missed profit
        row = conn.execute(
            """SELECT COALESCE(SUM(expected_profit), 0) as total_p,
                      COALESCE(AVG(expected_profit), 0) as avg_p
               FROM decision_misses WHERE timestamp > ? AND expected_profit IS NOT NULL""",
            (cutoff,),
        ).fetchone()
        total_missed = row["total_p"]
        avg_missed = row["avg_p"]

        # Profit histogram
        rows = conn.execute(
            """SELECT
                CASE
                    WHEN expected_profit < 1 THEN '<$1'
                    WHEN expected_profit < 3 THEN '$1-3'
                    WHEN expected_profit < 5 THEN '$3-5'
                    WHEN expected_profit < 10 THEN '$5-10'
                    WHEN expected_profit < 25 THEN '$10-25'
                    ELSE '>$25'
                END as bucket,
                COUNT(*) as cnt,
                ROUND(SUM(expected_profit)::numeric, 2) as total_profit
               FROM decision_misses WHERE timestamp > ? AND expected_profit IS NOT NULL
               GROUP BY bucket ORDER BY MIN(expected_profit)""",
            (cutoff,),
        ).fetchall()
        histogram = [dict(r) for r in rows]

    return {
        "total": total,
        "by_reason": by_reason,
        "by_pair": by_pair,
        "total_missed_profit": total_missed,
        "avg_missed_profit": avg_missed,
        "profit_histogram": histogram,
    }


def get_recent_position(borrower: str) -> dict | None:
    """Return the most recently updated position row for a borrower, or None."""
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT collateral_symbol, debt_symbol, debt_usd, liq_price, health_factor, updated_at
            FROM positions
            WHERE borrower = ?
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (borrower,),
        ).fetchone()
    return dict(row) if row else None


def get_recent_gate_skip(borrower: str, within_sec: float = 180.0) -> dict | None:
    """Return the most recent liq_gate_skips row for a borrower within `within_sec`.

    Used to stitch a competitor liquidation (missed_liquidations) to the actual
    gate our hot path stopped at, so the dashboard shows the real cause (e.g.
    GATE0_same_asset / same_asset_needs_onchain) instead of a misleading
    "blind watchlist_missed". Returns the gate, raw skip_reason, hf and the
    coll/debt the skip was logged for (ground-truth leg)."""
    import datetime as _dt
    since = (_dt.datetime.now() - _dt.timedelta(seconds=within_sec)).strftime("%Y-%m-%d %H:%M:%S")
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT timestamp, path, coll_symbol, debt_symbol, gate, skip_reason, hf, oracle_ratio
            FROM liq_gate_skips
            WHERE borrower = ? AND timestamp >= ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (borrower, since),
        ).fetchone()
    return dict(row) if row else None


def get_borrower(address: str) -> dict | None:
    """Return borrower row or None."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT address, first_seen, last_seen, last_hf, total_debt_usd, is_active FROM borrowers WHERE address = ?",
            (address,),
        ).fetchone()
    return dict(row) if row else None


# ─────────────────────────────────────────────
# Telegram bot queries
# ─────────────────────────────────────────────

def get_recent_opportunities(limit: int = 3) -> list[dict]:
    """Top unique borrowers by best profit in the last 24h (for /opportunities command)."""
    since = _since_hours(24)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT borrower, collateral_symbol, debt_symbol,
                   MAX(expected_profit_usd) AS expected_profit_usd,
                   MAX(debt_to_cover_usd)   AS debt_to_cover_usd,
                   score, MAX(timestamp)    AS timestamp
            FROM opportunities
            WHERE timestamp >= ?
            GROUP BY borrower, collateral_symbol, debt_symbol
            ORDER BY expected_profit_usd DESC
            LIMIT ?
            """,
            (since, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def get_recent_executions(limit: int = 5) -> list[dict]:
    """Last successful executions (for /last_liquidations command)."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT borrower, collateral_symbol, debt_symbol,
                   expected_profit_usd, gas_cost_usd, tx_hash, timestamp,
                   path, winning_rpc
            FROM executions
            WHERE success = 1
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_recent_errors(limit: int = 5) -> list[dict]:
    """Last failed executions with actual data (for /last_errors command).
    Excludes pre-check rejections (no tx_hash, no revert_category, no error) —
    those are positions the engine decided not to fire on, not real execution errors.
    """
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT borrower, collateral_symbol, debt_symbol, revert_category,
                   revert_reason, error, tx_hash, timestamp, path
            FROM executions
            WHERE success = 0
              AND (revert_category IS NOT NULL AND revert_category != ''
                   OR revert_reason IS NOT NULL AND revert_reason != ''
                   OR error IS NOT NULL AND error != ''
                   OR tx_hash IS NOT NULL AND tx_hash != '')
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_latency_stats() -> dict:
    """Average pipeline latency over the last 24h (for /latency command)."""
    since = _since_hours(24)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT rpc_type, AVG(latency_ms) AS avg_ms
            FROM pipeline_latency
            WHERE timestamp >= ?
            GROUP BY rpc_type
            """,
            (since,),
        ).fetchall()
        exec_row = conn.execute(
            "SELECT AVG(elapsed_ms) FROM executions WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    result = {row["rpc_type"]: (row["avg_ms"] or 0) for row in rows}
    result["avg_elapsed"] = exec_row[0] or 0
    return result


def get_latency_stats_recent(limit: int = 10) -> dict:
    """Average pipeline latency from the last `limit` executions (for /latency_recent command)."""
    with get_connection() as conn:
        cutoff_row = conn.execute(
            "SELECT timestamp FROM executions ORDER BY timestamp DESC LIMIT 1 OFFSET ?",
            (limit - 1,),
        ).fetchone()
        since = cutoff_row["timestamp"] if cutoff_row else _since_hours(24)

        rows = conn.execute(
            """
            SELECT rpc_type, AVG(latency_ms) AS avg_ms
            FROM pipeline_latency
            WHERE timestamp >= ?
            GROUP BY rpc_type
            """,
            (since,),
        ).fetchall()
        exec_row = conn.execute(
            "SELECT AVG(elapsed_ms) AS avg_ms, COUNT(*) AS n FROM executions WHERE timestamp >= ?",
            (since,),
        ).fetchone()

    result = {row["rpc_type"]: (row["avg_ms"] or 0) for row in rows}
    result["avg_elapsed"] = exec_row["avg_ms"] or 0
    result["n"]           = exec_row["n"] or 0
    return result


# ─────────────────────────────────────────────
# Backrun arbitrage analytics
# ─────────────────────────────────────────────

def get_cascade_summary(hours: float = 168) -> dict:
    """Aggregate cascade stats for /cascade command. Default: last 7 days."""
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*)                              AS n,
                   COALESCE(SUM(estimated_arb_profit), 0) AS total_arb_profit,
                   COALESCE(MAX(n_liquidations), 0)      AS max_n_liquidations,
                   COALESCE(SUM(total_debt_usd), 0)      AS total_debt_sum
            FROM cascade_events
            WHERE created_at >= ?
            """,
            (since,),
        ).fetchone()
    return dict(row) if row else {"n": 0, "total_arb_profit": 0, "max_n_liquidations": 0, "total_debt_sum": 0}


def get_recent_cascade_events(limit: int = 10, hours: float = 168) -> list[dict]:
    """Most recent cascade events ordered by total_debt_usd desc (for /cascade command)."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT asset, n_liquidations, total_debt_usd,
                   cumulative_impact_pct, estimated_arb_profit,
                   upcoming_debt_usd, window_sec, created_at
            FROM cascade_events
            WHERE created_at >= ?
            ORDER BY total_debt_usd DESC
            LIMIT ?
            """,
            (since, limit),
        ).fetchall()
    return [dict(row) for row in rows]


def insert_cascade_event(data: dict):
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO cascade_events (
                created_at, asset, n_liquidations, total_debt_usd,
                price_range_pct, cumulative_impact_pct, estimated_arb_profit,
                upcoming_debt_usd, window_sec
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now(),
                data["asset"],
                data["n_liquidations"],
                data["total_debt_usd"],
                data["price_range_pct"],
                data["cumulative_impact_pct"],
                data["estimated_arb_profit"],
                data["upcoming_debt_usd"],
                data["window_sec"],
            ),
        )


# ─────────────────────────────────────────────
# Stage 5 — RPC performance stats
# ─────────────────────────────────────────────

def insert_rpc_latency(rpc_name: str, latency_ms: float, accepted: bool = True, tx_type: str | None = None) -> None:
    """Record a single RPC tx submission latency measurement."""
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO rpc_performance_stats (timestamp, rpc_name, latency_ms, accepted, tx_type) VALUES (?, ?, ?, ?, ?)",
            (_now(), rpc_name, latency_ms, 1 if accepted else 0, tx_type),
        )


def get_rpc_latency_stats(hours: float = 24) -> list[dict]:
    """
    Aggregate per-RPC latency stats over the last `hours`.
    Returns list sorted by avg_ms ascending (fastest first).
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT rpc_name,
                   COUNT(*)         AS n,
                   AVG(latency_ms)  AS avg_ms,
                   MIN(latency_ms)  AS min_ms,
                   MAX(latency_ms)  AS max_ms
            FROM rpc_performance_stats
            WHERE timestamp > ? AND accepted = 1
            GROUP BY rpc_name
            ORDER BY avg_ms ASC
            """,
            (since,),
        ).fetchall()
    return [dict(row) for row in rows]


# ─────────────────────────────────────────────
# Stage 5 — Oracle-DEX gap log
# ─────────────────────────────────────────────

def insert_oracle_gap(data: dict) -> None:
    """Log an oracle vs DEX price gap event."""
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO oracle_dex_gaps (timestamp, asset, oracle_price, dex_price, gap_pct) VALUES (?, ?, ?, ?, ?)",
            (_now(), data["asset"], data["oracle_price"], data["dex_price"], data["gap_pct"]),
        )


def get_oracle_gap_stats(asset: str, hours: float = 24) -> list[dict]:
    """Returns recent oracle-DEX gap records for an asset."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT timestamp, oracle_price, dex_price, gap_pct FROM oracle_dex_gaps "
            "WHERE asset = ? AND timestamp > ? ORDER BY timestamp DESC LIMIT 100",
            (asset, since),
        ).fetchall()
    return [dict(row) for row in rows]


# ─────────────────────────────────────────────
# Stage 12 — Strategy Stats
# ─────────────────────────────────────────────

def upsert_strategy_stat(strategy: str, profit_usd: float, success: bool) -> None:
    """
    Upsert strategy statistics.
    Called by uoe_worker on each opportunity (success=False for detection,
    success=True after confirmed execution).
    """
    now = _now()
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO strategy_stats (strategy, executions, successes, total_profit, avg_profit, win_rate, last_updated)
            VALUES (?, 1, ?, ?, ?, ?, ?)
            ON CONFLICT(strategy) DO UPDATE SET
                executions   = executions + 1,
                successes    = successes + excluded.successes,
                total_profit = total_profit + excluded.total_profit,
                avg_profit   = CASE WHEN (executions + 1) > 0
                               THEN (total_profit + excluded.total_profit) / (executions + 1)
                               ELSE 0.0 END,
                win_rate     = CASE WHEN (executions + 1) > 0
                               THEN CAST(successes + excluded.successes AS REAL) / (executions + 1)
                               ELSE 0.0 END,
                last_updated = excluded.last_updated
            """,
            (
                strategy,
                1 if success else 0,
                profit_usd if success else 0.0,
                profit_usd if success else 0.0,
                1.0 if success else 0.0,
                now,
            ),
        )


def record_strategy_execution(strategy: str, profit_usd: float, success: bool) -> None:
    """Record a confirmed execution result (success/failure) for a strategy."""
    upsert_strategy_stat(strategy, profit_usd, success)


def get_strategy_stats() -> list[dict]:
    """Return all strategy stats sorted by total profit DESC."""
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT strategy, executions, successes, total_profit, avg_profit, win_rate, last_updated
            FROM strategy_stats
            ORDER BY total_profit DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


# ─────────────────────────────────────────────
# Stage 13 — sequencer_metrics
# ─────────────────────────────────────────────

def record_sequencer_metric(avg_block_ms: float, congested: bool, congestion_score: float) -> None:
    now = _now()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO sequencer_metrics (timestamp, avg_block_ms, congested, congestion_score) VALUES (?,?,?,?)",
            (now, avg_block_ms, int(congested), congestion_score)
        )


def get_sequencer_metrics(hours: int = 1) -> list[dict]:
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM sequencer_metrics WHERE timestamp > ? ORDER BY timestamp DESC LIMIT 100",
            (since,)
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# Stage 13 — worker health
# ─────────────────────────────────────────────

def record_worker_health(worker_name: str, healthy: bool, last_seen_sec: float) -> None:
    now = _now()
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO worker_health (timestamp, worker_name, healthy, last_seen_sec) VALUES (?,?,?,?)",
            (now, worker_name, int(healthy), last_seen_sec)
        )


# ─────────────────────────────────────────────
# Stage 13 — replay engine (missed_liquidations)
# ─────────────────────────────────────────────

def get_missed_liquidations(hours: int = 24) -> list[dict]:
    """Get missed liquidations for replay engine (reuses existing missed_liquidations table).

    Note: missed_liquidations does not have collateral_usd, liq_bonus, or lead_ms columns.
    Caller (replay_engine) uses .get() with defaults for missing fields.
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT borrower, debt_usd, collateral_symbol,
                      competitor_gas_gwei, timestamp
               FROM missed_liquidations WHERE timestamp > ? ORDER BY timestamp DESC LIMIT 50""",
            (since,)
        ).fetchall()
    return [dict(r) for r in rows]


def bot_executed_liquidation_recently(borrower: str, seconds: float = 60.0) -> bool:
    """
    Stage 14: Check if bot attempted a liquidation of this borrower recently.
    Used by liquidation_call_monitor to skip logging if bot already tried.
    """
    since = (datetime.now() - timedelta(seconds=seconds)).strftime('%Y-%m-%d %H:%M:%S')
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM executions WHERE borrower = ? AND timestamp >= ?",
            (borrower, since),
        ).fetchone()
    return (row[0] or 0) > 0


def get_missed_liquidations_detail(hours: int = 24, limit: int = 10) -> list[dict]:
    """
    Stage 14: Get recent missed liquidations with full detail for TG /missed_liquidations.
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT borrower, collateral_symbol, debt_symbol, debt_usd,
                   liq_price, liq_block, competitor, competitor_gas_gwei,
                   reason, timestamp,
                   was_pre_computed, pre_computed_age_sec,
                   estimated_profit_usd, would_be_filtered, filter_reason,
                   watchlist_duration_sec, reason_not_in_db,
                   is_atlas            -- BR5: NULL = не проверено (не сводить к 0)
            FROM missed_liquidations
            WHERE timestamp >= ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (since, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# ─────────────────────────────────────────────
# SVR Events (Stage 18A)
# ─────────────────────────────────────────────

def insert_svr_event(
    feed: str,
    asset: str,
    bundle_tx: str,
    block_number: int,
    borrower: str = "",
    new_price: float = 0.0,
    same_tx: bool = False,
) -> None:
    """Insert a detected Chainlink SVR bundle event."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO svr_events
                (timestamp, feed, asset, borrower, bundle_tx, block_number, new_price, same_tx)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (_now(), feed, asset, borrower or "", bundle_tx, block_number,
             new_price, 1 if same_tx else 0),
        )


def get_svr_events(hours: float = 24.0, asset: str = "", limit: int = 50) -> list:
    """Fetch recent SVR bundle events. Optionally filter by asset symbol."""
    since = _since_hours(hours)
    with get_connection() as conn:
        if asset:
            rows = conn.execute(
                "SELECT * FROM svr_events WHERE timestamp >= ? AND asset = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (since, asset.upper(), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM svr_events WHERE timestamp >= ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (since, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def count_svr_events(hours: float = 24.0) -> int:
    """Count SVR bundle events in the last N hours."""
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM svr_events WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    return row["n"] or 0


# ─────────────────────────────────────────────
# Stage 19 — Orderflow Strategy Layer
# ─────────────────────────────────────────────

def insert_orderflow_signal(
    signal_type: str,
    asset: str,
    details: str = "",
    pre_signals: int = 0,
    borrower: str | None = None,
) -> None:
    """Insert an orderflow pre-liquidation signal record."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO orderflow_signals
                (timestamp, signal_type, asset, borrower, details, pre_signals)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_now(), signal_type, asset, borrower, details, pre_signals),
        )


def get_orderflow_signals(
    hours: float = 24.0,
    signal_type: str = "",
    limit: int = 50,
) -> list[dict]:
    """Fetch recent orderflow signals. Optionally filter by signal_type."""
    since = _since_hours(hours)
    with get_connection() as conn:
        if signal_type:
            rows = conn.execute(
                "SELECT * FROM orderflow_signals "
                "WHERE timestamp >= ? AND signal_type = ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (since, signal_type, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM orderflow_signals "
                "WHERE timestamp >= ? "
                "ORDER BY timestamp DESC LIMIT ?",
                (since, limit),
            ).fetchall()
    return [dict(r) for r in rows]


def count_orderflow_signals(hours: float = 24.0, signal_type: str = "") -> int:
    """Count orderflow signals in the last N hours, optionally filtered by type."""
    since = _since_hours(hours)
    with get_connection() as conn:
        if signal_type:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM orderflow_signals "
                "WHERE timestamp >= ? AND signal_type = ?",
                (since, signal_type),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM orderflow_signals WHERE timestamp >= ?",
                (since,),
            ).fetchone()
    return row["n"] or 0


def get_orderflow_stats(hours: float = 24.0) -> dict:
    """Aggregate orderflow signal counts by type for /orderflow command."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT signal_type, COUNT(*) AS n, SUM(pre_signals) AS total_pre
            FROM orderflow_signals
            WHERE timestamp >= ?
            GROUP BY signal_type
            """,
            (since,),
        ).fetchall()
    result = {"oracle": 0, "dex": 0, "protocol": 0, "total_pre_signals": 0}
    for row in rows:
        t = row["signal_type"]
        if t in result:
            result[t] = row["n"] or 0
        result["total_pre_signals"] += (row["total_pre"] or 0)
    return result


# ─────────────────────────────────────────────
# CI-3: Revert cooldowns — persistent across restarts
# ─────────────────────────────────────────────

def save_cooldown(borrower: str, expiry_ts: float) -> None:
    """Persist a NOT_LIQUIDATABLE revert cooldown to survive engine restarts.

    Called immediately after setting _revert_cooldown[borrower] in execution_worker.
    Uses UPSERT so repeated calls for the same borrower just update expiry_ts.
    """
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO revert_cooldowns (borrower, expiry_ts, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(borrower) DO UPDATE SET
                expiry_ts  = excluded.expiry_ts,
                updated_at = excluded.updated_at
            """,
            (borrower, expiry_ts, _now()),
        )


def load_cooldowns() -> dict:
    """Load active (not yet expired) cooldowns from DB on startup.

    Returns dict[borrower_address, expiry_timestamp] for all cooldowns
    that haven't expired yet. Expired rows are left in DB (cleaned lazily).
    """
    now_ts = time.time()
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT borrower, expiry_ts FROM revert_cooldowns WHERE expiry_ts > ?",
            (now_ts,),
        ).fetchall()
    return {row["borrower"]: row["expiry_ts"] for row in rows}


def clear_expired_cooldowns() -> int:
    """Delete expired cooldown rows. Called once at startup to keep the table clean."""
    now_ts = time.time()
    with get_connection() as conn:
        cursor = conn.execute(
            "DELETE FROM revert_cooldowns WHERE expiry_ts <= ?",
            (now_ts,),
        )
        return cursor.rowcount


# ─────────────────────────────────────────────
# Sniper Evolution — Execution Attempts (Loss Forensics)
# ─────────────────────────────────────────────

def insert_execution_attempt(data: dict) -> int:
    """Log a sniper/execution attempt for forensic analysis."""
    with get_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO execution_attempts (
                timestamp, borrower, collateral_symbol, debt_symbol,
                detected_at, queued_at, dequeued_at,
                precheck_started_at, precheck_finished_at,
                sign_started_at, sign_finished_at,
                sent_at, first_accept_at, tx_hash_at, receipt_at,
                precompute_age_sec,
                price_at_detection, hf_at_detection, debt_price_drift_pct,
                path, source_event, tx_hash, provider_used, status,
                first_accept_ms, receipt_ms, block_number, gas_used,
                expected_profit, loss_reason, trigger_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            """,
            (
                _now(),
                data["borrower"],
                data.get("collateral_symbol", ""),
                data.get("debt_symbol", ""),
                data.get("detected_at"),
                data.get("queued_at"),
                data.get("dequeued_at"),
                data.get("precheck_started_at"),
                data.get("precheck_finished_at"),
                data.get("sign_started_at"),
                data.get("sign_finished_at"),
                data.get("sent_at"),
                data.get("first_accept_at"),
                data.get("tx_hash_at"),
                data.get("receipt_at"),
                data.get("precompute_age_sec"),
                data.get("price_at_detection"),
                data.get("hf_at_detection"),
                data.get("debt_price_drift_pct"),
                data.get("path", "unknown"),
                data.get("source_event"),
                data.get("tx_hash"),
                data.get("provider_used"),
                data.get("status"),
                data.get("first_accept_ms"),
                data.get("receipt_ms"),
                data.get("block_number"),
                data.get("gas_used"),
                data.get("expected_profit"),
                data.get("loss_reason"),
                data.get("trigger_reason"),
            ),
        )
        return cur.fetchone()[0]


def update_execution_attempt(tx_hash: str, data: dict) -> None:
    """Update an execution attempt with receipt data (status, block, gas, loss_reason)."""
    if not tx_hash:
        return
    _update_execution_attempt("tx_hash = ?", tx_hash, data)


def update_execution_attempt_by_id(attempt_id: int | None, data: dict) -> None:
    """Update an execution attempt by primary key."""
    if not attempt_id:
        return
    _update_execution_attempt("id = ?", attempt_id, data)


def _update_execution_attempt(where_sql: str, where_arg, data: dict) -> None:
    allowed = {
        "queued_at",
        "dequeued_at",
        "precheck_started_at",
        "precheck_finished_at",
        "sign_started_at",
        "sign_finished_at",
        "sent_at",
        "first_accept_at",
        "tx_hash_at",
        "receipt_at",
        "tx_hash",
        "provider_used",
        "status",
        "first_accept_ms",
        "receipt_ms",
        "block_number",
        "gas_used",
        "loss_reason",
        # Audit09: sequencer delivery latency
        "inclusion_ms",
        "winning_rpc",
        # Audit11: not_liquidatable timing + competitor forensics
        "tx_send_ms",
        "oracle_price_at_send",
        "liq_price_at_send",
        "oracle_gate_ratio",
        "competitor_address",
        "competitor_tx_hash",
        "competitor_block_diff",
        "competitor_ahead_ms",
        "trigger_reason",
    }
    fields = [(k, v) for k, v in data.items() if k in allowed]
    if not fields:
        return
    set_sql = ", ".join(f"{k} = ?" for k, _ in fields)
    params = [v for _, v in fields]
    with get_connection() as conn:
        conn.execute(
            f"UPDATE execution_attempts SET {set_sql} WHERE {where_sql}",
            (*params, where_arg),
        )


def get_execution_attempt_for_borrower(borrower: str, seconds: int = 60) -> dict | None:
    """Get most recent execution attempt for a borrower within `seconds` window."""
    since = (datetime.now() - timedelta(seconds=seconds)).strftime('%Y-%m-%d %H:%M:%S')
    with get_connection() as conn:
        row = conn.execute(
            """
            SELECT * FROM execution_attempts
            WHERE borrower = ? AND timestamp >= ?
            ORDER BY timestamp DESC LIMIT 1
            """,
            (borrower, since),
        ).fetchone()
    return dict(row) if row else None


def get_trigger_reason_stats_from_db(hours: int = 168) -> list[dict]:
    """Historical trigger_reason stats from execution_attempts.

    Returns list of {reason, fired, success, revert, win_rate, revert_rate}.
    Default window: 168h (7 days) to accumulate enough correlated pair events.
    Rows with NULL trigger_reason (pre-migration attempts) grouped as 'standard'.
    """
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                COALESCE(trigger_reason, 'standard') AS reason,
                COUNT(*) AS fired,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS success,
                SUM(CASE WHEN status LIKE 'revert%' THEN 1 ELSE 0 END) AS revert
            FROM execution_attempts
            WHERE timestamp >= ?
            GROUP BY reason
            ORDER BY fired DESC
            """,
            (since,),
        ).fetchall()
    result = []
    for row in rows:
        fired   = row["fired"] or 0
        success = row["success"] or 0
        revert  = row["revert"] or 0
        result.append({
            "reason":      row["reason"],
            "fired":       fired,
            "success":     success,
            "revert":      revert,
            "win_rate":    f"{success/fired:.0%}" if fired else "N/A",
            "revert_rate": f"{revert/fired:.0%}"  if fired else "N/A",
        })
    return result


def get_forensics_summary(hours: int = 24) -> dict:
    """Aggregate forensics data for analysis."""
    since = _since_hours(hours)
    with get_connection() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM execution_attempts WHERE timestamp >= ?",
            (since,),
        ).fetchone()
        by_status = conn.execute(
            """
            SELECT status, COUNT(*) AS n
            FROM execution_attempts WHERE timestamp >= ?
            GROUP BY status
            """,
            (since,),
        ).fetchall()
        by_path = conn.execute(
            """
            SELECT path, COUNT(*) AS n
            FROM execution_attempts WHERE timestamp >= ?
            GROUP BY path
            """,
            (since,),
        ).fetchall()
        by_reason = conn.execute(
            """
            SELECT loss_reason, COUNT(*) AS n
            FROM execution_attempts WHERE timestamp >= ? AND loss_reason IS NOT NULL
            GROUP BY loss_reason
            """,
            (since,),
        ).fetchall()
        avg_precompute_age = conn.execute(
            "SELECT AVG(precompute_age_sec) AS avg_age FROM execution_attempts WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    return {
        "total": total["n"] or 0,
        "by_status": {r["status"]: r["n"] for r in by_status if r["status"]},
        "by_path": {r["path"]: r["n"] for r in by_path if r["path"]},
        "by_reason": {r["loss_reason"]: r["n"] for r in by_reason if r["loss_reason"]},
        "avg_precompute_age_sec": avg_precompute_age["avg_age"] or 0,
    }


def get_execution_path_summary(hours: int = 24) -> list[dict]:
    """Return attempt/execution outcome counts grouped by execution path."""
    since = _since_hours(hours)
    with get_connection() as conn:
        attempt_rows = conn.execute(
            """
            SELECT COALESCE(path, 'unknown') AS path, COUNT(*) AS attempts
            FROM execution_attempts
            WHERE timestamp >= ?
            GROUP BY COALESCE(path, 'unknown')
            """,
            (since,),
        ).fetchall()
        exec_rows = conn.execute(
            """
            SELECT
                COALESCE(path, 'unknown') AS path,
                COUNT(*) AS executions,
                SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS successes,
                SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS reverts
            FROM executions
            WHERE timestamp >= ?
            GROUP BY COALESCE(path, 'unknown')
            """,
            (since,),
        ).fetchall()

    summary: dict[str, dict] = {}
    for row in attempt_rows:
        summary[row["path"]] = {
            "path": row["path"],
            "attempts": row["attempts"] or 0,
            "executions": 0,
            "successes": 0,
            "reverts": 0,
        }
    for row in exec_rows:
        item = summary.setdefault(
            row["path"],
            {
                "path": row["path"],
                "attempts": 0,
                "executions": 0,
                "successes": 0,
                "reverts": 0,
            },
        )
        item["executions"] = row["executions"] or 0
        item["successes"] = row["successes"] or 0
        item["reverts"] = row["reverts"] or 0
    return sorted(summary.values(), key=lambda x: (-x["attempts"], -x["executions"], x["path"]))


def insert_batch_result(data: dict) -> None:
    """TGR (06.11): итог посадки пачки V6/VT6 или условной tx VT2 (холодный путь — после квитанции)."""
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO batch_results (timestamp, protocol, path, asset, round_id, ok, n_liq, profit_usd,
                                       gas_usd, tx_hash, block, tx_index, tip_gwei, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now(), data.get("protocol", "morpho"), data.get("path", "unknown"), data.get("asset"),
                data.get("round_id"), 1 if data.get("ok") else 0, int(data.get("n_liq") or 0),
                float(data.get("profit_usd") or 0.0), float(data.get("gas_usd") or 0.0),
                data.get("tx_hash"), data.get("block"), data.get("tx_index"), data.get("tip_gwei"),
                (data.get("note") or "")[:500] or None,
            ),
        )


def get_batch_summary(hours: float = 24, protocol: str | None = None) -> dict:
    """TGR: посадки пачек за окно — всего / взяли / ликвидаций / профит / газ; разбивка по пути."""
    since = _since_hours(hours)
    q, params = "", [since]
    if protocol:
        q, params = " AND protocol = ?", [since, protocol]
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT path, COUNT(*) AS n, SUM(ok) AS ok, SUM(n_liq) AS n_liq, "
            "SUM(profit_usd) AS profit, SUM(gas_usd) AS gas "
            "FROM batch_results WHERE timestamp >= ?" + q + " GROUP BY path",
            params,
        ).fetchall()
    out = {"n": 0, "ok": 0, "n_liq": 0, "profit_usd": 0.0, "gas_usd": 0.0, "by_path": {}}
    for r in rows:
        d = {"n": int(r["n"] or 0), "ok": int(r["ok"] or 0), "n_liq": int(r["n_liq"] or 0),
             "profit_usd": float(r["profit"] or 0.0), "gas_usd": float(r["gas"] or 0.0)}
        out["by_path"][r["path"]] = d
        for k in ("n", "ok", "n_liq", "profit_usd", "gas_usd"):
            out[k] += d[k]
    return out


def get_batch_totals_since(since: str, paths: tuple = ()) -> dict:
    """TGR-VTD: сумма посадок с момента since ('YYYY-MM-DD HH:MM:SS', время сервера = UTC) по путям —
    восстановление суток VT6 на старте (v6_batch.vt_day_restore)."""
    q, params = "", [since]
    if paths:
        q = " AND path IN (" + ",".join("?" for _ in paths) + ")"
        params += list(paths)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(profit_usd), 0) AS profit, COALESCE(SUM(gas_usd), 0) AS gas "
            "FROM batch_results WHERE timestamp >= ?" + q, params,
        ).fetchone()
    return {"n": int(row["n"] or 0), "profit_usd": float(row["profit"] or 0.0), "gas_usd": float(row["gas"] or 0.0)}


def get_lite_batch_summary(hours: float = 24) -> dict:
    """LITE (17.11): посадки через MorphoLiteLiquidator (note начинается с 'LITE;') за окно."""
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(ok), 0) AS ok, COALESCE(SUM(n_liq), 0) AS n_liq, "
            "COALESCE(SUM(profit_usd), 0) AS profit, COALESCE(SUM(gas_usd), 0) AS gas "
            "FROM batch_results WHERE timestamp >= ? AND note LIKE ?", (since, "LITE;%"),
        ).fetchone()
    return {"n": int(row["n"] or 0), "ok": int(row["ok"] or 0), "n_liq": int(row["n_liq"] or 0),
            "profit_usd": float(row["profit"] or 0.0), "gas_usd": float(row["gas"] or 0.0)}


def get_recent_lite_results(limit: int = 5) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM batch_results WHERE note LIKE ? ORDER BY timestamp DESC LIMIT ?", ("LITE;%", int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_batch_results(limit: int = 10) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM batch_results ORDER BY timestamp DESC LIMIT ?", (int(limit),),
        ).fetchall()
    return [dict(r) for r in rows]


def count_active_protocol_borrowers(protocol: str) -> int:
    """TGR: размер переписи протокола одним COUNT (было len(get_protocol_borrowers()) — весь список)."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM protocol_borrowers WHERE protocol = ? AND is_active = 1", (protocol,),
        ).fetchone()
    return int(row[0] or 0)


def get_path_attempts(path: str, hours: float = 24, limit: int = 200) -> list[dict]:
    """MW-TG: попытки одного пути исполнения (новые первыми) — исход по tx_hash для /moonwell*."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT timestamp, borrower, tx_hash, status, loss_reason, trigger_reason
            FROM execution_attempts
            WHERE path = ? AND timestamp >= ?
            ORDER BY timestamp DESC LIMIT ?
            """,
            (path, since, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def _percentile_ms(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile for already-filtered millisecond samples."""
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return round(ordered[0], 1)
    idx = (len(ordered) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    value = ordered[lo] if lo == hi else ordered[lo] + (ordered[hi] - ordered[lo]) * frac
    return round(value, 1)


def _timing_delta_ms(start, end) -> float | None:
    if start is None or end is None:
        return None
    try:
        delta = (float(end) - float(start)) * 1000.0
    except Exception:
        return None
    return round(delta, 3) if delta >= 0 else None


def get_execution_path_latency_summary(hours: float = 24) -> list[dict]:
    """Return per-path p50/p95 latency breakdowns from execution_attempts."""
    since = _since_hours(hours)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT
                COALESCE(path, 'unknown') AS path,
                borrower,
                detected_at,
                queued_at,
                dequeued_at,
                precheck_started_at,
                precheck_finished_at,
                sign_started_at,
                sign_finished_at,
                first_accept_at,
                receipt_at,
                first_accept_ms,
                receipt_ms
            FROM execution_attempts
            WHERE timestamp >= ?
            ORDER BY timestamp DESC
            """,
            (since,),
        ).fetchall()

    grouped: dict[str, dict] = {}
    metric_builders = {
        "detect_to_queue_ms": lambda row: _timing_delta_ms(row["detected_at"], row["queued_at"]),
        "queue_wait_ms": lambda row: _timing_delta_ms(row["queued_at"], row["dequeued_at"]),
        "precheck_ms": lambda row: _timing_delta_ms(row["precheck_started_at"], row["precheck_finished_at"]),
        "sign_ms": lambda row: _timing_delta_ms(row["sign_started_at"], row["sign_finished_at"]),
        "first_accept_ms": lambda row: (
            _timing_delta_ms(row["sign_finished_at"], row["first_accept_at"])
            if row["sign_finished_at"] is not None and row["first_accept_at"] is not None
            else (round(float(row["first_accept_ms"]), 3) if row["first_accept_ms"] is not None else None)
        ),
        "send_to_receipt_ms": lambda row: (
            _timing_delta_ms(row["first_accept_at"], row["receipt_at"])
            if row["first_accept_at"] is not None and row["receipt_at"] is not None
            else (round(float(row["receipt_ms"]), 3) if row["receipt_ms"] is not None else None)
        ),
        "end_to_end_ms": lambda row: _timing_delta_ms(row["detected_at"], row["receipt_at"]),
    }

    for row in rows:
        path = row["path"]
        bucket = grouped.setdefault(
            path,
            {
                "path": path,
                "attempts": 0,
                "unique_borrowers": set(),
                "metrics": {name: [] for name in metric_builders},
            },
        )
        bucket["attempts"] += 1
        if row["borrower"]:
            bucket["unique_borrowers"].add(row["borrower"])
        for metric_name, builder in metric_builders.items():
            value = builder(row)
            if value is not None:
                bucket["metrics"][metric_name].append(value)

    summary: list[dict] = []
    for path, bucket in grouped.items():
        item = {
            "path": path,
            "attempts": bucket["attempts"],
            "unique_borrowers": len(bucket["unique_borrowers"]),
        }
        for metric_name, samples in bucket["metrics"].items():
            item[f"{metric_name}_samples"] = len(samples)
            item[f"{metric_name}_p50"] = _percentile_ms(samples, 0.50)
            item[f"{metric_name}_p95"] = _percentile_ms(samples, 0.95)
        summary.append(item)

    return sorted(summary, key=lambda x: (-x["attempts"], x["path"]))


def count_execution_attempts(hours: int = 24) -> int:
    """Count total sniper/execution TX fires from execution_attempts table."""
    since = _since_hours(hours)
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM execution_attempts WHERE timestamp >= ?",
            (since,),
        ).fetchone()
    return row[0] or 0


# ─────────────────────────────────────────────
# Gate skip log — liq_gate_skips
# ─────────────────────────────────────────────

def insert_liq_gate_skip(data: dict) -> None:
    """Log a gate rejection for a near-liq position. Never raises — hot path safe."""
    try:
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO liq_gate_skips
                    (timestamp, path, borrower, coll_symbol, debt_symbol,
                     gate, skip_reason, hf, oracle_price, liq_price,
                     oracle_ratio, profit, precompute_age, ws_lead_ms, gate_to_skip_ms,
                     market_id, onchain_hf)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _now(),
                    data.get("path"),
                    data["borrower"],
                    data.get("coll_symbol"),
                    data.get("debt_symbol"),
                    data["gate"],
                    data["skip_reason"],
                    data.get("hf"),
                    data.get("oracle_price"),
                    data.get("liq_price"),
                    data.get("oracle_ratio"),
                    data.get("profit"),
                    data.get("precompute_age"),
                    data.get("ws_lead_ms"),
                    data.get("gate_to_skip_ms"),
                    data.get("market_id"),
                    data.get("onchain_hf"),
                ),
            )
    except Exception:
        pass


def purge_old_liq_gate_skips(days: int = 7) -> int:
    """Delete liq_gate_skips older than `days`. Returns rows deleted."""
    cutoff = f"-{days} days"
    with get_connection() as conn:
        cur = conn.execute(
            "DELETE FROM liq_gate_skips WHERE timestamp < (NOW() AT TIME ZONE 'UTC') + (?)::interval",
            (cutoff,),
        )
        return cur.rowcount
