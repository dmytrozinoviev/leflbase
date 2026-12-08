-- ─────────────────────────────────────────────────────────────────────────────
-- Liquidation Engine (Base) — Postgres schema
-- Forked from liquidation_engine_v3 (Arbitrum, SQLite). Ported 2026-08-04.
-- Timestamps: TIMESTAMP (no tz) storing local time, matching the previous
-- ISO-8601 TEXT convention — Python still writes 'YYYY-MM-DD HH:MM:SS' strings,
-- Postgres just parses/compares them natively now instead of as opaque TEXT.
-- Boolean-ish columns (is_active, success, executed, ...) stay INTEGER (0/1)
-- rather than BOOLEAN — the existing Python compares against 1/0 everywhere,
-- and changing that is out of scope for a dialect port.
--
-- Dropped vs. the Arbitrum schema: `timeboost_rounds` (Timeboost/Kairos Express
-- Lane auction rounds — no equivalent concept on Base) and its two accessor
-- functions. `svr_events` / `orderflow_signals` / `revert_cooldowns` are kept —
-- those are generic OEV/orderflow monitoring concepts, not Timeboost-specific,
-- even though they were added during the Arbitrum build.
-- ─────────────────────────────────────────────────────────────────────────────

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TIMESTAMP NOT NULL DEFAULT NOW()
);


-- Known borrowers discovered via protocol Borrow/position events
CREATE TABLE IF NOT EXISTS borrowers (
    address              TEXT PRIMARY KEY,
    first_seen           TIMESTAMP NOT NULL,
    last_seen            TIMESTAMP NOT NULL,
    last_hf              DOUBLE PRECISION,
    total_debt_usd       DOUBLE PRECISION,
    total_coll_usd       DOUBLE PRECISION,
    last_coll_price      DOUBLE PRECISION DEFAULT 0,   -- collateral USD price when last_hf was measured (HF projection baseline)
    last_debt_price      DOUBLE PRECISION DEFAULT 0,   -- debt USD price when last_hf was measured (debt-side projection)
    last_coll_symbol     TEXT,                          -- primary collateral symbol, for per-asset deep-scan bands
    last_resurrect_check TIMESTAMP,                     -- rotation cursor for the inactive-borrower resurrect sweep
    is_active            INTEGER NOT NULL DEFAULT 1     -- 0 if debt == 0
);

CREATE INDEX IF NOT EXISTS idx_borrowers_hf        ON borrowers(last_hf);
CREATE INDEX IF NOT EXISTS idx_borrowers_active    ON borrowers(is_active);
CREATE INDEX IF NOT EXISTS idx_borrowers_resurrect ON borrowers(is_active, last_resurrect_check);


-- Multi-protocol borrower state (one row per borrower × protocol)
CREATE TABLE IF NOT EXISTS protocol_borrowers (
    address         TEXT NOT NULL,
    protocol        TEXT NOT NULL,
    first_seen      TIMESTAMP,
    last_seen       TIMESTAMP,
    last_hf         DOUBLE PRECISION DEFAULT 0.0,
    hf_updated_at   DOUBLE PRECISION DEFAULT 0.0,     -- unix epoch — stale-data detection
    is_liquidatable INTEGER DEFAULT 0,
    debt_usd        DOUBLE PRECISION DEFAULT 0.0,
    coll_usd        DOUBLE PRECISION DEFAULT 0.0,
    is_active       INTEGER DEFAULT 1,
    PRIMARY KEY (address, protocol)
);

CREATE INDEX IF NOT EXISTS idx_proto_borrowers_proto ON protocol_borrowers(protocol, is_active);


-- Per-asset position breakdown (updated by position_breakdown_worker)
-- Each row = one (borrower, collateral_asset, debt_asset) pair
CREATE TABLE IF NOT EXISTS positions (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    borrower          TEXT    NOT NULL,
    collateral_asset  TEXT    NOT NULL,          -- checksummed token address
    collateral_symbol TEXT    NOT NULL,          -- e.g. "WETH"
    collateral_tokens DOUBLE PRECISION NOT NULL, -- amount in token units (NOT USD)
    collateral_usd    DOUBLE PRECISION NOT NULL, -- USD value at time of fetch
    debt_asset        TEXT    NOT NULL,          -- checksummed token address
    debt_symbol       TEXT    NOT NULL,          -- e.g. "USDC"
    debt_usd          DOUBLE PRECISION NOT NULL, -- total debt USD
    debt_liq_price    DOUBLE PRECISION DEFAULT 0,-- persisted debt-side liq price (warm-restart bootstrap)
    liq_price         DOUBLE PRECISION NOT NULL, -- USD/token at which HF = 1.0
    liq_bonus         DOUBLE PRECISION NOT NULL, -- e.g. 0.05
    health_factor     DOUBLE PRECISION NOT NULL,
    updated_at        TIMESTAMP NOT NULL,
    UNIQUE(borrower, collateral_asset, debt_asset)
);

CREATE INDEX IF NOT EXISTS idx_positions_borrower ON positions(borrower);
CREATE INDEX IF NOT EXISTS idx_positions_hf       ON positions(health_factor);
CREATE INDEX IF NOT EXISTS idx_positions_updated  ON positions(updated_at);


-- Liquidation opportunities that passed decision_worker filters
-- Analytics + kill switch input (avg PGR, opportunity rate)
CREATE TABLE IF NOT EXISTS opportunities (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp           TIMESTAMP NOT NULL,
    borrower            TEXT    NOT NULL,
    collateral_symbol   TEXT    NOT NULL,
    debt_symbol         TEXT    NOT NULL,
    debt_to_cover_usd   DOUBLE PRECISION NOT NULL,
    expected_profit_usd DOUBLE PRECISION NOT NULL,
    pgr                 DOUBLE PRECISION NOT NULL,  -- profit / gas ratio
    score               INTEGER NOT NULL,           -- 0-100
    liq_bonus           DOUBLE PRECISION NOT NULL,
    eth_price_usd       DOUBLE PRECISION,
    gas_price_gwei      DOUBLE PRECISION,
    executed            INTEGER NOT NULL DEFAULT 0  -- 1 after execution attempt
);

CREATE INDEX IF NOT EXISTS idx_opp_timestamp ON opportunities(timestamp);
CREATE INDEX IF NOT EXISTS idx_opp_borrower  ON opportunities(borrower);
CREATE INDEX IF NOT EXISTS idx_opp_pgr       ON opportunities(pgr);


-- On-chain execution results (one row per liquidation attempt)
CREATE TABLE IF NOT EXISTS executions (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    opportunity_id      INTEGER REFERENCES opportunities(id),
    attempt_id          INTEGER,
    timestamp           TIMESTAMP NOT NULL,
    path                TEXT    NOT NULL DEFAULT 'unknown',
    borrower            TEXT    NOT NULL,
    collateral_symbol   TEXT    NOT NULL,
    debt_symbol         TEXT    NOT NULL,
    debt_to_cover_usd   DOUBLE PRECISION NOT NULL,
    expected_profit_usd DOUBLE PRECISION NOT NULL,
    pgr                 DOUBLE PRECISION NOT NULL,
    score               INTEGER NOT NULL,
    tx_hash             TEXT,                    -- NULL if tx never sent
    gas_used            BIGINT,
    gas_price_gwei      DOUBLE PRECISION,
    gas_cost_usd        DOUBLE PRECISION,
    success             INTEGER NOT NULL DEFAULT 0,  -- 1=success, 0=revert/error
    error               TEXT,                    -- error message if failed
    elapsed_ms          DOUBLE PRECISION,        -- time from decision to receipt
    -- Latency breakdown (ms)
    detect_to_decision_ms  DOUBLE PRECISION,     -- hf_worker → decision_worker
    queue_ms               DOUBLE PRECISION,     -- time in opportunity_queue
    precheck_ms            DOUBLE PRECISION,     -- getUserAccountData RPC
    -- Revert analysis
    revert_category     TEXT,                    -- competitor/slippage/out_of_gas/profit_check/transfer/liquidity/other
    revert_reason       TEXT,                    -- raw reason string from eth_call replay
    -- Competitor data (populated when revert_category = 'competitor')
    competitor_address        TEXT,              -- liquidator address
    competitor_block_diff     INTEGER,           -- blocks ahead of us
    competitor_ahead_ms       DOUBLE PRECISION,  -- estimated ms advantage
    competitor_gas_price_gwei DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_exec_timestamp ON executions(timestamp);
CREATE INDEX IF NOT EXISTS idx_exec_success   ON executions(success);
CREATE INDEX IF NOT EXISTS idx_exec_borrower  ON executions(borrower);
CREATE INDEX IF NOT EXISTS idx_exec_path      ON executions(path, timestamp);


-- Kill switch trigger events
CREATE TABLE IF NOT EXISTS kill_switch_log (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    reason       TEXT NOT NULL,
    triggered_at TIMESTAMP NOT NULL
);


-- Scanner persistence (last scanned block, etc.)
CREATE TABLE IF NOT EXISTS scanner_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);


-- Positions liquidated by competitors that we were watching but never attempted
CREATE TABLE IF NOT EXISTS missed_liquidations (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp              TIMESTAMP NOT NULL,
    borrower               TEXT    NOT NULL,
    collateral_symbol      TEXT    NOT NULL,
    debt_symbol            TEXT    NOT NULL,
    debt_usd               DOUBLE PRECISION,
    liq_price              DOUBLE PRECISION,     -- tracked liq price at last check
    watchlist_duration_sec DOUBLE PRECISION,     -- seconds from first_seen to now
    liq_block              BIGINT,               -- block where competitor liquidated
    competitor             TEXT,                 -- liquidator address
    competitor_gas_gwei    DOUBLE PRECISION,      -- gas price competitor used
    reason                 TEXT,                 -- 'not_discovered' | 'watchlist_missed'
    was_pre_computed       INTEGER DEFAULT 0,
    pre_computed_age_sec   DOUBLE PRECISION,
    estimated_profit_usd   DOUBLE PRECISION,
    would_be_filtered      INTEGER,
    filter_reason          TEXT,
    reason_not_in_db       TEXT,
    -- Atlas/SVR solver auction win (protocol recapture, not a searcher competitor —
    -- see le-base précheck OEV-capture forensics). Not a systematic miss.
    is_atlas               INTEGER DEFAULT 0,
    -- G4 (пролив 2026-09-02): `competitor` теперь РОУТЕР транзакции (кто вошёл в
    -- протокол), а здесь — вызвавший адрес из самого лога. У Atlas это солвер, и их
    -- много при одном роутере: пока в БД писался только он, монополия Atlas на Base
    -- (98.6% премии 02.09) выглядела как 18 независимых конкурентов.
    -- ⚠️ На живой БД добавляется миграцией 1 (db/database.py::_migrate), а НЕ этим
    -- файлом: CREATE TABLE IF NOT EXISTS существующую таблицу не трогает.
    solver                 TEXT
);

CREATE INDEX IF NOT EXISTS idx_missed_timestamp ON missed_liquidations(timestamp);
CREATE INDEX IF NOT EXISTS idx_missed_borrower  ON missed_liquidations(borrower);


-- Price update events — tracks update frequency and latency per source
CREATE TABLE IF NOT EXISTS price_updates (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMP NOT NULL,
    symbol      TEXT    NOT NULL,
    price       DOUBLE PRECISION NOT NULL,
    interval_ms DOUBLE PRECISION,               -- ms since last update for this symbol (NULL = first)
    source      TEXT    NOT NULL                -- 'ws' or 'http'
);

CREATE INDEX IF NOT EXISTS idx_price_updates_symbol ON price_updates(symbol, timestamp);


-- RPC call latencies for p95 monitoring
CREATE TABLE IF NOT EXISTS pipeline_latency (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMP NOT NULL,
    rpc_type    TEXT    NOT NULL,               -- 'precheck', 'send_tx', 'wait_receipt', 'competitor_check', 'positions_fetch'
    latency_ms  DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_latency_rpc_type ON pipeline_latency(rpc_type, timestamp);


-- Sniper / execution path forensics
CREATE TABLE IF NOT EXISTS execution_attempts (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp            TIMESTAMP NOT NULL,
    borrower             TEXT NOT NULL,
    collateral_symbol    TEXT,
    debt_symbol          TEXT,
    detected_at          DOUBLE PRECISION,
    queued_at            DOUBLE PRECISION,
    dequeued_at          DOUBLE PRECISION,
    precheck_started_at  DOUBLE PRECISION,
    precheck_finished_at DOUBLE PRECISION,
    sign_started_at      DOUBLE PRECISION,
    sign_finished_at     DOUBLE PRECISION,
    sent_at              DOUBLE PRECISION,
    first_accept_at      DOUBLE PRECISION,
    tx_hash_at           DOUBLE PRECISION,
    receipt_at           DOUBLE PRECISION,
    precompute_age_sec   DOUBLE PRECISION,
    price_at_detection   DOUBLE PRECISION,
    hf_at_detection      DOUBLE PRECISION,
    debt_price_drift_pct DOUBLE PRECISION,
    path                 TEXT,
    source_event         TEXT,
    tx_hash              TEXT,
    provider_used        TEXT,
    status               TEXT,
    first_accept_ms      DOUBLE PRECISION,
    receipt_ms           DOUBLE PRECISION,
    block_number         BIGINT,
    gas_used             BIGINT,
    expected_profit      DOUBLE PRECISION,
    loss_reason          TEXT,
    trigger_reason       TEXT,        -- standard|ratio_depeg|oracle_lag|cache_drift
    inclusion_ms         DOUBLE PRECISION,  -- Audit09: block inclusion latency (send→block_timestamp, ms)
    winning_rpc          TEXT,        -- Audit09: RPC URL that returned tx_hash first
    tx_send_ms           DOUBLE PRECISION,  -- Audit11: price/detect event → send ACK latency
    oracle_price_at_send DOUBLE PRECISION,  -- Audit11: oracle price observed before send
    liq_price_at_send    DOUBLE PRECISION,  -- Audit11: cached liquidation price before send
    oracle_gate_ratio    DOUBLE PRECISION,  -- Audit11: oracle_price_at_send / liq_price_at_send
    competitor_address   TEXT,        -- Audit11: liquidator found near our revert block
    competitor_tx_hash   TEXT,        -- Audit11: competitor liquidation tx hash
    competitor_block_diff INTEGER,
    competitor_ahead_ms  DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_exec_attempts_ts        ON execution_attempts(timestamp);
CREATE INDEX IF NOT EXISTS idx_exec_attempts_borrower  ON execution_attempts(borrower);
CREATE INDEX IF NOT EXISTS idx_exec_attempts_path_ts   ON execution_attempts(path, timestamp);
CREATE INDEX IF NOT EXISTS idx_exec_attempts_reason    ON execution_attempts(trigger_reason, timestamp);


-- Liquidation cascade events (3+ liquidations of same asset within 20s window)
CREATE TABLE IF NOT EXISTS cascade_events (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at            TIMESTAMP NOT NULL,
    asset                 TEXT    NOT NULL,
    n_liquidations        INTEGER NOT NULL,
    total_debt_usd        DOUBLE PRECISION NOT NULL,
    price_range_pct       DOUBLE PRECISION NOT NULL,  -- actual price spread within cascade window
    cumulative_impact_pct DOUBLE PRECISION NOT NULL,  -- estimated cumulative DEX pool impact
    estimated_arb_profit  DOUBLE PRECISION NOT NULL,  -- net arb profit estimate after fees
    upcoming_debt_usd     DOUBLE PRECISION NOT NULL,  -- debt in watchlist within next 1%
    window_sec            DOUBLE PRECISION NOT NULL   -- actual time span of the cascade
);

CREATE INDEX IF NOT EXISTS idx_cascade_created ON cascade_events(created_at);
CREATE INDEX IF NOT EXISTS idx_cascade_asset   ON cascade_events(asset);


-- Per-RPC tx submission latencies for dynamic RPC ranking
CREATE TABLE IF NOT EXISTS rpc_performance_stats (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMP NOT NULL,
    rpc_name    TEXT    NOT NULL,        -- 'primary', 'backup', 'exec2', 'exec3'
    latency_ms  DOUBLE PRECISION NOT NULL,
    accepted    INTEGER NOT NULL DEFAULT 1,  -- 1 if node accepted the tx
    tx_type     TEXT                         -- 'liquidation' / 'arb'
);
CREATE INDEX IF NOT EXISTS idx_rpc_perf_ts ON rpc_performance_stats(rpc_name, timestamp);


-- Oracle vs DEX spot price divergence log
CREATE TABLE IF NOT EXISTS oracle_dex_gaps (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp     TIMESTAMP NOT NULL,
    asset         TEXT    NOT NULL,
    oracle_price  DOUBLE PRECISION NOT NULL,
    dex_price     DOUBLE PRECISION NOT NULL,
    gap_pct       DOUBLE PRECISION NOT NULL   -- signed: + = oracle above DEX
);
CREATE INDEX IF NOT EXISTS idx_oracle_gap_ts ON oracle_dex_gaps(asset, timestamp);


-- Liquidation execution stats per strategy
-- One row per strategy; updated atomically on each opportunity detection / execution.
CREATE TABLE IF NOT EXISTS strategy_stats (
    strategy        TEXT    PRIMARY KEY,   -- "liquidation", "oracle_arb", etc.
    executions      INTEGER NOT NULL DEFAULT 0,
    successes       INTEGER NOT NULL DEFAULT 0,
    total_profit    DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    avg_profit      DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    win_rate        DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    last_updated    TIMESTAMP NOT NULL
);

INSERT INTO strategy_stats (strategy, executions, successes, total_profit, avg_profit, win_rate, last_updated)
VALUES
    ('liquidation',   0, 0, 0.0, 0.0, 0.0, NOW()),
    ('oracle_arb',    0, 0, 0.0, 0.0, 0.0, NOW()),
    ('cross_dex_arb', 0, 0, 0.0, 0.0, 0.0, NOW()),
    ('perp_liq_arb',  0, 0, 0.0, 0.0, 0.0, NOW()),
    ('cascade_arb',   0, 0, 0.0, 0.0, 0.0, NOW()),
    ('backrun',       0, 0, 0.0, 0.0, 0.0, NOW())
ON CONFLICT (strategy) DO NOTHING;


-- Sequencer congestion metrics
CREATE TABLE IF NOT EXISTS sequencer_metrics (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp        TIMESTAMP NOT NULL,
    avg_block_ms     DOUBLE PRECISION NOT NULL,
    congested        INTEGER NOT NULL DEFAULT 0,
    congestion_score DOUBLE PRECISION NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_seq_metrics_ts ON sequencer_metrics(timestamp);

-- Worker health snapshots
CREATE TABLE IF NOT EXISTS worker_health (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp      TIMESTAMP NOT NULL,
    worker_name    TEXT    NOT NULL,
    healthy        INTEGER NOT NULL DEFAULT 1,
    last_seen_sec  DOUBLE PRECISION NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_worker_health_ts ON worker_health(timestamp);


-- Decision-level missed opportunities (persistent). Records positions that
-- were liquidatable (HF < execution threshold) but rejected by profit/PGR/size
-- filters in decision_worker. Used for threshold tuning analysis across restarts.
CREATE TABLE IF NOT EXISTS decision_misses (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp           TIMESTAMP NOT NULL,
    reason              TEXT    NOT NULL,        -- 'profit_too_low', 'pgr_too_low'
    borrower            TEXT    NOT NULL,
    collateral_symbol   TEXT    NOT NULL,
    debt_symbol         TEXT    NOT NULL,
    debt_usd            DOUBLE PRECISION NOT NULL,
    hf                  DOUBLE PRECISION NOT NULL,
    expected_profit     DOUBLE PRECISION,   -- estimated profit at reject time
    pgr                 DOUBLE PRECISION,   -- profit/gas ratio at reject time
    threshold_profit    DOUBLE PRECISION,   -- MIN_PROFIT_USD active at time
    threshold_pgr       DOUBLE PRECISION,   -- MIN_PGR active at time
    gas_cost_usd        DOUBLE PRECISION    -- estimated gas cost at reject time
);

CREATE INDEX IF NOT EXISTS idx_dm_timestamp ON decision_misses(timestamp);
CREATE INDEX IF NOT EXISTS idx_dm_reason    ON decision_misses(reason, timestamp);
CREATE INDEX IF NOT EXISTS idx_dm_pair      ON decision_misses(collateral_symbol, debt_symbol);


-- Gate chain rejection log — near-liq positions (HF < 1.008) only, TTL 7 days.
-- Captures WHY sniper didn't fire on a near-liquidatable position. Written
-- asynchronously via _gate_skip_queue in sniper_loop (never blocks hot path).
CREATE TABLE IF NOT EXISTS liq_gate_skips (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp       TIMESTAMP NOT NULL,
    path            TEXT,               -- 'A' main loop / 'D' Phase-2 fast-lane
    borrower        TEXT    NOT NULL,
    coll_symbol     TEXT,
    debt_symbol     TEXT,
    gate            TEXT    NOT NULL,   -- 'GATE0_revert' | 'GATE0_cooldown' | 'GATE9_stale' | 'GATE12_oracle' | ...
    skip_reason     TEXT    NOT NULL,   -- raw _skip() reason string
    hf              DOUBLE PRECISION,
    oracle_price    DOUBLE PRECISION,
    liq_price       DOUBLE PRECISION,
    oracle_ratio    DOUBLE PRECISION,   -- oracle_price / liq_price
    profit          DOUBLE PRECISION,   -- pos.pre_profit
    precompute_age  DOUBLE PRECISION,   -- seconds since last precompute
    ws_lead_ms      DOUBLE PRECISION,   -- get_ws_lead_ms() at skip time
    gate_to_skip_ms DOUBLE PRECISION,   -- (time.time() - t_wake) * 1000
    market_id       TEXT,               -- Morpho marketId (per-market oracle/lltv); NULL for Aave/Compound
    onchain_hf      DOUBLE PRECISION    -- authoritative on-chain HF at skip time (Morpho confirm)
);

CREATE INDEX IF NOT EXISTS idx_lgs_ts       ON liq_gate_skips(timestamp);
CREATE INDEX IF NOT EXISTS idx_lgs_gate     ON liq_gate_skips(gate, timestamp);
CREATE INDEX IF NOT EXISTS idx_lgs_reason   ON liq_gate_skips(skip_reason, timestamp);
CREATE INDEX IF NOT EXISTS idx_lgs_borrower ON liq_gate_skips(borrower, timestamp);


-- SVR/Atlas-style bundle monitoring (oracle-update + liquidation bundled together).
-- Generic OEV-detection concept, not Timeboost-specific — kept for Base (Atlas
-- EntryPoint exists on Base per le-base précheck, capture rate just much lower).
CREATE TABLE IF NOT EXISTS svr_events (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp    TIMESTAMP NOT NULL,
    feed         TEXT NOT NULL,
    asset        TEXT NOT NULL,
    borrower     TEXT,
    bundle_tx    TEXT NOT NULL,
    block_number BIGINT,
    new_price    DOUBLE PRECISION DEFAULT 0.0,
    same_tx      INTEGER DEFAULT 0    -- 1 if oracle+liq in same tx
);
CREATE INDEX IF NOT EXISTS idx_svr_events_ts    ON svr_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_svr_events_asset ON svr_events(asset, timestamp);


-- Orderflow Strategy Layer signals
CREATE TABLE IF NOT EXISTS orderflow_signals (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMP NOT NULL,
    signal_type TEXT NOT NULL,   -- oracle | dex | protocol
    asset       TEXT NOT NULL,
    borrower    TEXT,
    details     TEXT,
    pre_signals INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_orderflow_ts   ON orderflow_signals(timestamp);
CREATE INDEX IF NOT EXISTS idx_orderflow_type ON orderflow_signals(signal_type, timestamp);


-- Persistent NOT_LIQUIDATABLE cooldowns (survives restarts, unlike the
-- in-memory-only _revert_cooldown dict — without this, every restart
-- re-attacks the same positions immediately).
CREATE TABLE IF NOT EXISTS revert_cooldowns (
    borrower   TEXT PRIMARY KEY,
    expiry_ts  DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cooldowns_expiry ON revert_cooldowns(expiry_ts);


-- watchlist_snapshot_publisher's live-watchlist snapshot (folded in from its
-- previously-separate watchlist_live.db SQLite file — see feedback memory on
-- SQLite WAL contention; this was a second, previously-unnoticed instance of
-- the same single-writer-file-lock risk class). Column set + types match the
-- original _DDL/_INSERT exactly (updated_at/*_at columns are raw unix-epoch
-- floats from time.time(), NOT TIMESTAMP — preserved as-is).
CREATE TABLE IF NOT EXISTS watchlist_live (
    borrower             TEXT,
    collateral_symbol    TEXT, debt_symbol TEXT,
    collateral_amount    DOUBLE PRECISION, debt_amount DOUBLE PRECISION,
    liq_price            DOUBLE PRECISION, liq_price_updated_at DOUBLE PRECISION,
    onchain_hf           DOUBLE PRECISION, onchain_hf_at DOUBLE PRECISION,
    pre_profit           DOUBLE PRECISION, pre_computed_at DOUBLE PRECISION,
    presigned            INTEGER, presigned_fresh INTEGER,
    executing            INTEGER, revert_blocked INTEGER, incl_blocked INTEGER,
    tier                 TEXT, hf DOUBLE PRECISION, updated_at DOUBLE PRECISION,
    protocol             TEXT NOT NULL DEFAULT 'aave',
    PRIMARY KEY (borrower, protocol)
);
CREATE TABLE IF NOT EXISTS snapshot_meta (key TEXT PRIMARY KEY, value TEXT);


-- ─────────────────────────────────────────────────────────────────────────────
-- Migrations (idempotent, replayed on every init_db — a live Postgres DB is NOT
-- re-created by the CREATE TABLE IF NOT EXISTS blocks above, so a column added
-- after the table already exists on a server MUST land here as well).
-- ─────────────────────────────────────────────────────────────────────────────

-- P1-1 (2026-08-21, execution-pipeline review): morpho_gate telemetry. A Morpho
-- skip is per-MARKET (its oracle, its lltv), and the number that decides it is the
-- authoritative on-chain HF — neither had a column. Without them the 1524 "onchain
-- HF≥1" skips of 12-21.08 could only be reconstructed from journald.
ALTER TABLE liq_gate_skips ADD COLUMN IF NOT EXISTS market_id  TEXT;
ALTER TABLE liq_gate_skips ADD COLUMN IF NOT EXISTS onchain_hf DOUBLE PRECISION;


-- TGR (06.11.2026): итоги пачек V6/VT6 и условной tx VT2 — по одной строке на посадку (наша tx в цепи).
-- Отдельно от executions намеренно: kill switch (get_consecutive_reverts / get_daily_loss_usd) читает
-- executions, а у VT6 свой стоп по чистому убытку за сутки (v6_batch.vt_budget_ok) — пустая пачка
-- не должна ставить на паузу одиночные пути Morpho. Читатель — TG (/status, /morpho, /vt).
CREATE TABLE IF NOT EXISTS batch_results (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    timestamp   TIMESTAMP NOT NULL,
    protocol    TEXT NOT NULL,              -- morpho | moonwell
    path        TEXT NOT NULL,              -- v6_vt | v6_nstar | v6_race | vt2 (liq_attribution.PATH_LABEL)
    asset       TEXT,
    round_id    BIGINT,
    ok          INTEGER NOT NULL DEFAULT 0, -- 1 = взяли хотя бы одну позицию
    n_liq       INTEGER NOT NULL DEFAULT 0,
    profit_usd  DOUBLE PRECISION NOT NULL DEFAULT 0,
    gas_usd     DOUBLE PRECISION NOT NULL DEFAULT 0,
    tx_hash     TEXT,
    block       BIGINT,
    tx_index    INTEGER,
    tip_gwei    DOUBLE PRECISION,
    note        TEXT                        -- кто взял цели / причина пустой посадки
);
CREATE INDEX IF NOT EXISTS idx_batch_results_ts ON batch_results(timestamp);
