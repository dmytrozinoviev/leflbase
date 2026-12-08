import sys
import threading
import time
from datetime import datetime, timedelta

try:                                  # LOG_ASYNC / CHECKSUM_CACHE читаются до config — .env тем же load_dotenv
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from core.logger import setup_logging
setup_logging()

# HL-CS (28.10): кэш to_checksum_address — ДО импорта web3 и воркеров (они связывают имя при импорте)
import os as _os
if _os.getenv("CHECKSUM_CACHE", "1").lower() in ("1", "true", "yes"):
    from core.fast_checksum import install as _install_checksum_cache
    _install_checksum_cache()

from web3 import Web3

from workers.price_worker import price_worker
from workers.hf_worker import hf_worker
from workers.decision_worker import decision_worker, hf_cross_worker
from workers.hf_batch_worker import hf_batch_worker
from workers.position_breakdown_worker import position_breakdown_worker
from workers.position_refresh_worker import position_refresh_worker
from workers.radar_worker import radar_worker
from workers.pressure_worker import pressure_worker
from workers.dex_liquidity_worker import dex_liquidity_worker
from workers.watchlist_watchdog import watchlist_watchdog
from workers.fragility_worker import fragility_worker
from workers.gmx_oracle_signal_worker import gmx_oracle_signal_worker
from workers.aave_utilization_monitor import aave_utilization_monitor
from workers.interest_accrual_scanner import interest_accrual_scanner
from workers.near_cascade_monitor import near_cascade_monitor
from workers.crash_promotion_worker import crash_promotion_worker
from workers.aave_state_worker import aave_state_worker
from analysis.liquidation_call_monitor import liquidation_analytics_worker
from workers.cex_price_worker import cex_price_worker
from workers.oracle_tx_worker import oracle_tx_worker
from workers.svr_apply_scheduler import svr_apply_scheduler
from workers.protocol_state_worker import protocol_state_worker
from workers.uniswap_ws_worker import uniswap_ws_worker
from workers.sniper_loop import sniper_loop
from workers.attack_window_refresh_worker import (
    attack_window_refresh_loop,
    same_asset_seed_loop,
    predictive_arm_loop,
    stale_hf_evict_loop,
)
from services.receipt_collector import receipt_collector_loop
from services.flashblocks_feed import flashblocks_feed_worker, flashblocks_ws_worker
from workers.moonwell_worker import moonwell_worker
from workers.svr_shot import transmit_warm_worker as _svr_transmit_warm_worker
from workers.vt2_transmit import worker as _vt2_worker
from workers.mw_vt import worker as _mw_vt_worker
from workers.mw_cash_vt import worker as _mw_cv_worker
from workers.v6_batch import lane_keeper as _v6_lane_keeper
from workers.morpho_gate import confirm_pool_watchdog as _confirm_pool_watchdog
from services.sniper_liveness import watchdog as _sniper_liveness_watchdog
from services.progress_watch import watchdog as _progress_watchdog
from services.flashblocks_feed import flashblocks_doorbell_worker as _flashblocks_doorbell_worker
from services.denim_feed import denim_feed_worker as _denim_feed_worker
from analysis.adaptive_trigger_buffer import adaptive_trigger_buffer_loop

from services.borrow_scanner import borrow_scanner
from services.aave_event_listener import aave_event_listener
from services.aave_state_listener import aave_state_listener
from services.bootstrap_borrowers import run_bootstrap
from services.cache_integrity_checker import cache_integrity_checker
import services.worker_health_monitor
from queues.positions_queue import add_addresses

import db.database as db
from config import RPC_WARM, RPC_COLD, PRIVATE_KEY, CONTRACT_ADDRESS, CHAINLINK_FEEDS, HF_WATCHLIST_THRESHOLD, is_stablecoin, CHAIN_ID
import config
from cache.price_cache import update_price, update_oracle_price, get_price
from cache.watchlist_cache import (
    add_position as wl_add,
    add_position_by_debt as wl_add_by_debt,
)
from cache.liquidation_index import add_position as idx_add
from cache.position_cache import Position
import services.fire_log as _fire_log
_fire_log.install()   # BR5: кольцо строк для logs/fires/ (FIRE_LOG_EXTRACT, дефолт off)


def validate_config():
    errors = []
    if not RPC_WARM:
        errors.append("RPC_WARM not set in .env")
    if not PRIVATE_KEY:
        errors.append("PRIVATE_KEY not set in .env")
    if not CONTRACT_ADDRESS:
        errors.append("CONTRACT_ADDRESS not set in .env")
    if errors:
        for err in errors:
            print(f"[CONFIG ERROR] {err}")
        sys.exit(1)


_CHAINLINK_LATEST_ABI = [{
    "inputs": [], "name": "latestRoundData",
    "outputs": [
        {"name": "roundId",         "type": "uint80"},
        {"name": "answer",          "type": "int256"},
        {"name": "startedAt",       "type": "uint256"},
        {"name": "updatedAt",       "type": "uint256"},
        {"name": "answeredInRound", "type": "uint80"},
    ],
    "stateMutability": "view", "type": "function",
}]

# le-base dry-run finding (2026-08-12): config.CHAINLINK_LATEST_ANSWER_ONLY feeds are Aave
# Price-Cap-Adapters that only implement the legacy AggregatorInterface — latestRoundData()
# reverts unconditionally on them. See config.py comment next to that set for the on-chain
# verification (eth_getCode selector scan).
_CHAINLINK_ANSWER_ONLY_ABI = [
    {"inputs": [], "name": "latestAnswer",
     "outputs": [{"name": "", "type": "int256"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals",
     "outputs": [{"name": "", "type": "uint8"}],
     "stateMutability": "view", "type": "function"},
]

# le-base (2026-08-12): DEX-spot pool read — see config.DEX_SPOT_PRICE_FEEDS.
# Только liquidity(): slot0 читается сырым вызовом (workers.price_worker._slot0_sqrt_price_x96),
# потому что у Uniswap V3 он возвращает 7 значений, а у Aerodrome SlipStream — 6.
_UNIV3_SLOT0_ABI = [
    {"inputs": [], "name": "liquidity", "outputs": [{"name": "", "type": "uint128"}],
     "stateMutability": "view", "type": "function"},
]


class _BootstrapRPC:
    """Ротация эндпоинтов для стартового бутстрапа цен (P2, разбор пролива 2026-08-28).

    `bootstrap_prices` получал ОДИН `w3`, собранный из `RPC_COLD` (= mainnet.base.org), и
    делал по нему 22 последовательных вызова. base.org отвечает 429 уже на второй-третий —
    в логе старта это буквально 13 строк `bootstrap_prices … 429` подряд и итог
    «prices bootstrapped: 7/16». Половина периметра стартовала без цены и ждала первого
    цикла поллера; на волатильном открытии это окно, в котором safety floor рубит всё
    подряд по `price_unseeded`.

    Тот же список, что у ценового поллера (`workers.price_worker._http_poll_urls`), с
    переданным `w3` первым кандидатом. При 429/ошибке — следующий эндпоинт, символ
    перечитывается, а не теряется."""

    def __init__(self, w3: Web3):
        self._first = w3
        try:
            from workers.price_worker import _http_poll_urls
            self._urls = _http_poll_urls()
        except Exception:
            self._urls = []
        self._idx = -1                 # -1 = используем переданный w3
        self._cache: dict[int, Web3] = {}

    @property
    def w3(self) -> Web3:
        if self._idx < 0 or not self._urls:
            return self._first
        i = self._idx % len(self._urls)
        if i not in self._cache:
            self._cache[i] = Web3(Web3.HTTPProvider(self._urls[i],
                                                    request_kwargs={"timeout": 10}))
        return self._cache[i]

    @property
    def attempts(self) -> int:
        return 1 + len(self._urls)

    def rotate(self) -> bool:
        """Следующий эндпоинт (по кругу). False — кандидатов нет вообще.

        Индекс НЕ сбрасывается между символами намеренно: если base.org уже 429-ит, следующий
        символ должен начинать с того эндпоинта, который только что ответил, а не снова
        стучаться в отказавший. Число попыток на один символ ограничено `attempts`."""
        if not self._urls:
            return False
        self._idx = 0 if self._idx < 0 else (self._idx + 1) % len(self._urls)
        return True

    def call(self, fn, label: str):
        """fn(w3) с ротацией по ошибке. Возвращает (value, error)."""
        last = None
        for _ in range(self.attempts):
            try:
                return fn(self.w3), None
            except Exception as e:
                last = e
                if not self.rotate():
                    break
        print(f"[MAIN] bootstrap_prices {label} error: {last}")
        return None, last


def bootstrap_prices(w3: Web3):
    from config import CHAINLINK_LATEST_ANSWER_ONLY

    rpc = _BootstrapRPC(w3)
    loaded = 0
    ratio_feed_assets = {
        "wstETH_ETH": "wstETH",
        "rETH_ETH":   "rETH",
        "weETH_ETH":  "weETH",
    }
    ratio_by_asset: dict[str, float] = {}

    for symbol, addr in CHAINLINK_FEEDS.items():
        cs = Web3.to_checksum_address(addr)
        if symbol in CHAINLINK_LATEST_ANSWER_ONLY:
            def _answer_only(_w3, _cs=cs):
                c = _w3.eth.contract(address=_cs, abi=_CHAINLINK_ANSWER_ONLY_ABI)
                return c.functions.latestAnswer().call(), c.functions.decimals().call()
            res, err = rpc.call(_answer_only, symbol)
            if err is not None or not res:
                continue
            answer, decimals = res
            price = answer / (10 ** decimals)
            if price > 0:
                update_price(symbol, price)
                update_oracle_price(symbol, price)
                loaded += 1
            continue

        def _round_data(_w3, _cs=cs):
            return _w3.eth.contract(
                address=_cs, abi=_CHAINLINK_LATEST_ABI).functions.latestRoundData().call()
        data, err = rpc.call(_round_data, symbol)
        if err is not None or not data:
            continue
        if symbol in ratio_feed_assets:
            ratio_by_asset[ratio_feed_assets[symbol]] = data[1] / 1e18
            continue
        price = data[1] / config.chainlink_scale(symbol)   # BR6: ZEC/USD — 18 знаков
        if price > 0:
            update_price(symbol, price)
            update_oracle_price(symbol, price)
            loaded += 1

    from cache.price_cache import get_price as _get_price
    weth_usd = _get_price("WETH") or 0.0
    if weth_usd > 0:
        for asset, ratio in ratio_by_asset.items():
            if ratio <= 0:
                continue
            asset_usd = ratio * weth_usd
            update_price(asset, asset_usd)
            update_oracle_price(asset, asset_usd)
            print(f"[MAIN] {asset}/USD bootstrapped: {ratio:.6f} × ${weth_usd:,.2f} = ${asset_usd:,.2f}")
            loaded += 1

    # le-base (2026-08-12): USDe/cbXRP/SOL have no CHAINLINK_FEEDS entry (Morpho-only
    # collateral, not Aave reserves) — seed them here too so a one-shot bootstrap (this
    # demo/startup call) doesn't depend on workers.price_worker's background thread having
    # run yet. Same math as workers.price_worker._dex_spot_price_worker (see config.py
    # DEX_SPOT_PRICE_FEEDS comment for the pool addresses / risk tradeoff).
    #
    # P2 (2026-08-21): математика и чтение slot0 больше НЕ дублируются здесь — вызываем те же
    # функции, что и воркер. Дубликат уже разъехался дважды за один день: (1) он не знал про
    # `quote_symbol` и посчитал бы цену cbADA в единицах cbBTC, записав её как USD (в 76 000
    # раз мимо); (2) он декодировал slot0 по ABI Uniswap V3 (7 значений), а у Aerodrome
    # SlipStream их 6 — на cbADA/cbDOGE это гарантированное исключение на каждом старте.
    from config import DEX_SPOT_PRICE_FEEDS
    from workers.price_worker import (_dex_spot_price_usd as _spot_usd,
                                      _slot0_sqrt_price_x96 as _spot_sqrt)
    dex_loaded = 0
    for symbol, cfg in DEX_SPOT_PRICE_FEEDS.items():
        def _spot(_w3, _cfg=cfg):
            c = _w3.eth.contract(address=Web3.to_checksum_address(_cfg["pool"]),
                                 abi=_UNIV3_SLOT0_ABI)
            if c.functions.liquidity().call() <= 0:
                return 0.0
            return _spot_usd(_spot_sqrt(_w3, _cfg["pool"]), _cfg["asset_is_token0"],
                             _cfg["asset_decimals"], _cfg["quote_decimals"],
                             _cfg.get("quote_symbol", "USDC"))
        price, err = rpc.call(_spot, f"dex_spot {symbol}")
        if err is not None or not price or price <= 0:
            continue
        update_price(symbol, price)
        update_oracle_price(symbol, price)
        dex_loaded += 1

    print(f"[MAIN] prices bootstrapped: {loaded}/{len(CHAINLINK_FEEDS)} Chainlink feeds + {dex_loaded}/{len(DEX_SPOT_PRICE_FEEDS)} DEX-spot loaded")


def bootstrap_watchlist_cache():
    _WIDE_HF = 1.50
    rows = db.get_near_liquidation_positions(hf_threshold=_WIDE_HF, hours=168)

    if not rows:
        print("[MAIN] warm start: no recent near-liquidation positions in DB")
        return

    stale_count = 0
    skipped_hf = 0
    seen = set()
    added = 0
    for row in rows:
        if row["borrower"] in seen:
            continue
        seen.add(row["borrower"])

        liq_price = row["liq_price"] or 0.0

        if liq_price > 0:
            spot = get_price(row["collateral_symbol"])
            if not spot:
                liq_price = 0.0
                stale_count += 1
            elif liq_price > spot * 3.0:
                liq_price = 0.0
                stale_count += 1
            elif liq_price > spot:
                liq_price = 0.0
                stale_count += 1
            else:
                current_hf = spot / liq_price
                if current_hf >= HF_WATCHLIST_THRESHOLD:
                    skipped_hf += 1
                    continue

        position = Position(
            collateral_amount=row["collateral_tokens"],
            debt_amount=row["debt_usd"],
            liq_price=liq_price,
            collateral_asset=row["collateral_asset"],
            collateral_symbol=row["collateral_symbol"],
            debt_asset=row["debt_asset"],
            debt_symbol=row["debt_symbol"],
            liq_bonus=row["liq_bonus"],
        )
        # BUG-7 fix: restore debt_liq_price from DB so debt-side positions are immediately
        # tradeable without waiting 30-90s for breakdown to re-run.
        position.debt_liq_price = float(row.get("debt_liq_price") or 0.0)
        # Stamp timestamps for all positions (including liq_price=0 ones).
        # liq_price=0 positions: keep _now_boot so attack_refresh zombie-eviction
        # (safe_age(0.0)=inf > 86400s) doesn't remove them on first sweep.
        # liq_price>0 from DB: mark BOTH timestamps stale so Gate 9 blocks fire
        # AND hf_worker's stable-debt touch (checks breakdown_at < 300s) can't
        # override the stale marker before attack_refresh does a real RPC refresh.
        # Root cause of not_liquidatable reverts on warm start (2026-06-10):
        # updated_at was stale but breakdown_at was fresh → stable-debt touch
        # ran on first hf_worker tick → updated_at = now → Gate 9 passed → revert.
        _now_boot = time.time()
        _LIQ_STALE_S = 121.0   # just past LIQ_PRICE_MAX_AGE_SEC=120s
        _BD_STALE_S  = 301.0   # just past STABLE_DEBT_TOUCH_MAX_AGE_SEC=300s
        position.liq_price_updated_at = (
            _now_boot - _LIQ_STALE_S if liq_price > 0 else _now_boot
        )
        position.liq_price_breakdown_at = (
            _now_boot - _BD_STALE_S if liq_price > 0 else _now_boot
        )
        wl_add(row["collateral_symbol"], row["borrower"], position)
        idx_add(row["collateral_symbol"], row["borrower"], position)
        if row.get("debt_symbol") and not is_stablecoin(row["debt_symbol"]):
            from analysis.debt_side_utils import is_correlated_debt_pair as _is_corr
            if _is_corr(row["collateral_symbol"], row["debt_symbol"]):
                added += 1
                continue
            wl_add_by_debt(row["debt_symbol"], row["borrower"], position)
        added += 1

    msg = (
        f"[MAIN] warm start: {added} positions restored into watchlist_cache "
        f"(current HF < {HF_WATCHLIST_THRESHOLD:.2f}, DB scan up to {_WIDE_HF:.2f}, last 168h)"
    )
    if stale_count:
        msg += f" | {stale_count} stale liq_prices zeroed (>3× spot — will refresh)"
    if skipped_hf:
        msg += f" | {skipped_hf} skipped (DB HF elevated but current HF ≥ threshold)"
    print(msg)


def bootstrap_proximity_scan():
    from cache.watchlist_cache import snapshot as _wl_snap
    from queues.positions_queue import PRIORITY_HOT as _HOT

    already_watched = {
        borrower
        for positions in _wl_snap().values()
        for borrower in positions
    }

    rows = db.get_near_liquidation_positions(hf_threshold=HF_WATCHLIST_THRESHOLD, hours=720)
    if not rows:
        return

    added = 0
    queued = []
    seen = set()

    for row in rows:
        borrower = row["borrower"]
        if borrower in already_watched or borrower in seen:
            continue
        seen.add(borrower)

        liq_price = row.get("liq_price") or 0.0
        if liq_price <= 0:
            continue

        spot = get_price(row["collateral_symbol"])
        if not spot or spot <= 0:
            continue

        hf_estimate = spot / liq_price
        if hf_estimate >= 1.10:
            continue

        if liq_price > spot:
            liq_price = 0.0

        position = Position(
            collateral_amount=row["collateral_tokens"],
            debt_amount=row["debt_usd"],
            liq_price=liq_price,
            collateral_asset=row["collateral_asset"],
            collateral_symbol=row["collateral_symbol"],
            debt_asset=row["debt_asset"],
            debt_symbol=row["debt_symbol"],
            liq_bonus=row["liq_bonus"],
        )
        if liq_price > 0:
            _now_boot2 = time.time()
            position.liq_price_updated_at  = _now_boot2 - 121.0  # stale Gate 9
            position.liq_price_breakdown_at = _now_boot2 - 301.0  # stale stable-debt touch
        wl_add(row["collateral_symbol"], borrower, position)
        idx_add(row["collateral_symbol"], borrower, position)
        if row.get("debt_symbol") and not is_stablecoin(row["debt_symbol"]):
            from analysis.debt_side_utils import is_correlated_debt_pair as _is_corr
            if _is_corr(row["collateral_symbol"], row["debt_symbol"]):
                queued.append(borrower)
                added += 1
                continue
            wl_add_by_debt(row["debt_symbol"], borrower, position)

        queued.append(borrower)
        added += 1

    if added:
        add_addresses(queued, priority=_HOT)
        print(
            f"[MAIN] proximity scan: {added} stale near-liq positions added "
            f"(liq_price within 10% of spot, age 7-30d) → HOT queue"
        )
    else:
        print("[MAIN] proximity scan: no additional stale near-liq positions")


def bootstrap_debt_side_watchlist():
    from config import STABLECOINS, HF_DEBT_WATCHLIST_THRESHOLD
    from queues.positions_queue import PRIORITY_HOT as _HOT

    candidates = db.get_debt_side_candidates(
        stablecoin_symbols=list(STABLECOINS),
        hf_threshold=HF_DEBT_WATCHLIST_THRESHOLD,
    )

    if not candidates:
        print("[MAIN] bootstrap: no debt-side candidates in DB (non-stablecoin debt, HF < 1.30)")
        return

    add_addresses(candidates, priority=_HOT)
    print(
        f"[MAIN] bootstrap: queued {len(candidates)} debt-side candidates "
        f"(non-stablecoin debt, HF < {HF_DEBT_WATCHLIST_THRESHOLD:.2f}, last 7d)"
    )


def bootstrap_watchlist():
    from cache.watchlist_cache import snapshot as _wl_snap
    from queues.positions_queue import PRIORITY_HOT as _HOT

    # FIX-3.2 (аудит пролива 06-05, Фаза 3): рестарт в каскад оставлял бота с холодным
    # watchlist — borrowers уходили в breakdown в случайном set-порядке, HF<1.05 могли
    # оказаться в хвосте очереди (рестарт 05:21 + волны in_db_not_watchlisted 45–126/час).
    # Теперь: сортировка по HF-оценке ASC (spot / liq_price из warm-start снапшота) —
    # внутри HOT positions_queue FIFO сохраняет порядок, критичные прогреваются первыми.
    _BOOT_PRIORITY_HF = 1.05
    hf_est: dict[str, float] = {}
    for asset, positions in _wl_snap().items():
        spot = get_price(asset) or 0.0
        for borrower, pos in positions.items():
            try:
                liq = getattr(pos, "liq_price", 0.0) or 0.0
                est = spot / liq if (spot > 0 and liq > 0) else 2.0
            except Exception:
                est = 2.0
            prev = hf_est.get(borrower)
            if prev is None or est < prev:
                hf_est[borrower] = est

    wl_borrowers = sorted(hf_est, key=lambda b: hf_est[b])
    if wl_borrowers:
        n_crit = sum(1 for b in wl_borrowers if hf_est[b] < _BOOT_PRIORITY_HF)
        add_addresses(wl_borrowers, priority=_HOT)
        print(
            f"[MAIN] bootstrap: queued {len(wl_borrowers)} watchlist borrowers "
            f"(HOT, HF-sorted — {n_crit} critical HF<{_BOOT_PRIORITY_HF} first, force re-validate)"
        )

    # FIX-3.2: DB-прямой добор — borrowers с last_hf<1.05, не попавшие в warm-start
    # watchlist (positions-строка старше 168h-окна / liq_price отброшен как stale).
    # Через borrowers_queue HOT → hf_batch верифицирует on-chain HF и промоутит.
    try:
        from queues.borrowers_queue import add_borrowers as _bq_add, PRIORITY_HOT as _BQ_HOT
        db_crit = db.get_accrual_scan_candidates(0.0, _BOOT_PRIORITY_HF, min_debt_usd=0.0, limit=500)
        db_crit = [b for b in db_crit if b not in hf_est]
        if db_crit:
            _bq_add(db_crit, priority=_BQ_HOT)
            print(
                f"[MAIN] bootstrap: {len(db_crit)} DB borrowers last_hf<{_BOOT_PRIORITY_HF} "
                f"missing from watchlist → hf_batch HOT"
            )
    except Exception as e:
        print(f"[MAIN] bootstrap critical DB sweep error: {e}")

    borrowers = db.get_active_borrowers()
    if borrowers:
        print(f"[MAIN] bootstrap: {len(borrowers)} active borrowers in DB — cold scan deferred to refresh_worker (7200s)")


def _daily_report_loop():
    from tg import notifier
    while True:
        try:
            now      = datetime.now()
            midnight = (now + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            time.sleep((midnight - now).total_seconds())
            db.purge_old_telemetry(days=7)
            stats     = db.get_execution_stats(hours=24)
            opp_count = db.count_opportunities(hours=24)
            notifier.notify_daily_report({
                "detected":     opp_count,
                "executed":     stats.get("total_success") or 0,
                "avg_profit":   stats.get("avg_profit") or 0,
                "total_profit": (stats.get("total_success") or 0) * (stats.get("avg_profit") or 0),
                "reverts":      stats.get("total_reverts") or 0,
            })
        except Exception as e:
            print(f"[DAILY REPORT] error: {e}")


def _log_startup_contract():
    from config import (
        PAPER_MODE, PAPER_MODE_EXPLICIT, CONTRACT_ADDRESS,
        RPC_WARM, RPC_EXEC_PRIMARY,
        RPC_NATIVE, RPC_COLD_BACKUP, WSS_EXEC,
        RPC_SEQUENCER_DIRECT, BROADCAST_SEQUENCER_DIRECT,
        HF_ATTACK_THRESHOLD, HF_EXECUTION_THRESHOLD, DEEP_ATTACK_HF_THRESHOLD,
        MIN_PROFIT_USD, MIN_DEBT_USD, MAX_DEBT_USD, MIN_PGR,
        GAS_MULTIPLIER_ATTACK, SNIPER_POLL_MS, SNIPER_ENABLED,
    )

    mode = "PAPER" if PAPER_MODE else "LIVE"
    print("")
    print("=" * 68)
    print(f"  RADAR LIQUIDATION ENGINE V3 — STARTUP CONTRACT")
    print("=" * 68)

    if not PAPER_MODE_EXPLICIT:
        print(f"  MODE: {mode}  ⚠ WARNING: PAPER_MODE not set in .env (implicit default)")
    else:
        print(f"  MODE: {mode}  (explicit)")

    print(f"  CONTRACT: {CONTRACT_ADDRESS or '(not set)'}")

    def _tag(url: str) -> str:
        if not url:
            return "—"
        u = url.lower()
        if "alchemy" in u:              return "Alchemy"
        if "mainnet.base.org" in u:     return "Base Native"
        if "llamarpc" in u:             return "llamaRPC"
        if "rpc.ankr.com" in u:         return "Ankr"
        if "drpc.org" in u:             return "dRPC"
        if "publicnode" in u:           return "publicnode"
        if "1rpc.io" in u:              return "1RPC"
        return url[:40]

    print("  ── Provider Roles ──")
    print(f"    warm / fallback:        {_tag(RPC_WARM)}")
    print(f"    exec_primary:           {_tag(RPC_EXEC_PRIMARY)}")
    print(f"    native (base.org):      {_tag(RPC_NATIVE)}")
    print(f"    sequencer_direct (B2):  "
          f"{(RPC_SEQUENCER_DIRECT or '—') if BROADCAST_SEQUENCER_DIRECT else 'off'}")
    import config as _cfg_v5
    print(f"    morpho_pos_pack (B7a):  "
          + (f"on/{_cfg_v5.MORPHO_POS_PACK_CALLS} per aggregate3" if _cfg_v5.MORPHO_POS_PACK
             else "off (per-market batches of 50)")
          + f", admission={_cfg_v5.MORPHO_ADMISSION_BATCH}/loop, refresh_cap={_cfg_v5.MORPHO_REFRESH_CAP}")
    print(f"    morpho_v5 (B5b):        "
          + (f"{_cfg_v5.MORPHO_V5_CONTRACT_ADDRESS} (legs by live pool state)"
             if _cfg_v5.morpho_v5_active()
             else f"off (flag={int(bool(_cfg_v5.MORPHO_V5_ENABLED))}, "
                  f"addr={'set' if _cfg_v5.MORPHO_V5_CONTRACT_ADDRESS else '—'})"))
    print(f"    svr_shot (B4a/B4b):     "
          f"shadow={int(bool(_cfg_v5.SVR_SHOT_SHADOW))} "
          + (f"live=on send@ts(N*){_cfg_v5.SVR_SHOT_SEND_OFFSET_SEC:+.2f}s "
             f"top={_cfg_v5.SVR_SHOT_LIVE_MAX}"
             if _cfg_v5.SVR_SHOT_LIVE and _cfg_v5.morpho_v5_active()
             else f"live=off (flag={int(bool(_cfg_v5.SVR_SHOT_LIVE))}, "
                  f"v5={'on' if _cfg_v5.morpho_v5_active() else 'off'})")
          + f" on_unlock={int(bool(_cfg_v5.SVR_SHOT_ON_UNLOCK))}"
            f" (tip≥{_cfg_v5.SVR_UNLOCK_TIP_MIN_GWEI}gwei≤{_cfg_v5.SVR_UNLOCK_TIP_MAX_PCT:.0%})"
          + f" transmit={int(bool(_cfg_v5.SVR_TRANSMIT_SHOT))}"
            f" ({','.join(sorted(_cfg_v5.SVR_TRANSMIT_ASSETS))} warm<{_cfg_v5.SVR_TRANSMIT_WARM_HF})")
    print(f"    wss_exec:               {_tag(WSS_EXEC)}")
    print(f"    cold_backup (analytics):{_tag(RPC_COLD_BACKUP)}")

    import config as _cfg
    paths = ["pipeline", "sniper_loop"]
    if SNIPER_ENABLED:
        paths.append("sniper_auto")
    if getattr(_cfg, "PRE_EVENT_FAST_LANE_ENABLED", True):
        paths.append("pre_event_fast_lane")
    print(f"  ── Enabled Paths: {', '.join(paths)} ──")
    print(f"    FAST_LANE_ENABLED:            {getattr(_cfg, 'FAST_LANE_ENABLED', False)}")
    print(f"    PRE_EVENT_FAST_LANE_ENABLED:  {getattr(_cfg, 'PRE_EVENT_FAST_LANE_ENABLED', True)}")
    print(f"    EXECUTION_PATHS_SIMPLIFIED:   {getattr(_cfg, 'EXECUTION_PATHS_SIMPLIFIED', False)}")

    print("  ── Thresholds ──")
    print(f"    HF_ATTACK:       {HF_ATTACK_THRESHOLD}")
    print(f"    HF_EXECUTION:    {HF_EXECUTION_THRESHOLD}")
    print(f"    DEEP_ATTACK_HF:  {DEEP_ATTACK_HF_THRESHOLD}")
    print(f"    MIN_PROFIT_USD:  ${MIN_PROFIT_USD}")
    print(f"    MIN_DEBT_USD:    ${MIN_DEBT_USD}")
    print(f"    MAX_DEBT_USD:    ${MAX_DEBT_USD:,}")
    print(f"    MIN_PGR:         {MIN_PGR}")
    print(f"    GAS_MULT_ATTACK: {GAS_MULTIPLIER_ATTACK}x")
    print(f"    SNIPER_POLL:     {SNIPER_POLL_MS}ms")

    print("=" * 68)
    print("")


# ── Реестр воркеров супервизора ───────────────────────────────────────────────────
# МОДУЛЬНЫЙ, а не локальный внутри start_workers: часть пайплайна (Compound, Morpho)
# стартует позже, из __main__, и до readiness-фикса №3 (2026-08-14) эти треды физически
# не могли попасть в супервизор — он перебирал локальный словарь функции, закрытый на
# момент её возврата. Регистрация здесь = один общий вход для обоих мест старта.
_WORKER_THREADS: dict[str, threading.Thread] = {}
_WORKER_SPECS: dict[str, tuple] = {}

# FIX-SUPERVISE-ALL (2026-07-04): breakdown×4 + near_cascade умерли ~00:00 UTC
# 2026-07-04 (общий сбой DB-писателей во время deep-scan burst'а) и 15+ часов
# никто не заметил: debt_liq_price заморожен → промах 0x2C48A579 (конкурент
# забрал $53) + фантомные CROSS_UP_DEBT весь день. Whitelist покрывал только
# 7 второстепенных воркеров — все perpetual-воркеры пайплайна теперь под
# супервизором. hf_batch намеренно НЕ включён (завершается после bootstrap).
_SUPERVISED = {
    "dex_liquidity", "util_monitor", "event_listener", "aave_state_listener",
    "hf_cross", "liq_analytics", "sniper_receipt",
    "breakdown", "breakdown2", "breakdown3", "breakdown4",
    "near_cascade", "refresh", "attack_refresh",
    "hf", "decision", "sniper_loop", "oracle_tx", "flashblocks_feed",
    # fragility активирует каскадный режим (в kill switch порог ревертов умножается
    # на MAX_CONSECUTIVE_REVERTS_CASCADE_MULTIPLIER): его тихая смерть = пауза бота
    # посреди пролива. Под супервизор (2026-07-04).
    "fragility",
}


def start_worker(name: str, target, args: tuple = (), *, supervise: bool = False) -> threading.Thread:
    """Стартовать воркер и зарегистрировать его в реестре супервизора.

    `supervise=False` — для воркеров, которые ЗАКОНЧИВАЮТСЯ штатно (один проход
    backfill'а, no-op при выключенном флаге): респавн такого = бесконечный цикл
    «умер → поднят → сразу вышел» с алертом каждые 30s."""
    t = threading.Thread(target=target, args=args, daemon=True, name=name)
    t.start()
    _WORKER_THREADS[name] = t
    _WORKER_SPECS[name] = (target, args)
    if supervise:
        _SUPERVISED.add(name)
    return t


_SUPERVISOR_POLL_SEC = 30


def _supervise_once() -> list[str]:
    """Один проход супервизора: поднять мёртвые supervised-воркеры. Возвращает поднятых.

    Вынесен из замыкания _worker_supervisor, чтобы проход можно было выполнить в тесте
    (раньше вся логика жила внутри бесконечного цикла внутри start_workers)."""
    from core.kill_switch import KILL_EVENT as _KILL
    respawned: list[str] = []
    for _name in list(_SUPERVISED):
        if _name not in _WORKER_SPECS:
            continue
        _target, _args = _WORKER_SPECS[_name]
        _t = _WORKER_THREADS.get(_name)
        if _t is not None and _t.is_alive():
            continue
        if _KILL.is_set():
            break
        print(f"[SUPERVISOR] CRITICAL: worker '{_name}' dead — respawning")
        try:
            from tg import notifier as _tg_sup
            _tg_sup.send_direct(
                f"🚨 <b>WORKER DEAD</b> — <code>{_name}</code> terminated, respawning"
            )
        except Exception:
            pass
        try:
            _nt = threading.Thread(target=_target, args=_args, daemon=True, name=_name)
            _nt.start()
            _WORKER_THREADS[_name] = _nt
            respawned.append(_name)
            print(f"[SUPERVISOR] worker '{_name}' respawned")
        except Exception as _se:
            print(f"[SUPERVISOR] respawn '{_name}' failed: {_se}")
    return respawned


def _worker_supervisor() -> None:
    from core.kill_switch import KILL_EVENT as _KILL
    while not _KILL.wait(timeout=_SUPERVISOR_POLL_SEC):
        if _KILL.is_set():
            break
        _supervise_once()


def start_workers(w3: Web3):

    import config as _cfg_aave_gate2
    AAVE_ENABLED = "aave" in getattr(_cfg_aave_gate2, "SUPPORTED_PROTOCOLS", ["aave"])

    workers = [
        # ── WARM: Price feeds (shared across all protocols) ────────────────
        ("price",            price_worker,                  ()),
        ("cex_price",        cex_price_worker,              ()),
        ("oracle_tx",        oracle_tx_worker,              ()),
        ("svr_apply",        svr_apply_scheduler,           ()),
        # ── HOT: Gate chain + fire (shared — dispatches per-protocol via adapters) ──
        ("sniper_loop",      sniper_loop,                   ()),
        ("sniper_receipt",   receipt_collector_loop,        ()),
        # ── WARM: DEX / liquidity monitoring (shared) ───────────────────────
        ("dex_liquidity",    dex_liquidity_worker,          ()),
        ("uniswap_ws",       uniswap_ws_worker,             ()),
        # ── MISC (shared) ────────────────────────────────────────────────────
        ("radar",            radar_worker,                  ()),
        ("pressure",         pressure_worker,               ()),
        ("adaptive_trigger", adaptive_trigger_buffer_loop,  ()),
        # ── Flashblocks preconf feed (Base, shared) ─────────────────────────
        # Replaces the dual Arbitrum sequencer-feed connections. Single worker:
        # redundancy there came from a WSS stream that dropped every 22-60s, while
        # this is stateless HTTP polling — a failed poll is retried 200ms later,
        # there is no connection to keep alive.
        ("flashblocks_feed", flashblocks_feed_worker,       ()),
        # Optional push-based complement (Phase 6.5, 2026-08-11) — no-op unless
        # RPC_FLASHBLOCKS_PRECONF_WS (paid Alchemy key, .env only) is set; see
        # services/flashblocks_feed.py module header for why it's own-tx-only.
        ("flashblocks_ws",   flashblocks_ws_worker,         ()),
        # FD (15.10): звонок официального потока флешблоков — будит опрос pending на transmit/разлоке
        ("flashblocks_doorbell", _flashblocks_doorbell_worker, ()),
        # С4a (31.10): Denim 05.11 — поток logs/newHeads; до метки блока в тени (DENIM_MODE=old — не стартует)
        ("denim_feed",       _denim_feed_worker,            ()),
        # BR20b: прогрев состояний для выстрела по transmit фида без SVR (спит при флаге 0)
        ("svr_transmit_warm", _svr_transmit_warm_worker,    ()),
        # VT2 (05.11): стоящая validity tx пути 2 — пачка V6 в блоке transmit (спит при VT2_ENABLED=0)
        ("vt2_transmit",     _vt2_worker,                   ()),
        # MVT (06.11): Moonwell путь 2 — цепочка условных liquidatePaid за transmit (спит при MW_VT_ENABLED=0)
        ("mw_vt",            _mw_vt_worker,                 ()),
        # MCV (17.11): Moonwell — стоящие validity tx на пополнение сухого рынка залога (спит при MW_CV_ENABLED=0)
        ("mw_cv",            _mw_cv_worker,                 ()),
        # VTE (06.11): полосы V6/VT6 — регистрация на старте, балансы и hotVars Dual в фоне (горячий путь без RPC)
        ("v6_lanes",         _v6_lane_keeper,               ()),
        # DL (15.10): сторож пулов confirm — заклинивший пул = слепой снайпер при живом процессе
        ("confirm_watchdog", _confirm_pool_watchdog,        ()),
        # LV (15.10): сторож живости снайпера — вход в гейт висит / пробуждение без прохода отбора
        ("sniper_liveness",  _sniper_liveness_watchdog,     ()),
        # PW (19.10): сторож продвижения — discovery/оракулы/attack/флешблоки/Moonwell стоят → TG
        ("progress_watch",   _progress_watchdog,            ()),
    ]

    # MW-L is opt-in. With the default off it creates no Moonwell thread or RPC work.
    if config.moonwell_mode() != "off":
        workers.append(("moonwell", moonwell_worker, ()))

    if AAVE_ENABLED:
        workers += [
            # ── WARM: HF computation (legacy Aave-only pipeline — watchlist_cache) ──
            ("hf",               hf_worker,                     ()),
            ("hf_cross",         hf_cross_worker,               ()),
            ("decision",         decision_worker,               ()),
            # ── COLD: Borrower discovery + breakdown (Aave-only) ────────────────
            ("scanner",          borrow_scanner,                (w3,)),
            ("hf_batch",         hf_batch_worker,               ()),
            ("breakdown",        position_breakdown_worker,     ()),
            ("breakdown2",       position_breakdown_worker,     ()),
            ("breakdown3",       position_breakdown_worker,     ()),
            ("breakdown4",       position_breakdown_worker,     ()),
            ("refresh",          position_refresh_worker,       ()),
            ("attack_refresh",   attack_window_refresh_loop,    ()),
            ("same_asset_seed",  same_asset_seed_loop,          ()),
            ("predictive_arm",   predictive_arm_loop,           ()),
            ("stale_hf_evict",   stale_hf_evict_loop,           ()),
            # ── COLD: Watchlist maintenance (Aave-only) ─────────────────────────
            ("interest_accrual", interest_accrual_scanner,      ()),
            ("near_cascade",     near_cascade_monitor,          ()),
            ("crash_promotion",  crash_promotion_worker,        ()),
            ("watchdog",         watchlist_watchdog,            ()),
            ("event_listener",   aave_event_listener,           ()),
            ("aave_state_listener", aave_state_listener,        ()),
            ("aave_state_worker",   aave_state_worker,          ()),
            ("util_monitor",     aave_utilization_monitor,      ()),
            # ── WARM: Market signals (Aave-only — read watchlist_cache) ─────────
            ("fragility",        fragility_worker,              ()),
            ("gmx_signal",       gmx_oracle_signal_worker,      ()),
            ("protocol_state",   protocol_state_worker,         ()),
            ("liq_analytics",    liquidation_analytics_worker,  ()),
        ]
    else:
        print("[MAIN] AAVE disabled (SUPPORTED_PROTOCOLS) — skipping 24 Aave-only workers "
              "(hf/decision/breakdown×4/scanner/event listeners/watchdog/etc, RPC pool + CPU savings)")

    for name, target, args in workers:
        start_worker(name, target, args, supervise=(name == "moonwell"))
        print(f"[MAIN] {name} worker started")

    threading.Thread(target=_worker_supervisor, daemon=True, name="worker_supervisor").start()
    print("[MAIN] worker_supervisor started")


if __name__ == "__main__":

    print("Starting Liquidation Engine V3...")
    try:
        # SG (15.10): бэкенд ECDSA подписи. Native (чистый Python) — 6.3 мс на подпись (13 мс под нагрузкой),
        # CoinCurve (libsecp256k1) — 0.77 мс, подписанная tx побайтово та же. Без coincurve — тихий откат.
        from eth_keys import KeyAPI as _KeyAPI
        _ecc = type(_KeyAPI().backend).__name__
        print(f"[MAIN] ECDSA backend: {_ecc}" + ("" if _ecc == "CoinCurveECCBackend"
                                                 else " ⚠️ медленная подпись — pip install coincurve"))
    except Exception as _e:
        print(f"[MAIN] ECDSA backend: unknown ({type(_e).__name__})")

    try:                                   # SPD2 (30.10): GIL-переключение чаще — поток кадров не ждёт раунд
        from config import PY_SWITCH_INTERVAL_MS as _sw
        if _sw > 0:
            sys.setswitchinterval(_sw / 1000.0)
        print(f"[MAIN] switchinterval={sys.getswitchinterval() * 1000:.1f}ms")
    except Exception as _swe:
        print(f"[MAIN] switchinterval unchanged: {_swe}")

    try:
        import ctypes as _ctypes
        _libc = _ctypes.CDLL("libc.so.6")
        _M_ARENA_MAX = -8
        _r = _libc.mallopt(_ctypes.c_int(_M_ARENA_MAX), _ctypes.c_int(2))
        print(f"[MAIN] mallopt(M_ARENA_MAX=2) → {_r}")
    except Exception as _mae:
        print(f"[MAIN] mallopt unavailable: {_mae}")

    def _gc_daemon_fn() -> None:
        # GC автосбор выключен (sniper_loop.gc_disable) ради латентности hot-path.
        # Ручной сбор: gen0+1 каждые 120s, ПОЛНЫЙ gen2 раз в 10 мин — иначе циклический
        # мусор оседает в gen2 навсегда (≈21MB/ч RSS, виден монотонный рост до рестарта).
        # Полный collect(2) на ~600MB heap = пауза в десятки-сотни мс → зовём его только
        # в безопасном окне: нет pending-оракула и нет in-flight ликвидации.
        import gc as _gc_mod
        _FULL_EVERY = 5   # 5 × 120s = полный сбор раз в ~10 мин
        _tick = 0
        while True:
            time.sleep(120)
            try:
                try:
                    from cache.price_cache import is_oracle_pending as _iop
                    from config import CHAINLINK_FEEDS as _feeds
                    if any(_iop(sym) for sym in _feeds):
                        continue
                except Exception:
                    pass
                _full = False
                try:
                    from cache.execution_state import is_any_executing as _iae
                    if not _iae():
                        _tick += 1
                        _full = (_tick % _FULL_EVERY == 0)
                except Exception:
                    pass
                if _full:
                    _freed = _gc_mod.collect(2)   # gen2 — освобождает циклический мусор
                    print(f"[GC] full collect(2): freed={_freed} objs")
                else:
                    _gc_mod.collect(1)
            except Exception:
                pass
    threading.Thread(target=_gc_daemon_fn, daemon=True, name="gc_daemon").start()

    def _malloc_trim_daemon_fn() -> None:
        try:
            import ctypes as _ct2
            _lib2 = _ct2.CDLL("libc.so.6")
            while True:
                time.sleep(300)
                try:
                    _lib2.malloc_trim(0)
                except Exception:
                    pass
        except Exception:
            pass
    threading.Thread(target=_malloc_trim_daemon_fn, daemon=True, name="malloc_trim").start()
    print("[MAIN] gc_daemon + malloc_trim daemons started")

    validate_config()

    db.init_db()
    try:                                   # TGR-VTD: сутки VT6 из batch_results — рестарт не обнуляет счёт/стоп
        from workers import v6_batch as _v6_vtd
        _v6_vtd.vt_day_restore()
    except Exception as _e:
        print(f"[MAIN] vt_day_restore failed: {_e}")

    _startup_rpc = RPC_COLD or RPC_WARM
    w3 = Web3(Web3.HTTPProvider(_startup_rpc))

    if not w3.is_connected():
        print(f"[MAIN] Web3 connection failed on {_startup_rpc[:40]}... — trying fallback")
        if _startup_rpc != RPC_WARM and RPC_WARM:
            w3 = Web3(Web3.HTTPProvider(RPC_WARM))
    if not w3.is_connected():
        print("[MAIN] Web3 connection failed — check RPC_WARM in .env")
        sys.exit(1)

    chain_id = w3.eth.chain_id
    block    = w3.eth.block_number
    print(f"[MAIN] RPC connected | chain_id={chain_id} | block={block}")

    if chain_id != CHAIN_ID:
        print(f"[MAIN] WARNING: expected Base ({CHAIN_ID}), got chain_id={chain_id}")

    from services.rpc_cold_pool import log_provider_map
    from services.rpc_logs_pool import log_logs_provider_map
    log_provider_map()
    log_logs_provider_map()

    _log_startup_contract()

    # A0/A1: build protocol adapters + bind per-protocol operator wallets before any
    # worker/bootstrap resolves get_adapter_for(pos). (get_adapter lazily bootstraps as
    # a safety net, but explicit init logs the registration map at startup.)
    from core.adapters import registry as _adapters
    _adapters.init_adapters()

    import config as _cfg_aave_gate
    AAVE_ENABLED = "aave" in getattr(_cfg_aave_gate, "SUPPORTED_PROTOCOLS", ["aave"])

    bootstrap_prices(w3)
    if AAVE_ENABLED:
        bootstrap_watchlist_cache()
        # FIX-3.2: bootstrap_watchlist первым — его HF-сортированная HOT-волна (критичные
        # HF<1.05 в голове) попадает в positions_queue раньше bulk-очередей proximity
        # (HF<1.10) и debt-side (HF<1.40); внутри HOT очередь FIFO.
        bootstrap_watchlist()
        bootstrap_proximity_scan()
        bootstrap_debt_side_watchlist()
    else:
        print("[MAIN] AAVE disabled (SUPPORTED_PROTOCOLS) — skipping Aave watchlist bootstrap")

    try:
        from services.receipt_collector import restore_asset_pool_state
        restore_asset_pool_state()
    except Exception as _e:
        print(f"[MAIN] restore_asset_pool_state failed: {_e}")

    from tg import notifier, bot as tg_bot
    from cache.watchlist_cache import snapshot as wl_snapshot
    from config import PAPER_MODE

    notifier.start()
    tg_bot.start()
    try:                                   # RPC_BUDGET (02.11): счётчик/потолок ключей — ДО хука CSK
        from services import rpc_budget as _rpcb
        _rpcb.start()
    except Exception as _e:
        print(f"[MAIN] rpc_budget start failed: {_e}")
    try:                                   # CID (02.11): eth_chainId один раз на узел
        from services import web3_chainid_cache as _cid
        _cid.install()
    except Exception as _e:
        print(f"[MAIN] web3_chainid_cache install failed: {_e}")
    try:                                   # CSK (30.10): второй ключ Chainstack при кончившейся квоте
        from services import chainstack_failover as _csk
        _csk.start()
    except Exception as _e:
        print(f"[MAIN] chainstack_failover start failed: {_e}")

    mode = "PAPER" if PAPER_MODE else "LIVE"
    watchlist_size = sum(len(v) for v in wl_snapshot().values())
    notifier.notify_engine_started(mode=mode, watchlist_size=watchlist_size)

    start_workers(w3)

    threading.Thread(
        target=db.purge_old_telemetry, kwargs={"days": 7},
        daemon=True, name="startup_purge"
    ).start()

    # G1 full: периодический снапшот watchlist_cache → watchlist_live.db (для дашборда).
    # Daemon, fire-and-forget, отдельный SQLite-файл — hot path и основную БД не трогает.
    try:
        from services.watchlist_snapshot_publisher import start as _start_wl_snapshot
        _start_wl_snapshot()
    except Exception as _wls_e:
        print(f"[MAIN] watchlist_snapshot publisher failed to start: {_wls_e}")

    import config as _cfg_aave_gate3
    if "aave" in getattr(_cfg_aave_gate3, "SUPPORTED_PROTOCOLS", ["aave"]):
        t_bootstrap = threading.Thread(
            target=run_bootstrap, args=(w3,), daemon=True, name="bootstrap"
        )
        t_bootstrap.start()
        print("[MAIN] bootstrap_borrowers started (historical scan in background)")

        from services.subgraph_sync import subgraph_sync_worker
        t_subgraph = threading.Thread(
            target=subgraph_sync_worker, daemon=True, name="subgraph_sync"
        )
        t_subgraph.start()
        print("[MAIN] subgraph_sync_worker started")
    else:
        print("[MAIN] AAVE disabled — skipping bootstrap_borrowers + subgraph_sync_worker")

    # ── Compound v3 (Phase B) — isolated feeder + discovery, gated on config ──────
    # Started ONLY when "compound" ∈ SUPPORTED_PROTOCOLS so the adapter is built and
    # its operator wallets are registered in the op_pool (otherwise compound positions
    # would fall back to the Aave adapter). Dormant by default (Aave-only). The feeder
    # writes Position(protocol="compound") into the shared watchlist; the live Aave
    # borrowers_queue / breakdown are NOT touched.
    import config as _cfg_compound
    if "compound" in getattr(_cfg_compound, "SUPPORTED_PROTOCOLS", ["aave"]):
        from workers.compound_scan_worker import compound_refresh_worker
        from workers.compound_hf_worker import compound_hf_worker
        from services.compound_discovery import (
            compound_discovery_worker, compound_deep_backfill_worker,
        )
        from services.compound_subgraph_sync import compound_subgraph_sync_worker
        from services.compound_ws_discovery import compound_ws_discovery_worker
        # Variant A (2026-06-17): isolated RPC cold pool for non-Aave protocols.
        from services import rpc_protocol_pool as _proto_pool
        _proto_pool.log_provider_map()
        # ── borrower discovery — 3-layer parity with Aave ─────────────────────
        threading.Thread(target=compound_discovery_worker, daemon=True,
                         name="compound_discovery").start()          # HTTP poll baseline + eviction
        threading.Thread(target=compound_subgraph_sync_worker, daemon=True,
                         name="compound_subgraph").start()           # (1) daily full census import
        threading.Thread(target=compound_deep_backfill_worker, daemon=True,
                         name="compound_backfill").start()           # (2) one-off historical backstop
        threading.Thread(target=compound_ws_discovery_worker, daemon=True,
                         name="compound_ws").start()                 # (3) real-time Withdraw push
        # ── HF pipeline (Aave-parity refresh) ─────────────────────────────────
        from services.compound_attack_refresh import compound_attack_refresh_worker
        threading.Thread(target=compound_refresh_worker, daemon=True,
                         name="compound_refresh").start()                # tiered + near-liq accel + emergency
        threading.Thread(target=compound_attack_refresh_worker, daemon=True,
                         name="compound_attack").start()                 # near-liq ~8s freshness (keep-alive)
        threading.Thread(target=compound_hf_worker, daemon=True,
                         name="compound_hf").start()                     # WARM price-driven wake
        print("[MAIN] Compound v3 production pipeline started "
              "(discovery: poll+subgraph+backfill+WS | refresh: tiered+attack+near-liq+WARM)")

    # ── Morpho Blue v3 (Phase C) — isolated feeder + discovery, gated on config ────
    # Started ONLY when "morpho" ∈ SUPPORTED_PROTOCOLS so the adapter is built and its
    # operator wallets are registered in the op_pool. Dormant by default (Aave+Compound).
    # The feeder writes Position(protocol="morpho") into a DEDICATED morpho_watchlist /
    # record cache (Option B) — the live Aave AND Compound pipelines are NOT touched
    # (Invariants #1/#2/#3). Стейл-оговорка про «OP=8 dead core / нужен редеплой C1»
    # снята 2026-08-14 (D4): Morpho-путь давно живой — OP=10 (UniV3) и OP=11 (Aerodrome
    # SlipStream) в контракте v4 0x204Ff7DB…, MORPHO_CONTRACT_ADDRESS резолвится через
    # PROTOCOL_CONTRACTS["morpho"].
    import config as _cfg_morpho
    if "morpho" in getattr(_cfg_morpho, "SUPPORTED_PROTOCOLS", ["aave"]):
        from workers.morpho_scan_worker import morpho_refresh_worker
        from workers.morpho_attack_refresh import morpho_attack_refresh_worker
        from workers.morpho_hf_worker import morpho_hf_worker
        from services.morpho_discovery import (
            morpho_discovery_worker, morpho_deep_backfill_worker,
        )
        from services.morpho_census_api import morpho_census_api_worker
        from services.morpho_ws_discovery import morpho_ws_discovery_worker
        # Variant A: the isolated RPC protocol cold pool is shared with Compound (same budget).
        from services import rpc_protocol_pool as _proto_pool_m
        _proto_pool_m.log_provider_map()
        # BR15c-cold: тёплый сокет выделенного узла confirm (MORPHO_CONFIRM_RESERVED_KEEPALIVE_SEC, 0 = выкл).
        from workers.morpho_gate import start_reserved_keepalive
        start_reserved_keepalive()
        # ── warm-start seed: import the v2 morpho census once (idempotent, graceful) ──
        try:
            from services.morpho_seed import seed_from_v2_db
            seed_from_v2_db()
        except Exception as _seed_e:
            print(f"[MAIN] morpho census seed failed (non-fatal): {_seed_e}")
        # ── супервизия (readiness №3, 2026-08-14) ────────────────────────────────
        # До этого фикса семь Morpho-тредов стартовали голым threading.Thread и в реестр
        # супервизора не попадали ВООБЩЕ: смерть morpho_refresh = замороженный watchlist,
        # liquidatable навсегда 0, ни алерта, ни респавна. Это сценарий FIX-SUPERVISE-ALL
        # (2026-07-04), но там умерли 4 воркера из 24, а здесь под риском все воркеры
        # ЕДИНСТВЕННОГО живого протокола.
        #   • morpho_backfill — НЕ под супервизором: самозавершается после полного скана
        #     (как hf_batch); респавн = вечный цикл «поднят → сразу вышел» + алерт;
        #   • morpho_ws — под супервизором только когда он реально работает: без WSS
        #     endpoint'а или при выключенном флаге воркер печатает причину и выходит,
        #     то есть повёл бы себя как backfill.
        # R4 (27.09): гейт по пулу WSS, а не по WS_ORACLE — с Alchemy в карантине
        # WS_ORACLE пуст, и morpho_ws остался бы без супервизора при живом Chainstack.
        import services.ws_endpoint_pool as _wsp_main
        _ws_alive = (bool(getattr(_cfg_morpho, "MORPHO_WS_DISCOVERY_ENABLED", True))
                     and bool(_wsp_main.candidates()))
        # ── borrower discovery — 4-layer parity with Aave/Compound ────────────────
        start_worker("morpho_discovery", morpho_discovery_worker, supervise=True)     # Borrow-event poll (AUTHORITATIVE) + evict
        start_worker("morpho_census", morpho_census_api_worker, supervise=True)       # (1) daily blue-api full census seed
        start_worker("morpho_backfill", morpho_deep_backfill_worker)                  # (2) one-off historical backstop (self-terminating)
        start_worker("morpho_ws", morpho_ws_discovery_worker, supervise=_ws_alive)    # (3) real-time Borrow WSS push
        # ── HF pipeline (Aave/Compound-parity refresh) ───────────────────────────
        start_worker("morpho_refresh", morpho_refresh_worker, supervise=True)         # tiered + near-liq accel + emergency
        start_worker("morpho_attack", morpho_attack_refresh_worker, supervise=True)   # near-liq ~8s freshness (keep-alive)
        start_worker("morpho_hf", morpho_hf_worker, supervise=True)                   # WARM price-driven wake (§3.3 hybrid)
        if _cfg_morpho.morpho_v5_active():
            # B5b: живое состояние пулов v5 — без него сайзинг v5 fail-closed (skip).
            from services.v5_pool_state import v5_pool_state_worker
            start_worker("v5_pools", v5_pool_state_worker, supervise=True)
        print("[MAIN] Morpho v3 pipeline started "
              "(discovery: poll+blue-api+backfill+WS | refresh: tiered+attack+near-liq+WARM) "
              f"— supervised: discovery/census/refresh/attack/hf{'/ws' if _ws_alive else ''}")

    if "aave" in getattr(_cfg_aave_gate3, "SUPPORTED_PROTOCOLS", ["aave"]):
        from services.debt_burn_scanner import debt_burn_scanner
        t_burn_scan = threading.Thread(
            target=debt_burn_scanner, daemon=True, name="debt_burn_scan"
        )
        t_burn_scan.start()
        print("[MAIN] debt_burn_scanner started")

        t_cache_integrity = threading.Thread(target=cache_integrity_checker, daemon=True, name="cache_integrity")
        t_cache_integrity.start()
        print("[MAIN] cache integrity checker started")
    else:
        print("[MAIN] AAVE disabled — skipping debt_burn_scanner + cache_integrity_checker")

    t_report = threading.Thread(target=_daily_report_loop, daemon=True, name="daily_report")
    t_report.start()
    print("[MAIN] daily report scheduler started")

    while True:
        time.sleep(60)
