---
name: project-le-base-arbitrum-decoupling-plan-2026-08-04
description: "le-base: full audit + phased plan to strip Arbitrum artifacts from liquidation_engine_base and finish Base-specific patches, documented for session-by-session work"
metadata: 
  node_type: memory
  type: project
  modified: 2026-08-11T22:18:35.918Z
  originSessionId: faf62894-fa7e-4286-95b7-2514f053ec19
---

Full grep-audit of `liquidation_engine_base/` (2026-08-04, after fork commit `fe42e182`)
found ~70 files still touching Arbitrum/ARB_/Timeboost/Kairos/Gattaca/sequencer/`_v3`
naming — ranging from a single stale comment to 2500-line files whose logic is built
entirely on Arbitrum-only assumptions (Timeboost express-lane, no public mempool,
Camelot DEX). User wants full decoupling from `liquidation_engine_v3` (no shared code,
naming, or architectural assumptions) while keeping everything Base needs working.

Plan written to
`liquidation_engine_base/docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md` —
**read that file before continuing this work**, it has the full file-by-file inventory.
Structured as 6 new phases, each sized for its own session:

- **Phase 3** — mechanical rename (`ARB_*` env vars → generic, strip `_v3` suffixes).
  Low risk. Catch: `tests/conftest.py:18` defaults to a *live Arbitrum RPC URL*, not
  just a wrong name.
- **Phase 4** — delete dead artifacts: `analytics/forensics_0605/` (~588K, one-off
  Arbitrum incident forensics), `analytics/results_competitor/` (~2.8M),
  `competitor_audit_v3.py`/`competitor_latency_v3.py` (saturated with Arbitrum
  constants, recommend rewrite-later over port), `STRATEGY_EXPANSION_RESEARCH_2026-06-12.md`.
- **Phase 5** — Base data/constants: unfilled `AAVE_DATA_PROVIDER` + Compound Comet
  addresses (already known TODO), plus newly found: block-time-calibrated constants
  wrong by 8x (Arbitrum 0.25s vs Base 2s blocks — `BLOCKS_PER_HOUR=14_400`,
  `SWEEPER_MIN_SUB1_AGE_SEC=0.5`, `_ARB_BLOCK_TIME=0.25` — same failure class as
  [[project-coverage-gap-deepscan-starvation]] if left uncorrected), gas floor
  constants, Chainlink feed/whitelist table (largest item, needs Base census research
  reusing [[project-base-precheck-2026-08-03]] work). **Priority sub-item**:
  `scripts/fund_compound_wallets.py:60` has an Arbitrum Nitro-specific intrinsic-gas
  quirk comment that risks silently breaking real gas-limit math if it's load-bearing —
  check this one first, before the rest of Phase 5.
- **Phase 6** (= old fork-plan "Phase 4", renumbered) — architectural redesign of
  execution/broadcast: `services/sequencer_feed.py` (857 lines, raw Arbitrum Nitro WSS
  feed, no Base equivalent), `services/gattaca_sender.py`, `core/execution_paths.py`
  (path_a/path_b Kairos split), `workers/sniper_broadcast.py` (1101 lines, Kairos-primary),
  `workers/sniper_gates.py` (2405 lines), `analysis/svr_bundle_detector.py` (OEV-detect
  strategy assumes no public mempool — **false on Base**, needs different strategy not
  just new address). New finding not in original fork scope: **Camelot DEX** routing
  (Arbitrum-only, no Base deployment) is wired into `config.py`, several adapters, and
  Solidity contracts — needs a venue decision (Aerodrome vs Uniswap-V3-only), open
  question for the user. Recommend a separate research-only session before writing any
  code here.
- **Phase 7** (= old fork-plan "Phase 3", renumbered) — contract-level: `pay_kairos` is
  baked into the deployed `FlashLiquidator.liquidate()` ABI, not just Python; Camelot
  router in Solidity; `deploy_protocol_morpho.js:29` still has the old Arbitrum-derived
  Morpho address instead of reusing config.py's verified Base one. Depends on Phase 6.
- **Phase 8** — final verification checklist (grep sweeps for zero Arbitrum/ARB_/
  Timeboost/v3-path references) before calling the engine server-ready.

**How to apply**: don't re-derive the audit — the plan doc has the full file:line
inventory already classified (RENAME_ONLY / DELETE / CONFIG_CONSTANT /
CORE_REWRITE_NEEDED / COMMENT_ONLY / ALREADY_HANDLED). Start with Phase 3+4 (safe,
mechanical, can run in one session together); Phase 6 needs a research spike before any
code.

**Phase 3 — ЗАКРЫТА 2026-08-05, commit `9caef96d`.** `ARB_*` env-var names stripped to
generic (`RPC_WARM`, `WS_ORACLE`, etc.) across all live files from the §3.1 list, plus
`contracts/hardhat.config.js`/`morpho_liquidate.test.js` (not in original list, broke
silently otherwise since they read the same env names directly). `tests/conftest.py`
value fixed to a Base RPC (was defaulting to live `arb1.arbitrum.io`). `_v3` renaming
turned out to be a no-op — every occurrence lives inside the four files already slated
for Phase 4 deletion (`canary_v3.py`, `competitor_audit_v3.py`,
`competitor_latency_v3.py`, `full_report_v3.py`) plus `forensics_0605/`; left untouched
on purpose, don't redo. Deliberately deferred to Phase 5 (CONFIG_CONSTANT, not
RENAME_ONLY — renaming without the Base value would just be cosmetic over a wrong
number): `config.ARBITRUM_MIN_GAS_PRICE_WEI` and `_ARB_BLOCK_TIME`
(`services/receipt_collector.py` — wasn't even in the original §3.1 file list, only
surfaced via the Phase-3 grep criterion). Tests: 378 passed / 4 failed, identical to
pre-session baseline (failures are in `test_morpho_discovery.py` /
`test_sniper_gates.py::TestHappyPath`, untouched by this session's diff — pre-existing).
New finding, out of Phase 3 scope: `docs/RPC_MAP.md` is a fully stale Arbitrum-era doc
(titled "RPC Map — Liquidation Engine V3", describes arb1-sequencer/old `ARB_*` names),
copied wholesale by the fork and never adapted — candidate for rewrite/archive nearer
Phase 5 once the Base RPC pool/timing constants settle. **Next up per plan §9: Phase
4** (delete dead artifacts) — plan doc itself notes Phase 3+4 can run same session, but
this session stopped at Phase 3 per user's explicit "each phase = separate session".

**User resolved all three open questions same-day (2026-08-04, session 2) — plan doc
§10 has the full log, key points:**
1. **Camelot swap-venue replacement** (Aerodrome vs Uniswap-V3-only) — needs real
   research, not a guess; user initially conflated this with the flash-loan source
   (which is already solved, Aave Pool) — doc now explicitly distinguishes: Camelot was
   only ever the mid-pipeline collateral→repay-asset SWAP venue, not the flash-loan
   provider. Formalized as a Phase 6 research subtask (§6.1): candidate DEXes, liquidity
   depth measured on the actual Aave/Compound/Morpho Base whitelist pairs (reuse
   précheck census methodology), Solidity integration cost per candidate.
2. **`competitor_audit_v3.py`/`competitor_latency_v3.py` fate** — just delete, no
   relocation-as-reference. User's reasoning: the original stays reachable in
   `liquidation_engine_v3/`, same Radar monorepo — no need to duplicate.
3. **Phase 6 depth** — full redesign, not a minimal stopgap, but the redesign
   explicitly carries forward validated v3 engineering principles (kill-switch
   revert-type discipline, on-chain-confirm-before-cache discipline, broadcast
   redundancy, silent-failure discipline) while re-deriving Base-specific mechanics
   (thresholds, timing) rather than copying numbers. User also flagged v3 practices may
   not be optimal — doc adds this reasoning: much of Arbitrum's complexity (Timeboost
   bidding, pre-oracle path_a fire) was a direct response to near-monopolist competition
   (Atlas ~96% capture); Base's OEV capture is far lower per précheck (Aave 8.6%, Morpho
   0.1%, Compound 4.9%), so some of that complexity may be overengineering for Base's
   current competitive stage — worth questioning, not just porting.

**Phase 4 — ЗАКРЫТА 2026-08-05, commit `52545af3`.** Original 8-item table deleted
as-is (forensics_0605, results_competitor, competitor_audit_v3.py/
competitor_latency_v3.py, COMPETITOR_AUDIT_README.md, STRATEGY_EXPANSION_RESEARCH,
dated full_report; `contracts/artifacts/` moved to `.gitignore` + `git rm --cached`,
not point-cleaned). Mid-session the user twice pushed the scope wider than the
written plan — pattern worth remembering for future phases: **don't wait to be told
file-by-file, sweep the whole directory for the same class of dead weight once one
instance is confirmed**.
1. "здесь надо удалить вообще все скрипты и их результаты, они нам не нужны в этой
   папке для Base" → whole `analytics/` gutted, not just the 8-item table: also
   `canary_v3.py`, `full_report_v3.py`, `liq_pipeline_report.py` (originally slated
   for *rename* in §3.2, now deleted instead — supersedes that) plus
   `results/`, `results_canary/`, `results_pipeline/`. `analytics/` is now 0 bytes.
2. "а тут? .../scripts — пройдись по всем... мы всегда можем в
   liquidation_engine_v3 найти всё что нам надо" → same sweep applied to
   `scripts/` + `contracts/scripts/`. Found and deleted 3 more items not in the
   original audit table: `fund_compound_contract.py` (existed only to fund
   `KAIROS_PAYMENT_ADDRESS`, default target was the deprecated `0x605E...` Arbitrum
   contract), `seed_compound_census_from_v2.py` (one-time migration from
   `liquidation_engine_v2.db` on Ohio — no v2-equivalent exists for Base, nothing to
   migrate from), `scripts/results_rpc_stress_test/` (dated Arbitrum-era benchmark
   dump, `arb1-CDN` block 469M). Plus `contracts/scripts/migrate_eth.py` — v2-only
   tool, docstring literally says `cd liquidation_engine_v2/contracts`, had a
   **hardcoded Arbitrum Alchemy API key** in plaintext.
3. Extended the same question to `tests/` — but this one has a real difference from
   `analytics/`/`scripts/`: those were confirmed-dead (zero external references).
   `tests/` mostly tests live, chain-agnostic logic; only 4 of 28 files even mention
   Kairos/Gattaca/Timeboost/Camelot/Arbitrum, and those are individual test
   functions inside otherwise-generic files (`test_sniper_broadcast.py`,
   `test_gas_fire_headroom.py`, `test_corr_reverse_false_positive.py`,
   `test_phase5_fixes.py`), paired with source code (`sniper_broadcast.py`,
   `gattaca_sender.py`) that **still runs today** and is only scheduled for redesign
   in Phase 6 (not yet started). Flagged this distinction explicitly and asked —
   user agreed to leave these tests until Phase 6, so as not to strip test coverage
   off code that's still live. **Don't auto-delete tests paired with not-yet-deleted
   source** — that's a different risk class than deleting an orphaned script, ask
   first even when the user's general instruction is "clean up more aggressively."

**Deliberately left alone in `scripts/`/`contracts/`** (live infra, not dead
weight): `fund_compound_wallets.py` (Arbitrum-specific intrinsic-gas comment, but
that's Phase 5 §5.3's first-priority item, not Phase 4), `rpc_stress_test.py`
(chain-agnostic, "unverified on Base" note is also Phase 5), `contracts/src/*.sol` +
`deploy.js`/`deploy_protocol.js`/`deploy_protocol_morpho.js`/
`fork_liquidation_test.js` (Kairos/Camelot references inside are Phase 6/7 rewrite
targets, not deletable now — they're the only working deploy path for the contract
that's still in `src/`).

Tests after full session: 378 passed / 4 failed, same baseline as Phase 3
(`test_morpho_discovery.py` ×2, `test_sniper_gates.py::TestHappyPath` ×2,
pre-existing).

**Phase 5 — first session ЗАКРЫТА ЧАСТИЧНО 2026-08-05, commit `4ec9c532`.**
`COLLATERAL_WHITELIST`/`CHAINLINK_FEEDS`/`DEBT_TOKENS`/`STABLECOINS` rebuilt from real
Aave v3 Base on-chain reads (15 reserves via `Pool.getReservesList()`, only 5 borrowable
— very different from Arbitrum's 12). Timing constants recalibrated for Base's 2s blocks
(was Arbitrum 0.25s). Gas floor rebuilt (`BASE_MIN_GAS_PRICE_WEI`), plus an important
finding: "overpay is free" is an Arbitrum Nitro quirk, NOT general EIP-1559 — Base
(vanilla OP-stack) actually charges full gasPrice on legacy tx, floor/cap model needs a
real rethink later. **Not done, left explicit**: `UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS`
(~500 lines, still 100% Arbitrum) and ~10 other symbol-tied structures
(`LST_COLLATERAL_SYMBOLS`, `SAME_ASSET_SYMBOLS`, `THIN_RESERVE_SYMBOLS`,
`DUAL_AGGREGATOR_ASSETS`, `SVR_AFFECTED_ASSETS`, `GMX_PYTH_SIGNAL_ASSETS`,
`BALANCER_LIQ_DEBT_V2_ASSETS`). Tests 378/382, same baseline.

**Phase 5 — continuation session ЗАКРЫТА 2026-08-05 (same day, second session), commit
pending, Morpho-priority.** User flagged that Phase 5's whitelist rebuild was 100%
Aave-derived while **Morpho Blue is the priority protocol for prod launch** (Aave/
Compound are add-ons after Morpho validates) — this session closed that gap and found a
bigger one underneath it:
1. **`get_swap_path_info()` phantom-3000 bug** — §5.6's own text claimed a missing
   `UNISWAP_FEE_TIERS` entry "fails safe" (blocks the liquidation). Verified false: it
   silently falls back to a fictitious fee=3000 pool and returns a usable route — a real
   correctness bug, not just missing data, that also hits the Aave path (no gate there at
   all) even for assets already whitelisted (cbETH/cbBTC/ezETH/GHO/wrsETH/USDbC had zero
   fee-tier entries).
2. **Morpho collateral gap, closed via real census** — cross-referenced
   `le-base/research/data/morpho_base_census.json` (179 live markets, $2.62B debt) against
   the Aave-derived whitelist. 8 candidate assets >$1M debt_usd investigated individually
   (blue-api.morpho.org for real addresses, `cast` for symbol/decimals/Factory.getPool()
   across all fee tiers, dexpaprika for real liquidity depth) — only **USDe** ($245.7M,
   ~$1.0M liquidity), **cbXRP** ($35.7M, ~$41.3k, thin), **SOL** ($3.65M, ~$75.6k, thin)
   passed. Rejected with documented reasons: **mGLO** (RWA fund, zero Uniswap V3 pools
   anywhere), **USR** (real protocol, <$10 liquidity, market itself looks like stale bad
   debt), **cbADA**/**cbDOGE** (near-zero liquidity). **RSS** ($18.3M) turned out to be a
   second fake-oracle/wash-debt market matching **HERMES**'s pattern exactly — both
   rejected and documented so a future whitelist-expansion pass doesn't accidentally add
   them (real tell: `collateralAssetsUsd=null` while `borrowAssetsUsd` is huge, ~25
   near-identical markets with suspiciously round repeating debt figures per token).
3. **`has_swap_route()` (Morpho gate) hardened** — now requires a real
   `UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS` entry, not just whitelist membership.
4. **`UNISWAP_FEE_TIERS`/`MULTI_HOP_PATHS`/`TRIPLE_HOP_PATHS`/`BACKRUN_ALT_SELL_FEE`
   rebuilt from scratch** for the full existing whitelist (not just Morpho candidates) —
   same `Factory.getPool()` + dexpaprika method. `LBTC` deliberately has NO entry: pools
   exist on-chain but with ~zero real liquidity (real LBTC/cbBTC liquidity, $3.49M, is on
   Aerodrome, not an integrated venue) — meaning LBTC (already Aave-whitelisted since the
   first Phase 5 session) currently has no working Aave-path swap route either, same risk
   class as finding #1.
5. **`workers/dex_liquidity_worker.py`** — 3 hardcoded-Arbitrum-address blocks fixed
   (`_WETH_ADDR`, `_LST_WETH_PAIRS`, `_WBTC_ADDR`/`_TBTC_ADDR`) with real Base addresses +
   verified fee tiers; rETH pair dropped (no rETH reserve on Aave v3 Base at all).
   Deliberately NOT touched: `_CAMELOT_LST_POOLS`/`_CAMELOT_WETH_ADDR`/
   `_FLUID_RESOLVER_ADDR`/`_FLUID_LST_POOLS` in the same file — Camelot/Fluid aren't a
   "same DEX, different address" fix, they're a "does this even exist on Base" research
   question, correctly Phase 6 (§6.1) scope.

**Regression caught and self-corrected mid-session**: populating `MORPHO_COLLATERAL_WHITELIST`
with just the 3 new symbols broke 18 tests — that list is a REPLACING allowlist when
non-empty (`if wl: return coll_sym in wl`), not additive; it silently cut off every other
already-working Morpho collateral. Reverted to `[]` (empty = fall through to
`COLLATERAL_WHITELIST`, which already includes the 3 new assets). Worth remembering:
**check exactly how an "allowlist" config is consumed before populating it** — "explicit
allowlist" in a comment doesn't tell you replace-vs-extend semantics.

**Still open after this session** (see `docs/2026-08-04_ARBITRUM_DECOUPLING_AND_PATCH_PLAN.md`
§5.7 for full detail): Aave-path equivalent of the phantom-3000 gate (no fix — real gap,
affects LBTC today); the 8 Aave-only structures from the first Phase 5 session (confirmed
zero Morpho references, correctly deferred); Morpho collateral long-tail $100k-$1M
(unresearched); GHO/EURC-as-debt-target fee tiers (unverified, low census volume);
`is_primary` token0-order logic in `dex_liquidity_worker.py` (Base's address ordering for
weETH/tBTC flips vs Arbitrum's, not re-derived — left at the same conservative `False`).
Tests: 378 passed / 4 failed, same baseline throughout.

**Phase 6 research — all 3 branches ЗАКРЫТЫ 2026-08-11**, each its own doc (see
[[project-le-base-phase6-flashblocks-oev-research-2026-08-11]],
[[project-le-base-phase6-public-mempool-hypothesis-2026-08-11]],
[[project-le-base-phase6-dex-venue-research-2026-08-11]] for full detail): (a) no
Timeboost/Kairos equivalent exists on Base at all (single centralized sequencer under
Coinbase, no multi-builder/bundle API) — Flashblocks is a 200ms early-detection signal,
not an auction; (b) the original audit's "Base has a public mempool" premise was **wrong**
— OP Stack has no P2P tx gossip (Bedrock 2022 anti-MEV design), same private-mempool
situation as Arbitrum, so `svr_bundle_detector.py` needed only address fixes, not a
strategy redesign; (c) Aerodrome SlipStream (Uniswap V3 fork, not the base ve(3,3) AMM)
recommended as a second swap-venue — mandatory for LBTC (zero real Uniswap V3 liquidity
today), cheap to integrate (same calldata format as Uniswap V3).

**Phase 6 implementation, подсессия 1/2 (cleanup+simplify) — ЗАКРЫТА 2026-08-11.**
Full detail in the plan doc's new §6.3 (don't duplicate here, it's long) — this is the
compact pointer. Key facts worth remembering without re-reading the doc:
- **Kairos/Gattaca/Timeboost were already dead in this fork's default config** before
  this session touched anything (`PRE_EVENT_FIRE_FAST_LANE=False` since 2026-06-10 on
  Arbitrum, `EXECUTION_PATHS_SIMPLIFIED=True`) — the session mostly made the code honest
  about already-established behavior, not a risky live-path removal. The one exception:
  a multi-operator Kairos-fire block in `sniper_gates.py` was still reachable via the
  unrelated, live `path_w` (SVR apply-window fire) mechanism — that's the one real cut.
- Found and fixed 4 unrelated pre-existing bugs while in the same files (masked by silent
  `except Exception: pass`, none new): `analysis/svr_bundle_detector.py` had a hardcoded
  Aave Pool address that didn't match `config.AAVE_POOL_ADDRESS`; `attack_window_refresh_worker.py`'s
  RPC primary was `config.RPC_LAVA`, empty/unverified on Base, silently failing every
  cycle; `tg/bot.py`'s `/sequencer` command imported a module
  (`analysis/gas_auction_engine.py`) that doesn't exist anywhere in the repo; two
  `arbiscan.io` (Arbitrum explorer) links in `tg/bot.py`/`tg/notifier.py` should have been
  `basescan.org`. **Pattern worth remembering**: this fork has several `try/except:
  pass`-masked broken integrations inherited silently from the Arbitrum source — worth a
  dedicated sweep at some point rather than only finding them by accident while touching
  adjacent code.
- Tests: 377 passed / 4 failed (baseline 378/4 minus one intentionally-deleted test for
  retired Gattaca behavior) — same 4 pre-existing failures as every prior session
  (`test_morpho_discovery.py`×2, `test_sniper_gates.py::TestHappyPath`×2), zero new
  regressions. Needed a locally-running Postgres to get a real signal (was stopped at
  session start — `brew services start postgresql@17`; without it, 8 spurious
  connection-refused errors show up that have nothing to do with code changes).
**Ревью подсессии 1/2 — ЗАКРЫТО 2026-08-11 (отдельная сессия, тот же день).** Plan doc
§6.3-R. Основа коммита `3b5f07f0` подтвердилась, но **3 из 4 заявленных «попутных фиксов»
были неполными, и один пересчёт таймингов внёс регрессию** — все дочинены, тесты 377/4:
- **`_PRIMARY_URL` в `attack_window_refresh_worker.py`: мёртвый эндпоинт заменили на
  другой мёртвый.** `RPC_LAVA`(пустой)→`RPC_ANKR`, а `rpc.ankr.com/base` отвечает
  `-32000 Unauthorized: требуется API-ключ` — и три файла репозитория УЖЕ несли пометку
  «Ankr — API key disabled 2026-06-23». → `RPC_PUBLICNODE`. **Урок: перед выбором
  RPC-провайдера — (1) grep по репо на его имя, (2) живой curl.** «Provider vetted in
  Phase N» в доке значит «его имя видели в списке», а не «его проверили».
- **Блок-скейл таймингов применили не к той ручке.** `_SAME_ASSET_SEED_SEC` 1.5→12.0
  (×8 под Base) при `PREDICTIVE_ARM_IMMINENT_SEC=4.0` (wall-clock, не тронут) — сон
  луп'а стал длиннее окна взвода, и predictive-arm перестал срабатывать вообще.
  **Правило на будущее: каданс опроса (дешёвый in-memory скан = как быстро ЗАМЕЧАЕМ) и
  порог staleness (= сколько RPC жжём) — разные ручки; ×8 принадлежит порогу, не сну.**
  При правке любого из них проверять инвариант `_SAME_ASSET_SEED_SEC <
  PREDICTIVE_ARM_IMMINENT_SEC` (записан в `config.py`). Разбор ВСЕХ ~20 временных
  констант файла записан таблицей в сам файл — не переоткрывать.
- **`/sequencer` продолжал падать**: обернули второй импорт, а первый
  (`sequencer_queue_estimator.get_block_stats` — функции нет в 12-строчной заглушке)
  нет. Telegram polling глотал ImportError → пользователь не получал ничего.
- Пул broadcast-RPC оказался 4-провайдерным вместо заявленных 7 (llamaRPC отдаёт
  Cloudflare 521, Ankr 401). Состав НЕ трогали по решению пользователя — вместо этого
  заведена **Phase 6.5 «RPC-карта Base» (plan doc §6.4)**: много провайдеров, правильно
  распределённых по всем путям движка, по образцу `docs/RPC_MAP.md` из Arbitrum-сборки.
  Плюс там же — явное решение по утечке orderflow публичным RPC.
- **Мета-урок сессии**: «попутные фиксы», найденные в конце большой сессии, склонны быть
  недоделанными — их надо верифицировать выполнением (curl / вызов команды), а не
  чтением диффа. Все три дефекта прошли бы любое code-review и полный pytest.

- **Next up**: implementation подсессия 2/2 — Flashblocks WS client (new code, a
  detection-signal layer, deliberately kept out of this cleanup session to avoid mixing
  new untested protocol code with a broad deletion pass). Then Phase 6.5 (RPC-карта) и
  Phase 7 (contract: Aerodrome Solidity integration + `pay_kairos` ABI removal, gated on
  explicit gas-spend confirmation).

**Phase 6 подсессия 2/2 (preconf-фид) — ЗАКРЫТА 2026-08-11** →
[[project-le-base-phase6-preconf-feed-2026-08-11]]. **Phase 6.5 (RPC-карта Base) —
значительно продвинута 2026-08-11/12, не закрыта**: `docs/RPC_MAP_BASE.md` создан,
cold/protocol пулы 8→20, logs 5→14, broadcast 7→20 (4 волны переиспользованных v3-ключей
+ новые провайдеры), Alchemy заведён под 3 роли (RPC_RECEIPT/WS_ORACLE/
RPC_FLASHBLOCKS_PRECONF_WS). Полная история волн и находок — в `RPC_MAP_BASE.md` самом,
не дублировать здесь.

**RPC-покрытие: аудит по коду + фиксы, 2026-08-12 (отдельная сессия, тот же день).**
Пользователь попросил перепроверить фактическое покрытие RPC по всему коду (не по
документу) — Phase 6.5 переписала 4 главных пула, но **пропустила два самостоятельных,
более старых списка**, не проходящих через них: `workers/sniper_oracle.py
_ORACLE_LOGS_URL_POOL` (250ms hot-path oracle-confirmation — самый горячий путь в
системе) и `workers/position_breakdown_worker.py _WARM_POOL_URLS`/direct-fallback (HOT
position retry). Оба всё ещё несли дословный Arbitrum-снимок 2026-06-10 (мёртвый Nodereal
и нестабильный GetBlock в горячем пути, комментарии "Ankr disabled" хотя ключ реально
ожил через Phase 6.5). Оба пересобраны на живых Base-числах; попутно поправлены 7 файлов
с misleading-комментариями ("arb1"/"Alchemy" в настоящем времени про то, что давно
указывает на base.org/Lava). Тесты 400/4 (тот же baseline) до и после. Детали —
`docs/RPC_MAP_BASE.md` §1.8.

**Важное уточнение, стоит держать в памяти — us-east-1 тест ≠ RPC-latency тест.**
Пользователь ошибочно вспомнил, что реальный EC2-тест в us-east-1
([[project-base-sequencer-location]]) измерял latency до RPC-провайдеров и на основе
этого был выбран "горячий путь для нативного RPC". Проверено: тот тест измерял только
TCP RTT до 5 P2P bootnode-IP (порт 9222, block-gossip) — решал ГДЕ ставить сервер
(регион), не latency HTTP RPC-провайдеров. Вся latency-таблица в `RPC_MAP_BASE.md`
снята с dev-машины (сам документ это признаёт), включая тот факт, что `base.org`
(текущий priority[0] в cold-пуле/broadcast) на dev-машине НЕ самый быстрый (274ms
против 158-184ms у Lava/dRPC/Chainstack) — держится приоритетным за "без квоты +
freshness", не за raw latency. Ревалидация RPC-latency конкретно из us-east-1 всё ещё
не сделана — открытый пункт.

**Найдена, задокументирована, НЕ исправлена (архитектурный вопрос, нужно решение
пользователя):** throttle в каждом RPC-пуле (`rpc_cold_pool` ≤3 req/s, `rpc_protocol_pool`
≤3 req/s отдельно, `rpc_logs_pool` HIGH≤4+LOW≤2) ограничивает только своих вызывающих, не
суммарную нагрузку на конкретный upstream URL — несколько пулов одновременно держат
base.org/Lava приоритетными, и сами числа throttle — унаследованная с Arbitrum'овского
arb1 CDN эмпирика, под Base заново не откалибрована.
