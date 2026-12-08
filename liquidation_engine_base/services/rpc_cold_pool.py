"""
RPC Cold Pool — thread-safe provider pool for multicall/eth_call cold workers.

Provider roles (Base, live-tested 2026-08-11/12 — Phase 6.5 RPC map, replaces the
stale Arbitrum-era 2026-06-03 roster this file carried since the fork):
  - COLD/CALL (eth_call, multicall3, 19 провайдеров, все MC×100/×50 подтверждены
    живьём — см. _PROVIDER_DEFS ниже для полного порядка и latency каждого)
  - LOGS (eth_getLogs ONLY): rpc_logs_pool.py — отдельный пул
  - EXEC (sendRawTransaction): sniper_broadcast — отдельный race-пул
  - Alchemy (единственный платный провайдер) НЕ в этом пуле намеренно — он
    заведён под три конкретные роли (RPC_RECEIPT / WS_ORACLE /
    RPC_FLASHBLOCKS_PRECONF_WS), не под общий cold-fallback (user decision
    2026-08-11).

Split (unchanged since 2026-04-10, Arbitrum era):
  - rpc_cold_pool: ТОЛЬКО multicall3/eth_call (hf_batch, position_breakdown, gas, dex_liquidity)
  - rpc_logs_pool: ТОЛЬКО eth_getLogs (aave_event_listener, aave_state_listener, oracle_tx_worker)

Usage in multicall/eth_call workers (unchanged API):
    from services.rpc_cold_pool import get_cold_w3, on_cold_429
    w3 = get_cold_w3()
    ...
    except Exception as e:
        if on_cold_429(e): w3 = get_cold_w3()  # rotate + get new instance

Usage in getLogs workers — use rpc_logs_pool instead:
    from services.rpc_logs_pool import get_logs_w3, on_logs_429, acquire_logs_slot
"""

import threading
import time as _time

from web3 import Web3

from services.url_mask import mask_urls as _mask_urls  # R7: ключи провайдеров не в лог
import config
from services import rpc_tiers as _tiers  # KT (02.11): ключи — только запас

_lock = threading.Lock()

# ── Rate limiter — prevents 429 cascade on free RPCs ──────────────────────
# Serializes cold-pool callers at ≤8 req/s (125ms between calls).
# Uses a separate lock so sleep doesn't block provider-selection logic.

_rate_lock = threading.Lock()
_last_call_ts: float = 0.0
_MIN_CALL_INTERVAL: float = 1.0 / 3.0   # 333ms → 3 req/s (arb1 free CDN — aggressive rate causes 429)

# ── Global RPC call throttle — actual eth_call / getLogs slots ────────────
# FIX-S1: get_cold_w3() rate limiter only throttles provider *selection* (rare),
# not the actual eth_call/getLogs made through the returned w3.
# acquire_cold_slot() fills that gap — called by every cold-path worker before
# each real RPC call, enforcing a shared 3 req/s budget across ALL callers.
# FIX-S2 (2026-04-06): reduced from 8→3 req/s — arb1 free CDN repeatedly 429d
# at 8 req/s during cascade recovery; 3 req/s matches _MIN_CALL_INTERVAL.
_slot_lock = threading.Lock()
_last_slot_ts: float = 0.0
_SLOT_INTERVAL: float = 1.0 / 3.0       # 333ms → 3 req/s global cap
# FIX-S3 (2026-04-06): 3→2 req/s — arb1 CDN rate window is longer than 60s cooldown
# FIX-S4 (2026-04-10): 2→1 req/s — arb1 still 429s at 2 req/s
# FIX-S5 (2026-04-11): 1→2 req/s — 1 req/s caused 30-36% watchlist stale (10+ workers
# sharing one slot; position_refresh cycle taking 10+ min instead of ~300s).
# arb1 now in 120s cooldown on first 429 → falls back to Ankr/Pocket immediately.
# B-3 (2026-05-23): 2→3 req/s. Live Ohio logs showed 14-33% stale positions with
# 2 req/s + 1100+ watchlist. Coupled with C-2 (_NEAR_SCAN_HF 2.0→1.40 reduces queue
# pressure ~3×), 3 req/s should bring stale rate <5%. If arb1 429s — falls back to
# Ankr/Pocket/publicnode via _on_cold_429() rotation. Monitor and revert if 429 storm.

# ── Provider registry ──────────────────────────────────────────────────────

# Cooldown period after a provider error (seconds).
# During cooldown the provider is skipped; traffic goes to next healthy one.
COOLDOWN_SEC: int = 60

# Auth failure cooldown: 401 means the API key is expired/revoked — not a transient error.
# 1800s (30 min) prevents hammering a dead key every 60s while other providers handle load.
_AUTH_COOLDOWN_SEC: int = 1800

# Per-provider extended cooldown for providers with long rate-limit windows.
# base.org's public CDN uses a sliding window > 60s (same behaviour arb1 had on
# Arbitrum) — give it 120s to fully recover.
_EXTENDED_COOLDOWN: dict = {"base.org": 120}


class _Provider:
    __slots__ = (
        "name", "url", "w3", "errors", "cooldown_until",
        "total_errors", "total_requests", "total_ok", "total_latency_sec",
    )

    def __init__(self, name: str, url: str):
        self.name              = name
        self.url               = url
        self.w3                = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 15}))
        self.errors            = 0
        self.cooldown_until    = 0.0
        self.total_errors      = 0
        self.total_requests    = 0
        self.total_ok          = 0
        self.total_latency_sec = 0.0

    @property
    def is_available(self) -> bool:
        return _time.time() >= self.cooldown_until

    # R-4 (Audit57): score-based provider quality tracking (symmetric with rpc_logs_pool).
    # Formula: 60% success_rate + 40% latency_score. Untested → 0.5 (neutral).
    # Used by get_provider_status() for /rpc TG command — not yet used for selection
    # (cold_pool keeps priority-first selection; score is observability-only for now).
    @property
    def score(self) -> float:
        if self.total_ok == 0:
            return 0.5
        success_rate = self.total_ok / max(self.total_requests, 1)
        avg_lat      = self.total_latency_sec / self.total_ok
        lat_score    = max(0.0, 1.0 - (avg_lat - 0.1) / 1.9)
        return round(success_rate * 0.6 + lat_score * 0.4, 3)

    def mark_error(self):
        self.errors += 1
        self.total_errors += 1
        cd = _EXTENDED_COOLDOWN.get(self.name, COOLDOWN_SEC)
        self.cooldown_until = _time.time() + cd

    def mark_auth_error(self):
        """401 Unauthorized — API key expired/invalid. Long cooldown + TG alert."""
        self.errors       += 1
        self.total_errors += 1
        self.cooldown_until = _time.time() + _AUTH_COOLDOWN_SEC
        print(f"[RPC_COLD_POOL] ⚠️  AUTH/QUOTA: {self.name} — ключ отозван или квота выбрана "
              f"(401/402/-32005), кулдаун {_AUTH_COOLDOWN_SEC}s — ретраями не лечится")
        try:
            from tg import notifier as _notifier
            _notifier.notify_engine_error(
                "rpc_cold_pool",
                f"{self.name} 401 — API key expired/revoked ({_AUTH_COOLDOWN_SEC}s cooldown). Check API key.",
            )
        except Exception:
            pass

    def mark_ok(self, latency_sec: float = 0.0):
        self.errors            = 0
        self.cooldown_until    = 0.0
        self.total_ok         += 1
        self.total_latency_sec += latency_sec

    @property
    def host(self) -> str:
        return self.url.split("//")[-1].split("/")[0][:40]


# Build provider list from config — filter out empty URLs.
# Order = priority: best latency/reliability first among live-verified free
# providers. Always search from index 0 (FIX-C1, unchanged from Arbitrum era —
# this pool never sticks to a paid/secondary provider after a cascade clears).
# Composed 2026-08-11/12 (Phase 6.5) from scripts/rpc_stress_test.py --http-only,
# live against Base — every entry below has a real MC×100/latency result, not a
# port of the Arbitrum roster. 2026-08-12: most v3 (Arbitrum) keyed accounts
# turned out to be account-level, not chain-scoped — same key, /base/ URL
# segment, no new signup (see config.py comments per provider + RPC_MAP_BASE.md).
# 2026-08-12, полная ревалидация из реального us-east-1 (RPC_MAP_BASE.md §2.5-2.6):
# ДВА прогона — (a) direct на временном EC2, без ключей, только бесплатные
# provider'ы (низкий шум); (b) тот же скрипт локально через SSH SOCKS5-туннель
# на другой временный EC2 (ключи никогда не покидали машину, только трафик
# шёл через Virginia) — это единственный способ протестировать keyed-провайдеры
# без отправки .env на чужой хост. (b) добавляет ~600ms постоянного оверхеда
# туннеля на каждый провайдер одинаково, поэтому абсолютные числа непригодны,
# но относительный порядок между keyed-провайдерами в рамках (b) валиден.
# Топ-5 [1]-[5] — confirmed из (a), низкий шум. [6]-[8] и демоты ниже —
# relative ranking из (b). Lava — ПРОТИВОРЕЧИЕ между (a) [262-544ms, плохо] и
# (b) [640ms, в одном кластере с топ-5] — доверяем (a) как менее шумному
# методу, демотирована, см. rpc_protocol_pool.py и RPC_MAP_BASE.md §2.6 для
# полного разбора. dRPC-key — ранее предполагался "как free dRPC" (та же
# инфра), (b) это опровергает: 931ms, заметно хуже free dRPC's relative
# позиции — исправлено.
# 🔴 R8 RPC-ревизии (2026-09-27, docs/2026-09-27_RPC_REVISION.md): base.org был [1], а пул
# ищет ВСЕГДА с индекса 0 — весь его трафик шёл в base.org, чей лимит общий с
# mainnet-preconf. В режиме «только Morpho» пул зовут редко (dex_liquidity раз в 60 с,
# фолбэки uniswap/receipt), но в тот же лимит. Голова — бесключевые с MC×700 ✅ (probe 27.09),
# base.org — хвост. Мёртвые R3 из списка убраны (и так пусты).
_PROVIDER_DEFS: list[tuple[str, str]] = [
    ("publicnode",   config.RPC_PUBLICNODE),      # [1] без ключа, MC×700 88 мс, burst 10/10
    ("blastapi",     config.RPC_BLASTAPI),        # [2] без ключа, MC×700 82 мс, burst 10/10
    ("Tenderly",     config.RPC_TENDERLY),        # [3] без ключа; 429 под общей нагрузкой
    ("Chainstack",   config.RPC_CHAINSTACK),      # [4] ключ (квота общая с горячими ролями) — резерв
    ("dRPC",         config.RPC_DRPC),            # [6] без ключа; тяжёлые — 429
    ("GetBlock",     config.RPC_GETBLOCK),        # [7] ключ, квота плавает
    ("Infura",       config.RPC_INFURA),          # [8] ключ общий с v3 Ohio
    ("Infura-2",     config.RPC_INFURA_2),        # [8b] IK2 (30.10): второй ключ
    ("Infura-3",     config.RPC_INFURA_3),        # [8c] IK3 (02.11): третий ключ
    ("Zan",          config.RPC_ZAN),             # [9] ~1 с на вызов
    ("dRPC-key",     config.RPC_DRPC_KEY),        # [10] DT (25.10): бесплатный план, 429 под нагрузкой — хвост
    ("dRPC-key-2",   config.RPC_DRPC_KEY_2),      # [10b] IK2 (30.10): второй ключ
    ("base.org",     config.RPC_NATIVE),          # [11] лимит общий с mainnet-preconf — последним
]

_providers: list[_Provider] = [
    _Provider(name, url) for name, url in _PROVIDER_DEFS if url
]

# Current active index — used as starting point for search
_idx: int = 0


# ── Public API ─────────────────────────────────────────────────────────────

def get_cold_w3() -> Web3:
    """Return best available cold RPC Web3 instance.

    Enforces ≤3 req/s rate limit across all callers to prevent 429 cascades
    on free RPCs. Skips providers that are in cooldown. If ALL providers are
    in cooldown, adds 5s extra backoff (FIX-R3) to prevent hammering cooled
    providers — reduces requests from 180/cooldown to ~12/cooldown.
    """
    global _last_call_ts
    # Rate limit — serialize callers at 3 req/s. Sleep inside lock so threads
    # queue up in order rather than stampeding after sleep.
    with _rate_lock:
        now = _time.time()
        wait = _last_call_ts + _MIN_CALL_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
        _last_call_ts = _time.time()

    global _idx
    _all_cooled = False
    _result_w3: Web3

    with _lock:
        if not _providers:
            raise RuntimeError("[RPC_COLD_POOL] no cold providers configured")

        n = len(_providers)

        if _tiers.enabled():
            # KT (02.11): бесключевые по порядку → ключ по остатку бюджета → base.org.
            # Было: Chainstack [4] шёл раньше dRPC/Infura, base.org (общий лимит с preconf) — после ключей.
            pick = _tiers.choose([p.url for p in _providers], [p.is_available for p in _providers])
            if pick is not None:
                _idx = pick
                _providers[pick].total_requests += 1
                return _providers[pick].w3

        # FIX-C1 (2026-04-06): always search from index 0 — prefer highest-priority (free) provider.
        # БЫЛО: search from _idx → pool "stuck" on Alchemy-cold after any cascade → 12M CU/day drain.
        # СТАЛО: always try base.org first; fall through to paid only if all free providers are cooled.
        for candidate in range(n):
            p = _providers[candidate]
            if p.is_available:
                _idx = candidate
                p.total_requests += 1
                return p.w3

        # All in cooldown — pick the one whose cooldown expires soonest.
        # FIX-R3 (updated): sleep until soonest cooldown actually expires (capped at 30s).
        # Old: fixed 5s sleep → returned provider still in cooldown → immediate 429 → cascade loop.
        # New: sleep remaining_time+1s so provider CDN has actually recovered before we retry.
        best = min(range(n), key=lambda i: _providers[i].cooldown_until)
        _idx = best
        p = _providers[best]
        p.total_requests += 1
        _all_cooled = True
        remaining = max(0.0, p.cooldown_until - _time.time())
        backoff = min(remaining + 1.0, 30.0)
        print(f"[RPC_COLD_POOL] all providers in cooldown — using {p.name} "
              f"(cooldown expires in {remaining:.0f}s) — backing off {backoff:.0f}s")
        _result_w3 = p.w3

    if _all_cooled:
        _time.sleep(backoff)  # FIX-R3 updated: wait for actual cooldown expiry (max 30s)

    return _result_w3



# P3 (разбор пролива 2026-08-28): исчерпанная КВОТА — не «икота» на 60 секунд.
# За 3 часа 28.08 пул собрал ≈950 ошибок, из них 58 × HTTP 402 «Out of CU» (GetBlock) и
# 24 × 402 (BlockPI) — то есть каждые 60с провайдер, у которого кончились деньги, снова
# получал траффик, снова отказывал и снова уводил вызов в ротацию. Квота чинится
# пополнением, а не ретраем: 402 / «Out of CU» / monthly-quota (-32005) / «API key
# disabled» получают тот же длинный кулдаун, что и 401.
_QUOTA_MARKERS = (
    "402", "Payment Required", "Out of CU", "out of cu",
    "-32005", "32005", "monthly quota", "quota limit", "API key disabled",
)


def _is_quota_or_auth_error(msg: str) -> bool:
    if "401" in msg or (("Unauthorized" in msg or "401 Client" in msg) and "ankr" in msg.lower()):
        return True
    return any(m in msg for m in _QUOTA_MARKERS)

def on_cold_429(exc: Exception) -> bool:
    """Call from cold worker exception handlers.

    If the error looks like a rate-limit or provider issue (429, 413, -32001,
    wrong json-rpc), marks the current provider with a cooldown and rotates
    to the next healthy one.

    Returns True if rotated — caller should reassign ``w3 = get_cold_w3()``
    and reinitialize any dependent objects.
    """
    global _idx
    msg = str(exc)
    should_rotate = (
        "429" in msg
        or "Too Many Requests" in msg
        or "402" in msg
        or "Payment Required" in msg
        or "413" in msg
        or "32001" in msg
        or "32003" in msg  # QuickNode: daily request limit reached
        or "wrong json-rpc" in msg
        or "403" in msg
        or "Forbidden" in msg
        or "Unauthorized" in msg   # Ankr/others: auth required (key missing or expired)
        or "Server Error" in msg   # HTTP 5xx (502/503/504/521) — provider down/overloaded
        # FIX-C2: connection/DNS errors → cooldown provider, rotate to next
        or "NameResolutionError" in msg
        or "Failed to resolve" in msg
        or "Max retries exceeded" in msg
        or "ConnectionError" in msg
        or "RemoteDisconnected" in msg
        or "timeout" in msg.lower()
        or "too heavy" in msg.lower()   # -32000: free RPCs (Pocket/publicnode/1rpc) reject Aave multicall complexity
        or "32000" in msg               # generic -32000 node execution error → rotate to capable provider
        # BUG-89: RPC returns b'\x00' (single-byte garbage) for aggregate3() instead of valid ABI data.
        # Occurs when provider hits eth_call gas/rate limits and returns a minimal error response.
        # The decode error message contains the raw return data — detect and rotate to a clean provider.
        or "return data: b'\\x00'" in msg
        or "return data: b''" in msg
        or "malformed_multicall_response" in msg  # raised explicitly by aave_positions_fetcher
    )
    if not should_rotate:
        return False

    # 401 = key expired/revoked, 402/-32005 = квота выбрана — длинный кулдаун, не 60с
    is_auth_error = _is_quota_or_auth_error(msg)

    with _lock:
        if not _providers:
            return False

        old_p = _providers[_idx]
        if is_auth_error:
            old_p.mark_auth_error()
        else:
            old_p.mark_error()

        # Find next available provider
        n = len(_providers)
        new_idx = _idx
        for offset in range(1, n):
            candidate = (_idx + offset) % n
            if _providers[candidate].is_available:
                new_idx = candidate
                break
        else:
            # All in cooldown — move to next in ring anyway
            new_idx = (_idx + 1) % n

        new_p = _providers[new_idx]
        _idx = new_idx

        reason = msg[:40]
        actual_cd = _AUTH_COOLDOWN_SEC if is_auth_error else _EXTENDED_COOLDOWN.get(old_p.name, COOLDOWN_SEC)
        print(f"[RPC_COLD_POOL] {old_p.name} error ({_mask_urls(reason)}) — "
              f"cooldown {actual_cd}s — switching to {new_p.name} "
              f"({new_idx + 1}/{n})")
    return True


def acquire_cold_slot() -> None:
    """Throttle actual cold RPC calls to ≤8 req/s globally across all workers.

    Call immediately before every eth_call / getLogs / eth_gasPrice made
    through a cold pool w3 instance. Works by serializing callers through a
    shared 125ms token interval — sleeps only as long as needed.
    """
    global _last_slot_ts
    with _slot_lock:
        now = _time.time()
        wait = _last_slot_ts + _SLOT_INTERVAL - now
        if wait > 0.0:
            _time.sleep(wait)
        _last_slot_ts = _time.time()


def mark_cold_ok():
    """Call after a successful cold RPC request to clear error state."""
    with _lock:
        if _providers:
            _providers[_idx].mark_ok()


def get_provider_status() -> list[dict]:
    """Return status of all cold providers (for TG debug/logging).

    Returns list of dicts with keys: name, host, available, errors,
    total_errors, total_requests, total_ok, score, cooldown_remaining_sec.
    """
    now = _time.time()
    with _lock:
        result = []
        for i, p in enumerate(_providers):
            cd_remaining = max(0, p.cooldown_until - now)
            result.append({
                "name": p.name,
                "host": p.host,
                "active": i == _idx,
                "available": p.is_available,
                "errors": p.errors,
                "total_errors": p.total_errors,
                "total_requests": p.total_requests,
                "total_ok": p.total_ok,
                "score": p.score,
                "cooldown_remaining_sec": round(cd_remaining, 1),
            })
        return result


def get_provider_count() -> int:
    """Return number of configured cold providers."""
    return len(_providers)


def log_provider_map():
    """Print provider role map at startup."""
    print("[RPC_COLD_POOL] ── Cold Provider Map ──")
    for i, p in enumerate(_providers):
        marker = " ← active" if i == _idx else ""
        print(f"  [{i + 1}] {p.name:12s} {p.host}{marker}")
    if not _providers:
        print("  (no cold providers configured!)")
    slot_rps = round(1.0 / _SLOT_INTERVAL)
    print(f"[RPC_COLD_POOL] slot={slot_rps}req/s | cooldown={COOLDOWN_SEC}s (base.org={_EXTENDED_COOLDOWN.get('base.org', COOLDOWN_SEC)}s, auth401={_AUTH_COOLDOWN_SEC}s) | providers={len(_providers)} | multicall-only (getLogs → rpc_logs_pool)")
