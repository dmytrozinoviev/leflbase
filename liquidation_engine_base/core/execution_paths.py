"""Canonical execution path names used across DB, logs, and analytics."""

EXEC_PATH_UNKNOWN = "unknown"
EXEC_PATH_SNIPER_LOOP = "sniper_loop"
EXEC_PATH_PIPELINE = "pipeline"
EXEC_PATH_FAST_LANE = "fast_lane"
EXEC_PATH_PREDICTIVE = "predictive"
EXEC_PATH_BUNDLE = "bundle"
EXEC_PATH_PROTOCOL_COMPOUND = "protocol_compound"
EXEC_PATH_PROTOCOL_EULER   = "protocol_euler"
EXEC_PATH_PROTOCOL_MORPHO  = "protocol_morpho"
# MW-L L3 (13.10.2026): Moonwell (Compound v2) — MoonwellLiquidatorV1, workers/moonwell_shot.py
EXEC_PATH_PROTOCOL_MOONWELL = "protocol_moonwell"

# Two-path oracle fire distinction (v3, 2026-06-03)
# path_a: fired at T~3ms before oracle confirmed (GATE10a, PRE_EVENT_FIRE_FAST_LANE)
#         → aims for block N (same as oracle). Originally designed around
#         Arbitrum Kairos Express Lane ordering, which has no Base equivalent
#         (docs/FLASHBLOCKS_OEV_RESEARCH_2026-08-11.md). Retired/inert on Base
#         (le-base Phase 6 cleanup, 2026-08-11) — PRE_EVENT_FIRE_FAST_LANE is
#         False by default, gating code left in place as scaffolding pending a
#         Base-native fast-path redesign (candidate signal: Flashblocks).
# path_b: fired at T~767ms after receipt confirmed (oracle_poll_and_fire)
#         → guaranteed block N+1, no negative-inclusion risk. Chain-agnostic,
#         the baseline execution path on Base.
EXEC_PATH_A_PRE_EVENT       = "path_a"   # Path A: pre-event, oracle_confirmed=False
EXEC_PATH_B_ORACLE_CONFIRMED = "path_b"  # Path B: receipt confirmed, oracle_confirmed=True

# FIX-2.1 slow-sweeper (2026-06-10): fired по подтверждённому on-chain HF<1
# (getUserAccountData, ≥2 блока) в обход oracle-гейтов — режим «добивания»
# уже-ликвидируемых позиций (73% рынка берётся конкурентами на Δ≥6 блоков).
EXEC_PATH_S_SWEEPER = "path_s"

# FIX-SVR-APPLY-WINDOW (2026-07-27): выстрел в предсказанное окно применения
# SVR-цены — apply_ts прошёл, наше чтение getAssetPrice ещё не подтвердило смену.
# Отличать от path_a: тот стрелял ДО применения (выключен 2026-06-10), этот — ПОСЛЕ.
EXEC_PATH_W_APPLY_WINDOW = "path_w"
