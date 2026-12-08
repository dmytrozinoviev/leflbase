"""
Morpho Blue discovery + eviction (Phase C, sprint S2 / step C5, 2026-07-20) — ISOLATED,
Aave/Compound-safe. Authoritative on-chain layer of the 4-layer discovery (plan §3.8/§3.9).

Maintains the Morpho borrower census (DB protocol_borrowers, protocol='morpho') that the
Morpho feeder (S4) will scan, plus the discovery-owned {market_id → borrowers} scoping map
that lets the fetcher probe each market only for the borrowers mapped into it (v2 behaviour).
One daemon polls the single Morpho core address via the shared rpc_logs_pool:

  • Borrow(bytes32 id, address caller, address onBehalf, address receiver, ...)
        — the borrow action. onBehalf (topic[2]) = borrower. New markets (topic[1]=id) are
          resolved via idToMarketParams and registered into the fetcher's market registry.
          §3.9: market-discovery lives HERE (no separate CreateMarket scan) — a marketId is
          only learnt as a side-effect of a Borrow. Only markets whose collateral is in the
          engine COLLATERAL_WHITELIST are tracked (the rest have no tradeable swap leg).
  • Repay / Liquidate — a borrower repaid or was liquidated (by us or a competitor). These
        are eviction CANDIDATES: Morpho has no cheap "is this closed?" view, so we re-read
        position(id, borrower).borrowShares and evict (mark inactive) only those now ==0
        (plan exit-criterion "evict по borrowShares==0"). Authoritative, not event-trusting.

Why on-chain is authoritative (plan §3.8): blue-api.morpho.org (services/morpho_census_api.py)
is a Morpho-hosted seed that can go down; the engine must keep discovering on event-scan alone.

On first start it looks back _INITIAL_LOOKBACK blocks (≈1h) so a restart re-discovers recent
borrowers without a one-off bootstrap; the deep backfill (below) covers full history.

Dormant until enabled: started from main.py only when "morpho" ∈ SUPPORTED_PROTOCOLS.
NB (Option B isolation): S2 only touches the DB census + market registry + scoping map. The
priority-admit / watchlist-eviction hooks into the isolated Morpho feeder land in S4 (the
feeder + morpho_watchlist do not exist yet) — marked with `# S4 hook` below.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict

from web3 import Web3

from services import progress_watch as _progress

import config
import db.database as db
from core.kill_switch import KILL_EVENT
from services.rpc_logs_pool import (
    get_logs_w3 as _get_logs_w3,
    on_logs_429 as _on_429,
    acquire_logs_slot_high as _acquire_slot,
    acquire_logs_slot_low as _acquire_slot_low,
)
# Variant A: market resolution + the borrowShares liveness check run on the ISOLATED protocol
# cold pool (never the Aave cold pool), like the Compound discovery.
from services.rpc_protocol_pool import (
    get_protocol_w3 as get_cold_w3,
    acquire_protocol_slot as _acquire_proto_slot,
    on_protocol_429 as _on_proto_429,
)
import services.morpho_positions_fetcher as _fetcher_mod
from services.morpho_positions_fetcher import MorphoPositionsFetcher

# ── Morpho Blue events (Arbitrum core) ────────────────────────────────────────────
# Borrow(Id indexed id, address caller, address indexed onBehalf, address indexed receiver,
#        uint256 assets, uint256 shares)  → topics: [0]=sig [1]=id [2]=onBehalf(borrower) [3]=receiver
_BORROW_TOPIC = "0x" + Web3.keccak(text="Borrow(bytes32,address,address,address,uint256,uint256)").hex()
# Repay(Id indexed id, address indexed caller, address indexed onBehalf, uint256 assets, uint256 shares)
#        → topics: [0]=sig [1]=id [2]=caller [3]=onBehalf(borrower)
_REPAY_TOPIC = "0x" + Web3.keccak(text="Repay(bytes32,address,address,uint256,uint256)").hex()
# Liquidate(Id indexed id, address indexed caller, address indexed borrower, uint256 repaidAssets,
#           uint256 repaidShares, uint256 seizedAssets, uint256 badDebtAssets, uint256 badDebtShares)
#        → topics: [0]=sig [1]=id [2]=caller [3]=borrower
_LIQUIDATE_TOPIC = "0x" + Web3.keccak(
    text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()

# 18.10: было 2 000 — выше потолка пула (Tenderly/Infura/Zan 1 000): после рестарта окно 1 800,
# Tenderly -32602 без ротации → курсор стоял с 05:54 до 23:00, промахи и новые заёмщики не писались.
_CHUNK_BLOCKS = 1_000
_POLL_SEC = float(getattr(config, "MORPHO_EVENT_POLL_SEC", 30))
_INITIAL_LOOKBACK = 1_800   # ≈1h of Base blocks (2s/block; was 14_400 @0.25s on Arbitrum)

# idToMarketParams(bytes32) → (loanToken, collateralToken, oracle, irm, lltv) — market resolver.
_IDTOMARKETPARAMS_ABI = [{
    "inputs": [{"name": "id", "type": "bytes32"}],
    "name": "idToMarketParams",
    "outputs": [
        {"name": "loanToken",       "type": "address"},
        {"name": "collateralToken", "type": "address"},
        {"name": "oracle",          "type": "address"},
        {"name": "irm",             "type": "address"},
        {"name": "lltv",            "type": "uint256"},
    ],
    "stateMutability": "view",
    "type": "function",
}]


# ── Discovery-owned {market_id_hex → set[borrower]} scoping map (S4 feeder consumes it) ──
# The fetcher owns the {market_id → MarketParams} registry (single source of truth); THIS
# module owns which borrowers were seen in which market, so the feeder probes each market only
# for its own borrowers instead of every address in every market (v2 behaviour).
_market_borrowers: dict[str, set] = {}
_mb_lock = threading.Lock()


def get_market_borrowers() -> dict[str, set]:
    """Copy of the current {market_id_hex → borrowers} scoping map (read by the S4 feeder)."""
    with _mb_lock:
        return {mid: set(bs) for mid, bs in _market_borrowers.items()}


def _map_borrowers(market_borrowers: dict[str, set]) -> None:
    with _mb_lock:
        for mid, addrs in market_borrowers.items():
            _market_borrowers.setdefault(mid, set()).update(addrs)


def _unmap_borrower(borrower: str, market_id: str | None = None) -> None:
    """Убрать заёмщика из скоупинг-карты. `market_id=None` — из ВСЕХ рынков (осталось для
    полной эвикции), иначе только из указанного.

    B3 (разбор пролива 2026-08-28): глобальный вариант был единственным, и `_evict_closed`
    звал его при `borrowShares==0` в ОДНОМ рынке — заёмщик с живым долгом в другом рынке
    выпадал из карты целиком до следующего census (24 ч)."""
    with _mb_lock:
        if market_id is None:
            for bs in _market_borrowers.values():
                bs.discard(borrower)
            return
        bs = _market_borrowers.get(market_id)
        if bs:
            bs.discard(borrower)
            if not bs:
                _market_borrowers.pop(market_id, None)


def _is_mapped(borrower: str) -> bool:
    """Остался ли заёмщик хоть в одном рынке скоупинг-карты (B3: критерий полной эвикции)."""
    with _mb_lock:
        return any(borrower in bs for bs in _market_borrowers.values())


def _topic_addr(raw) -> str:
    """Decode an indexed address topic (32-byte, right-aligned) → checksum address."""
    return Web3.to_checksum_address("0x" + raw.hex()[-40:])


def _market_id_hex(raw) -> str:
    """bytes32 topic → 64-char lowercase hex, no 0x prefix (matches the fetcher registry key)."""
    s = raw.hex() if isinstance(raw, (bytes, bytearray)) else str(raw)
    return s[2:] if s.startswith("0x") else s


# ── market resolution (idToMarketParams → fetcher registry, whitelist-filtered) ────────
def _resolve_and_register_markets(market_ids: set, w3) -> set:
    """Resolve unknown marketIds via idToMarketParams and register the whitelisted ones into
    the fetcher's market registry. Returns the set of marketIds now known & tracked (whether
    just-registered or already-known). Markets whose collateral is not in COLLATERAL_WHITELIST
    are skipped (no tradeable swap leg — §3.5), mirroring v2. New markets are rare → per-call."""
    known = set(_fetcher_mod.get_market_params().keys())
    tracked = {mid for mid in market_ids if mid in known}
    unknown = [mid for mid in market_ids if mid not in known]
    if not unknown:
        return tracked

    coll_addrs = {addr.lower() for addr in config.COLLATERAL_WHITELIST}
    morpho_addr = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    contract = w3.eth.contract(address=morpho_addr, abi=_IDTOMARKETPARAMS_ABI)
    to_register: dict[str, dict] = {}

    for mid in unknown:
        try:
            _acquire_proto_slot()
            r = contract.functions.idToMarketParams(bytes.fromhex(mid)).call()
        except Exception as e:
            _on_proto_429(e, w3)   # G7: штраф тому клиенту, на котором упало
            continue
        coll_token = Web3.to_checksum_address(r[1])
        if coll_token.lower() not in coll_addrs:
            continue  # exotic collateral — no swap route, skip (plan §3.5)
        to_register[mid] = {
            "loanToken":       Web3.to_checksum_address(r[0]),
            "collateralToken": coll_token,
            "oracle":          Web3.to_checksum_address(r[2]),
            "irm":             Web3.to_checksum_address(r[3]),
            "lltv_wad":        int(r[4]),
        }

    if to_register:
        added = _fetcher_mod.register_markets(to_register)
        if added:
            print(f"[MORPHO_DISCOVERY] +{added} markets registered")
    tracked.update(to_register.keys())
    return tracked


def _filter_and_upsert(market_borrowers: dict[str, set]) -> int:
    """Keep only (market, borrower) pairs with live debt (borrowShares>0) and bulk-upsert the
    borrowers into the census + the discovery scoping map. `market_borrowers` must be scoped to
    TRACKED (whitelisted) markets. Returns the number of active borrowers upserted."""
    if not market_borrowers:
        print("[MORPHO_DISCOVERY] filter_and_upsert: пустой вход (0 рынков) → 0")
        return 0
    _n_in = len({a for bs in market_borrowers.values() for a in bs})
    try:
        fetcher = MorphoPositionsFetcher(get_cold_w3())
        # B2 (разбор пролива 2026-08-28): здесь стоял `active_borrowers` БЕЗ `_ex`, то есть
        # адреса, чьё состояние прочитать не удалось (нечитаемый батч, success=false),
        # молча выпадали из `active` — и, значит, из скоупинг-карты. Это тот же fail-open,
        # который для ЭВИКШЕНА починили в P0-1 (21.08), но для ПРИЁМА в карту он остался:
        # под нагруженным RPC (а он у нас в 429/402 больше половины времени) кандидаты
        # просто не попадали в кандидатский универсум, и заметить это было нечем.
        active, unread = fetcher.active_borrowers_ex(market_borrowers)
    except Exception as e:
        print(f"[MORPHO_DISCOVERY] active filter failed ({_n_in} candidates): "
              f"{type(e).__name__}: {e}")
        return 0
    if not active and not unread:
        # Явно различаем «прочитали всех, живого долга нет» и «прочитать не смогли»
        # (28.08 `seeded candidate universe: 0` был неотличим от нормального нуля).
        print(f"[MORPHO_DISCOVERY] filter_and_upsert: прочитано {_n_in} кандидатов "
              f"в {len(market_borrowers)} рынках, живого долга нет ни у кого → 0")
        return 0
    if unread:
        print(f"[MORPHO_DISCOVERY] filter_and_upsert fail-closed: {len(unread)} из {_n_in} "
              f"кандидатов НЕ прочитаны — остаются в скоупинг-карте (проверятся на скане)")
    # Retain the active borrowers in the scoping map — ПЛЮС непрочитанных (fail-closed):
    # выкинуть их = потерять кандидата из-за икоты провайдера.
    _keep = active | unread
    active_map = {mid: {a for a in addrs if a in _keep}
                  for mid, addrs in market_borrowers.items()}
    active_map = {mid: bs for mid, bs in active_map.items() if bs}
    _map_borrowers(active_map)
    if not active:
        return 0
    try:
        n = db.upsert_protocol_borrowers_bulk(list(active), "morpho")
    except Exception as e:
        print(f"[MORPHO_DISCOVERY] census upsert failed ({len(active)} active): "
              f"{type(e).__name__}: {e}")
        return 0
    # S4: fast-track new active borrowers to the Morpho feeder's priority HF-check (parity with
    # compound_discovery's enqueue_priority_admit). Lazy import breaks the feeder↔discovery cycle
    # (the feeder imports this module at top; graceful no-op if the feeder isn't wired/enabled).
    try:
        import workers.morpho_scan_worker as _feeder
        _feeder.enqueue_priority_admit(list(active))
    except Exception:
        pass
    return n


# ── WS (15.10): тёплый старт карты {рынок → заёмщики} — services/warm_start.py ──────────────
_SCOPING_SNAP = "morpho_scoping.json.gz"
_scoping_last_save = [0.0]
preload_done = threading.Event()        # refresh ждёт его перед полосой тёплого старта
_scoping_full = threading.Event()       # карта полная (census прошёл / подняли снимок) — только тогда пишем


def save_scoping_snapshot(force: bool = False) -> int:
    """Карта дискавери → диск (раз в MORPHO_WARM_START_SAVE_SEC или force). Возвращает число заёмщиков."""
    now = time.time()
    if not _scoping_full.is_set():
        return 0                          # холодный старт: недособранная карта затёрла бы хороший снимок
    if not force and now - _scoping_last_save[0] < float(getattr(config, "MORPHO_WARM_START_SAVE_SEC", 300.0)):
        return 0
    _scoping_last_save[0] = now
    snap = get_market_borrowers()
    n = sum(len(bs) for bs in snap.values())
    if not n:
        return 0
    try:
        from services import warm_start as _ws
        _ws.save(_SCOPING_SNAP, {mid: sorted(bs) for mid, bs in snap.items() if bs})
    except Exception as e:
        print(f"[MORPHO_WARM_START] scoping save failed: {type(e).__name__}: {e}")
        return 0
    return n


def preload_scoping_snapshot(w3=None) -> int:
    """Старт: карта со снимка (если свежая) — рынки регистрируются, заёмщики сразу в карте. Без
    active-фильтра: в снимке уже активные (и непрочитанные — fail-closed), закрытых выселит скан."""
    try:
        if not getattr(config, "MORPHO_WARM_START", True):
            return 0
        from services import warm_start as _ws
        data, age = _ws.load(_SCOPING_SNAP, float(getattr(config, "MORPHO_WARM_START_SCOPING_MAX_AGE_H", 48.0)) * 3600)
        if not data:
            print(f"[MORPHO_WARM_START] scoping: снимка нет/старый (age={age}) — холодный старт")
            return 0
        t0 = time.time()
        tracked = _resolve_and_register_markets(set(data), w3 or get_cold_w3())
        scoped = {mid: set(bs) for mid, bs in data.items() if mid in tracked and bs}
        _map_borrowers(scoped)
        n = sum(len(bs) for bs in scoped.values())
        if n:
            _scoping_full.set()
        print(f"[MORPHO_WARM_START] scoping: {len(scoped)}/{len(data)} рынков, {n} заёмщиков "
              f"(снимок {age / 60:.0f} мин) за {time.time() - t0:.1f}s")
        return n
    except Exception as e:
        print(f"[MORPHO_WARM_START] scoping preload failed: {type(e).__name__}: {e}")
        return 0
    finally:
        preload_done.set()


def ingest_census_markets(market_borrowers: dict[str, set]) -> int:
    """Seed the candidate universe from an external {market_id_hex → borrowers} source (e.g. the
    blue-api census, which — unlike the on-chain poller — carries each position's market). Runs
    the SAME authoritative path as the poller/backfill: resolve+register markets (whitelist-
    filtered §3.5), active-filter (borrowShares>0), map into the scoping map + census. This is
    what makes the census seed actually reach the feeder's candidate universe instead of sitting
    idle in the DB. Returns the number of active borrowers mapped. Graceful 0 on empty/failure."""
    if not market_borrowers:
        return 0
    try:
        tracked = _resolve_and_register_markets(set(market_borrowers), get_cold_w3())
        scoped = {mid: bs for mid, bs in market_borrowers.items() if mid in tracked}
        # B2: 28.08 сид вернул `0 active borrowers across 314 markets` при том, что в той
        # же строке blue-api отдал 65 081 запись. Отличить «резолв рынков не прошёл» от
        # «все отфильтровались» было нечем — код печатал только результат upsert'а.
        if not scoped:
            print(f"[MORPHO_DISCOVERY] census ingest: из {len(market_borrowers)} рынков "
                  f"blue-api ни один не прошёл резолв/вайтлист "
                  f"(tracked={len(tracked)}) → 0 (RPC не ответил на idToMarketParams?)")
            return 0
        _n_scoped = len({a for bs in scoped.values() for a in bs})
        print(f"[MORPHO_DISCOVERY] census ingest: {len(scoped)}/{len(market_borrowers)} "
              f"рынков в периметре, {_n_scoped} кандидатов на active-фильтр")
        _n = _filter_and_upsert(scoped)
        _scoping_full.set()
        save_scoping_snapshot(force=True)            # WS: свежая карта → диск
        return _n
    except Exception as e:
        print(f"[MORPHO_DISCOVERY] census-market ingest failed: {type(e).__name__}: {e}")
        return 0


def _evict_closed(evict_candidates: dict[str, set]) -> int:
    """For (market, borrower) pairs from Repay/Liquidate, re-read borrowShares and mark inactive
    only those now ==0 (authoritative eviction — Morpho has no isClosed view). Scoped to tracked
    markets. Returns the number of borrowers evicted.

    P0-1 (2026-08-21): «не смогли прочитать» ≠ «долг закрыт». Батч, упавший по RPC, и подвызов
    с success=false раньше попадали в `checked − active` и метились inactive — эвикшен по
    икоте провайдера. Теперь непрочитанные исключаются: они проверятся на следующем событии."""
    if not evict_candidates:
        return 0
    try:
        fetcher = MorphoPositionsFetcher(get_cold_w3())
        active_by_market, unread = fetcher.active_pairs_ex(evict_candidates)
    except Exception as e:
        print(f"[MORPHO_DISCOVERY] eviction check failed: {e}")
        return 0
    if unread:
        print(f"[MORPHO_DISCOVERY] eviction fail-closed: {len(unread)} borrower(s) unreadable, kept")

    # B3 (разбор пролива 2026-08-28): эвикшен ПОРЫНОЧНЫЙ. Раньше `borrowShares==0` в одном
    # рынке вызывал глобальный `_unmap_borrower` + `mark_protocol_borrower_inactive` +
    # `evict_borrower`, и мультирыночный заёмщик (а именно такой был у промаха 28.08:
    # cbADA/USDC + cbDOGE/USDC) выпадал целиком до следующего census — 24 часа слепоты.
    # Теперь из карты убирается только та пара (рынок, заёмщик), где долг реально ноль;
    # «мёртвым» заёмщик считается ТОЛЬКО когда не остался ни в одном рынке.
    touched: set = set()
    unmapped_pairs = 0
    for mid, addrs in evict_candidates.items():
        live_here = active_by_market.get(mid, set())
        for b in set(addrs):
            if b in live_here or b in unread:
                continue
            _unmap_borrower(b, mid)
            unmapped_pairs += 1
            touched.add(b)

    evicted = 0
    for borrower in touched:
        if _is_mapped(borrower):
            continue   # долг закрыт в ЭТОМ рынке, но заёмщик живёт в другом — не трогаем
        try:
            db.mark_protocol_borrower_inactive(borrower, "morpho")
            _unmap_borrower(borrower)
            # S4: evict from the isolated morpho_watchlist / record cache / asset index (lazy
            # import breaks the cycle; graceful no-op if the feeder isn't wired/enabled).
            try:
                import workers.morpho_scan_worker as _feeder
                _feeder.evict_borrower(borrower)
            except Exception:
                pass
            evicted += 1
        except Exception:
            pass
    if unmapped_pairs and unmapped_pairs != evicted:
        print(f"[MORPHO_DISCOVERY] eviction per-market: снято {unmapped_pairs} пар "
              f"(рынок,заёмщик), полностью выселено {evicted} — остальные живы в других рынках")
    return evicted


# ── (1b) Missed-liquidation telemetry (P1-1, 2026-08-21) ─────────────────────────────
# До этого фикса `Morpho.Liquidate` читался ТОЛЬКО чтобы выселить заёмщика: кто забрал,
# сколько и почему мимо нас — не писалось никуда, а `analysis/liquidation_call_monitor`
# кормится из aave_state_worker, который при SUPPORTED_PROTOCOLS=["morpho"] не стартует.
# Итог: за 9 суток в `missed_liquidations` 3 строки, все от мёртвого Aave-пути, и весь
# разбор рынка (121 событие, $5 715 премии) пришлось делать внешним ончейн-сканом.
_MISSED_ENABLED = bool(getattr(config, "MORPHO_MISSED_LOG_ENABLED", True))
# marketId → params для ЛЮБОГО рынка, включая невайтлистовый (реестр фетчера хранит только
# вайтлистовые — а мимо кассы уходят как раз чужие коллатерали, и посчитать их надо тоже).
_mid_params_any: dict[str, dict] = {}
_token_meta: dict[str, tuple] = {}   # addr → (symbol, decimals) для токенов вне конфига
_MISSED_LOGGED_MAX = 5_000
_missed_logged: "OrderedDict[tuple, None]" = OrderedDict()

_ERC20_META_ABI = [
    {"inputs": [], "name": "symbol", "outputs": [{"type": "string"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "decimals", "outputs": [{"type": "uint8"}],
     "stateMutability": "view", "type": "function"},
]


def _token_meta_for(addr: str, w3) -> tuple:
    """(symbol, decimals) для токена: сначала конфиг движка, потом разовый ончейн-читок с
    вечным кэшом. Незнакомый символ не должен превращать строку промаха в безымянную."""
    sym = _fetcher_mod._get_symbol(addr)
    if sym:
        return sym, _fetcher_mod._get_decimals(addr)
    key = str(addr).lower()
    if key in _token_meta:
        return _token_meta[key]
    symbol, decimals = addr[:10], 18
    try:
        c = w3.eth.contract(address=Web3.to_checksum_address(addr), abi=_ERC20_META_ABI)
        _acquire_proto_slot()
        symbol = str(c.functions.symbol().call())[:32] or addr[:10]
        _acquire_proto_slot()
        decimals = int(c.functions.decimals().call())
    except Exception as e:
        _on_proto_429(e, w3)   # G7
    _token_meta[key] = (symbol, decimals)
    return symbol, decimals


def _market_params_any(mid: str, w3) -> dict | None:
    """Параметры рынка независимо от whitelist (реестр фетчера → кэш → idToMarketParams)."""
    p = _fetcher_mod.get_market_params().get(mid)
    if p:
        return p
    if mid in _mid_params_any:
        return _mid_params_any[mid]
    try:
        contract = w3.eth.contract(
            address=Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS),
            abi=_IDTOMARKETPARAMS_ABI)
        _acquire_proto_slot()
        r = contract.functions.idToMarketParams(bytes.fromhex(mid)).call()
    except Exception as e:
        _on_proto_429(e, w3)   # G7
        return None
    p = {
        "loanToken":       Web3.to_checksum_address(r[0]),
        "collateralToken": Web3.to_checksum_address(r[1]),
        "oracle":          Web3.to_checksum_address(r[2]),
        "irm":             Web3.to_checksum_address(r[3]),
        "lltv_wad":        int(r[4]),
    }
    _mid_params_any[mid] = p
    return p


def _our_addresses() -> set:
    """Адреса, ликвидация от которых — НАША (контракт + операторы). Их в промахи не пишем."""
    out = set()
    for a in (getattr(config, "MORPHO_CONTRACT_ADDRESS", ""),
              getattr(config, "CONTRACT_ADDRESS", "")):
        if isinstance(a, str) and a.startswith("0x"):
            out.add(a.lower())
    try:
        from cache import operator_pool as _op
        for op in (_op.list_operators() or []):
            addr = getattr(op, "address", None)
            if addr:
                out.add(str(addr).lower())
    except Exception:
        pass
    return out


def _tx_router_info(w3, tx_hash: str, cache: dict) -> tuple:
    """G4 (пролив 2026-09-02): (router_to, is_atlas, gas_gwei) по хешу транзакции.

    Зачем вообще ходить за транзакцией. `Liquidate.caller` (topics[2]) — это адрес,
    вызвавший Morpho, то есть СОЛВЕР. У Atlas солверы разные (`0x39B1bC83`, `0xD12810B1`,
    `0x2Ea89Fc4`…), и по ним казалось, что на Base 18 независимых конкурентов. Проверка
    ончейн по `to` транзакции показала обратное: 50 из 81 ликвидации 2 сентября вошли
    через ОДИН роутер — Atlas EntryPoint `0x583dcfef…` — и держат 98.6% премии дня.
    Пока в БД писался только солвер, эта монополия была невидима по построению
    ([[feedback-oev-relay-forensics-method]]).

    Стоимость. Atlas кладёт в одну tx до десяти ликвидаций (второй пролив 02.09:
    10 ликвидаций одной транзакцией на idx=28), поэтому кэш по tx_hash превращает
    десяток строк в ОДИН eth_getTransactionByHash. Дискавери — фоновый воркер с
    поллингом раз в 30 с; за сутки это ~30 вызовов на ~80 ликвидаций.
    """
    if not tx_hash:
        return None, False, None
    key = tx_hash.lower()
    if key in cache:
        return cache[key]
    # BR5 (ATLAS_TRI_STATE): сбой узла — «не знаю» (None), а не «открытый рынок», и в кэш не
    # кладётся: следующая строка той же tx и доразметка спросят ещё раз
    # ([[feedback-transient-rpc-error-must-not-be-a-verdict]]).
    tri = bool(getattr(config, "ATLAS_TRI_STATE", False))
    info = (None, None if tri else False, None)
    try:
        _acquire_proto_slot()
        tx = w3.eth.get_transaction(tx_hash)
        to = tx.get("to")
        gas_price = tx.get("gasPrice") or tx.get("maxFeePerGas") or 0
        inp = tx.get("input")
        from analysis.liquidation_call_monitor import is_atlas_capture as _is_atlas
        info = (
            str(to) if to else None,
            bool(_is_atlas(None, to, inp)),
            round(gas_price / 1e9, 6) if gas_price else None,
        )
    except Exception:
        if tri:
            return info
    cache[key] = info
    return info


# BR5 (ATLAS_TRI_STATE): строки с `is_atlas = NULL` (tx не прочиталась) — в очередь доразметки.
# Элемент: [due_ts, attempt, borrower, liq_block, tx_hash]. Живёт только в треде дискавери;
# переполнение = строка остаётся NULL (честное «не знаю»), а не 0.
_atlas_recheck: list = []
_ATLAS_RECHECK_MAX = 500
_atlas_recheck_stats = {"null_written": 0, "scheduled": 0, "resolved": 0, "gave_up": 0,
                        "overflow": 0}


def _schedule_atlas_recheck(borrower: str, liq_block: int, tx_hash: str,
                            attempt: int = 0, now: float | None = None) -> None:
    delays = getattr(config, "ATLAS_RECHECK_DELAYS_SEC", (60.0, 300.0, 900.0))
    if attempt >= len(delays) or not tx_hash or not liq_block:
        _atlas_recheck_stats["gave_up"] += 1
        print(f"[MORPHO_MISSED] ATLAS? {borrower[:10]} block={liq_block} — признак Atlas "
              f"не проверен после {attempt} повторов, строка остаётся NULL")
        return
    if len(_atlas_recheck) >= _ATLAS_RECHECK_MAX:
        _atlas_recheck_stats["overflow"] += 1
        return
    now = time.time() if now is None else now
    _atlas_recheck.append([now + delays[attempt], attempt + 1, borrower, liq_block, tx_hash])
    _atlas_recheck_stats["scheduled"] += 1


def _run_atlas_rechecks(now: float | None = None, w3=None) -> int:
    """BR5: доразметить созревшие NULL-строки. Возвращает число разрешённых. Никогда не бросает."""
    if not _atlas_recheck:
        return 0
    now = time.time() if now is None else now
    due = [it for it in _atlas_recheck if it[0] <= now]
    if not due:
        return 0
    _atlas_recheck[:] = [it for it in _atlas_recheck if it[0] > now]
    try:
        w3 = w3 or get_cold_w3()
    except Exception:
        w3 = None
    resolved = 0
    cache: dict = {}
    for _due, attempt, borrower, liq_block, tx_hash in due:
        router, verdict, gas_gwei = (_tx_router_info(w3, tx_hash, cache) if w3 is not None
                                     else (None, None, None))
        if verdict is None:
            _schedule_atlas_recheck(borrower, liq_block, tx_hash, attempt, now)
            continue
        try:
            n = db.update_missed_atlas_verdict(borrower, liq_block, 1 if verdict else 0,
                                               router=router, gas_gwei=gas_gwei)
        except Exception as e:
            print(f"[MORPHO_MISSED] ATLAS? запись не удалась {borrower[:10]}: {e}")
            continue
        resolved += 1
        _atlas_recheck_stats["resolved"] += 1
        print(f"[MORPHO_MISSED] ATLAS? доразмечено {borrower[:10]} block={liq_block} "
              f"is_atlas={1 if verdict else 0} by {(router or '?')[:10]} "
              f"(попытка {attempt}, строк {n})")
    return resolved


def atlas_recheck_stats() -> dict:
    return dict(_atlas_recheck_stats, pending=len(_atlas_recheck))


def _record_missed_liquidations(liq_logs: list) -> int:
    """`Morpho.Liquidate` → строка в `missed_liquidations` (конкурент, пара, repaid, премия,
    почему мимо). Наши собственные файры отфильтрованы по caller. Никогда не бросает —
    телеметрия не имеет права ронять дискавери."""
    if not _MISSED_ENABLED or not liq_logs:
        return 0
    ours = _our_addresses()
    try:
        w3 = get_cold_w3()
    except Exception:
        return 0
    written = 0
    _tx_cache: dict = {}          # G4: tx_hash → (router, is_atlas, gas_gwei)
    for log in liq_logs:
        try:
            topics = log["topics"]
            if len(topics) < 4:
                continue
            mid = _market_id_hex(topics[1])
            caller = _topic_addr(topics[2])
            borrower = _topic_addr(topics[3])
            block = int(log.get("blockNumber", 0) or 0)
            key = (borrower.lower(), block)
            if key in _missed_logged:
                continue
            if caller.lower() in ours:
                continue          # наш собственный файр — он в executions
            data = log.get("data")
            if isinstance(data, str):
                data = bytes.fromhex(data[2:] if data.startswith("0x") else data)
            repaid_raw = int.from_bytes(bytes(data)[0:32], "big") if data and len(data) >= 32 else 0

            params = _market_params_any(mid, w3)
            if not params:
                continue
            loan_sym, loan_dec = _token_meta_for(params["loanToken"], w3)
            coll_sym, _coll_dec = _token_meta_for(params["collateralToken"], w3)
            lltv = int(params["lltv_wad"]) / 1e18
            bonus = _fetcher_mod._bonus_from_lltv(lltv)
            repaid_usd = (repaid_raw / (10 ** loan_dec)) * _fetcher_mod._loan_price_usd(loan_sym)
            premium_usd = repaid_usd * bonus

            # Почему мимо: цепочка ровно та, что решает судьбу шанса у нас в движке.
            coll_whitelisted = any(
                a.lower() == params["collateralToken"].lower()
                for a in config.COLLATERAL_WHITELIST)
            filter_reason = None
            if not coll_whitelisted:
                filter_reason = "collateral_not_whitelisted"
            elif repaid_usd and repaid_usd < float(getattr(config, "MORPHO_MIN_DEBT_USD", 200.0)):
                filter_reason = "below_min_debt"
            else:
                try:
                    # 15.10: та же проверка, что у гейта (таблица v5 при активном v5), — не статический
                    # config.has_any_swap_route: cbZEC писался no_swap_route, хотя гейт его пропускал.
                    from core.adapters.morpho_adapter import morpho_has_swap_route
                    if not morpho_has_swap_route(coll_sym, loan_sym):
                        filter_reason = "no_swap_route"
                except Exception:
                    pass

            watchlisted = False
            try:
                import workers.morpho_scan_worker as _feeder
                watchlisted = _feeder.is_watchlisted(borrower)
            except Exception:
                pass
            with _mb_lock:
                mapped = any(borrower in bs for bs in _market_borrowers.values())

            last_hf = last_liq_price = None
            try:
                from cache import morpho_record_cache as _mrec
                rec = _mrec.last_known(borrower) or {}   # BR12 (F16): и снятая эвикцией
                last_hf = rec.get("health_factor")
                last_liq_price = rec.get("liq_price")
                # MLB (09.11): пролив 08.11 — 635 промахов «mapped_not_watchlisted» ($91k), у всех liq_price в кэше:
                # позицию вычищают из вотчлиста после ликвидации раньше этой строки. Кэш знал → мы её вели.
                if not watchlisted and last_liq_price is not None:
                    watchlisted = True
            except Exception:
                pass

            # G4: кто НА САМОМ ДЕЛЕ забрал — роутер транзакции, а не солвер из лога.
            _tx_hash = log.get("transactionHash")
            if isinstance(_tx_hash, (bytes, bytearray)):
                _tx_hash = "0x" + bytes(_tx_hash).hex()
            router, is_atlas, gas_gwei = _tx_router_info(w3, _tx_hash, _tx_cache)
            if is_atlas is None:
                # BR5: tx не прочиталась. Адресный признак солвера авторитетен и без неё;
                # иначе — NULL («не проверено») и доразметка.
                from analysis.liquidation_call_monitor import is_atlas_capture as _is_atlas
                if _is_atlas(caller):
                    is_atlas = True
                else:
                    _atlas_recheck_stats["null_written"] += 1
                    _schedule_atlas_recheck(borrower, block, _tx_hash)

            db.insert_missed_liquidation({
                "borrower": borrower,
                "collateral_symbol": coll_sym,
                "debt_symbol": loan_sym,
                "debt_usd": repaid_usd or None,
                "liq_price": last_liq_price,
                "liq_block": block,
                # `competitor` = РОУТЕР (кто вошёл в Morpho), солвер — отдельной колонкой.
                # До G4 здесь был caller, и «18 конкурентов» на Base оказались солверами
                # внутри одного Atlas-аукциона. Фолбэк на caller — когда tx не прочиталась.
                "competitor": router or caller,
                "solver": caller,
                "competitor_gas_gwei": gas_gwei,
                "is_atlas": None if is_atlas is None else (1 if is_atlas else 0),
                "reason": ("watchlist_missed" if watchlisted
                           else ("mapped_not_watchlisted" if mapped else "not_discovered")),
                "estimated_profit_usd": premium_usd or None,
                "would_be_filtered": 1 if filter_reason else 0,
                "filter_reason": filter_reason,
                "reason_not_in_db": None if (watchlisted or mapped) else "not_in_scoping_map",
            })
            _missed_logged[key] = None
            if len(_missed_logged) > _MISSED_LOGGED_MAX:
                _missed_logged.popitem(last=False)
            written += 1
            print(f"[MORPHO_MISSED] {coll_sym}/{loan_sym} {borrower[:10]} repaid≈${repaid_usd:,.0f} "
                  f"premium≈${premium_usd:,.2f} by {(router or caller)[:10]}"
                  f"{' 🏛ATLAS' if is_atlas else (' ❓ATLAS' if is_atlas is None else '')}"
                  f"{f' solver={caller[:10]}' if router and router.lower() != caller.lower() else ''} "
                  f"block={block} "
                  f"({'filtered:' + filter_reason if filter_reason else 'ADDRESSABLE'}, "
                  f"hf_last={last_hf if last_hf is None else round(last_hf, 4)})")
        except Exception:
            continue
    return written


_stall = {"n": 0}


def _note_stall(e: Exception, from_block: int, head: int) -> None:
    """Курсор не сдвинулся. Раньше — молча (18.10 стоял 17 ч); печать на 1-м и каждом 20-м подряд."""
    _stall["n"] += 1
    n = _stall["n"]
    if n == 1 or n % 20 == 0:
        print(f"[MORPHO_DISCOVERY] getLogs не прошёл ×{n} подряд, курсор {from_block} "
              f"(отставание {head - from_block + 1} бл.): {type(e).__name__}: {str(e)[:160]}")


def morpho_discovery_worker() -> None:
    """Background daemon: authoritative Borrow-event discovery + Repay/Liquidate eviction."""
    morpho_addr = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    print(f"[MORPHO_DISCOVERY] started — polling Morpho core {morpho_addr[:10]}… every {_POLL_SEC:.0f}s")
    preload_scoping_snapshot()                       # WS: карта со снимка до первого цикла
    w3 = _get_logs_w3()
    try:
        last_block = max(0, w3.eth.block_number - _INITIAL_LOOKBACK)
    except Exception:
        last_block = 0

    while not KILL_EVENT.is_set():
        try:
            w3 = _get_logs_w3()
            if w3 is None:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue
            try:
                current = w3.eth.block_number
            except Exception:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue

            from_block = last_block + 1
            if from_block > current:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue
            to_block = min(from_block + _CHUNK_BLOCKS - 1, current)

            borrow_cands: dict[str, set] = {}
            evict_cands: dict[str, set] = {}
            liq_logs: list = []          # P1-1: сырые Liquidate-логи → missed_liquidations
            advanced = True

            # ── Borrow (discovery) ──────────────────────────────────────────────────
            try:
                _acquire_slot()
                logs = w3.eth.get_logs({
                    "address": morpho_addr, "topics": [_BORROW_TOPIC],
                    "fromBlock": from_block, "toBlock": to_block,
                })
                for log in logs:
                    try:
                        topics = log["topics"]
                        if len(topics) < 3:
                            continue
                        mid = _market_id_hex(topics[1])
                        borrower = _topic_addr(topics[2])
                        borrow_cands.setdefault(mid, set()).add(borrower)
                    except Exception:
                        pass
            except Exception as e:
                if _on_429(e):
                    w3 = _get_logs_w3()
                advanced = False  # don't advance the cursor — retry this range next cycle
                _note_stall(e, from_block, current)

            # ── Repay + Liquidate (eviction candidates: topic[3] = borrower) ─────────
            if advanced:
                for topic in (_REPAY_TOPIC, _LIQUIDATE_TOPIC):
                    try:
                        _acquire_slot()
                        logs = w3.eth.get_logs({
                            "address": morpho_addr, "topics": [topic],
                            "fromBlock": from_block, "toBlock": to_block,
                        })
                        for log in logs:
                            try:
                                topics = log["topics"]
                                if len(topics) < 4:
                                    continue
                                mid = _market_id_hex(topics[1])
                                borrower = _topic_addr(topics[3])
                                evict_cands.setdefault(mid, set()).add(borrower)
                                if topic == _LIQUIDATE_TOPIC:
                                    liq_logs.append(log)
                            except Exception:
                                pass
                    except Exception as e:
                        if _on_429(e):
                            w3 = _get_logs_w3()
                        advanced = False
                        _note_stall(e, from_block, current)

            if not advanced:
                if KILL_EVENT.wait(_POLL_SEC):
                    break
                continue

            # ── resolve markets, scope to tracked (whitelisted), then census / evict ──
            all_mids = set(borrow_cands) | set(evict_cands)
            tracked = _resolve_and_register_markets(all_mids, get_cold_w3()) if all_mids else set()

            borrow_scoped = {mid: bs for mid, bs in borrow_cands.items() if mid in tracked}
            evict_scoped = {mid: bs for mid, bs in evict_cands.items() if mid in tracked}

            # P1-1: промахи пишем ДО эвикшена — заёмщика вот-вот выселят из вотчлиста, а
            # строка промаха должна успеть зафиксировать, был ли он там в момент события.
            # Scope НЕ ограничен tracked-рынками: чужой коллатераль — тоже деньги мимо кассы,
            # и понять, сколько именно, можно только посчитав его.
            _record_missed_liquidations(liq_logs)
            _run_atlas_rechecks()        # BR5: доразметка NULL, если флаг включён

            added = _filter_and_upsert(borrow_scoped)
            evicted = _evict_closed(evict_scoped)
            if added or evicted:
                print(f"[MORPHO_DISCOVERY] +{added} borrowers, evicted={evicted} "
                      f"(blocks {from_block}–{to_block})")

            last_block = to_block
            _stall["n"] = 0
            _progress.mark("discovery")
            save_scoping_snapshot()                  # WS: раз в MORPHO_WARM_START_SAVE_SEC

        except Exception as e:
            print(f"[MORPHO_DISCOVERY] loop error: {e}")

        if KILL_EVENT.wait(_POLL_SEC):
            break


# ── (2) Deep eth_getLogs backfill — full-history backstop when blue-api unavailable ──────
_BACKFILL_BLOCK_KEY = "morpho_deep_backfill_block"
_BACKFILL_DONE_KEY = "morpho_deep_backfill_done"
_BACKFILL_SAVE_EVERY = 50       # chunks between progress flush
_BACKFILL_FLUSH_MARKETS = 40    # resolve+census when this many candidate markets accumulate


def morpho_deep_backfill_worker() -> None:
    """One-off full-history Borrow scan (MORPHO_DEPLOY_BLOCK → head), progress-saved, LOW RPC
    priority so it never starves the live poller. Finds every historical borrower, keeps only
    those with CURRENT debt (active_borrowers filter). Skipped when a healthy census already
    exists (blue-api seeded), when already complete, or when MORPHO_DEPLOY_BLOCK is unknown
    (0) — scanning from genesis is prohibitive, so it gracefully no-ops (plan §3.8 backstop)."""
    if not getattr(config, "MORPHO_DEEP_BACKFILL_ENABLED", True):
        return
    if db.get_scanner_state(_BACKFILL_DONE_KEY) == "1":
        print("[MORPHO_BACKFILL] already complete — skipping")
        return
    deploy_block = int(getattr(config, "MORPHO_DEPLOY_BLOCK", 0) or 0)
    if deploy_block <= 0:
        print("[MORPHO_BACKFILL] MORPHO_DEPLOY_BLOCK unknown (0) — skipping (blue-api/poller cover discovery)")
        return
    try:
        census = db.count_protocol_borrowers("morpho")
    except Exception:
        census = 0
    if census >= int(getattr(config, "MORPHO_DEEP_BACKFILL_MIN_CENSUS", 500)):
        print(f"[MORPHO_BACKFILL] census={census} already healthy → backfill not needed")
        return

    start = int(db.get_scanner_state(_BACKFILL_BLOCK_KEY) or deploy_block)
    w3 = _get_logs_w3()
    try:
        head = w3.eth.block_number
    except Exception:
        print("[MORPHO_BACKFILL] head block unavailable — aborting")
        return
    morpho_addr = Web3.to_checksum_address(config.MORPHO_BLUE_ADDRESS)
    print(f"[MORPHO_BACKFILL] start — block {start} → head {head} "
          f"(~{max(0, head - start) // 1_000_000}M blocks, LOW priority)")

    cands: dict[str, set] = {}
    from_block = start
    chunks = 0
    while from_block <= head and not KILL_EVENT.is_set():
        to_block = min(from_block + _CHUNK_BLOCKS - 1, head)
        try:
            _acquire_slot_low()
            logs = w3.eth.get_logs({
                "address": morpho_addr, "topics": [_BORROW_TOPIC],
                "fromBlock": from_block, "toBlock": to_block,
            })
            for log in logs:
                try:
                    topics = log["topics"]
                    if len(topics) < 3:
                        continue
                    cands.setdefault(_market_id_hex(topics[1]), set()).add(_topic_addr(topics[2]))
                except Exception:
                    pass
        except Exception as e:
            if _on_429(e):
                w3 = _get_logs_w3()
            if KILL_EVENT.wait(2.0):
                break
            continue  # retry same range

        from_block = to_block + 1
        chunks += 1
        if len(cands) >= _BACKFILL_FLUSH_MARKETS or chunks % _BACKFILL_SAVE_EVERY == 0:
            tracked = _resolve_and_register_markets(set(cands), get_cold_w3())
            scoped = {mid: bs for mid, bs in cands.items() if mid in tracked}
            added = _filter_and_upsert(scoped)
            cands = {}
            try:
                db.set_scanner_state(_BACKFILL_BLOCK_KEY, str(from_block))
            except Exception:
                pass
            if added:
                print(f"[MORPHO_BACKFILL] block {from_block}/{head} (+{added} active borrowers)")

    if cands:
        tracked = _resolve_and_register_markets(set(cands), get_cold_w3())
        _filter_and_upsert({mid: bs for mid, bs in cands.items() if mid in tracked})
    if from_block > head and not KILL_EVENT.is_set():
        try:
            db.set_scanner_state(_BACKFILL_DONE_KEY, "1")
        except Exception:
            pass
        print(f"[MORPHO_BACKFILL] COMPLETE — scanned to head {head}")
