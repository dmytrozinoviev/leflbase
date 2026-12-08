import threading
import time

_exec_lock = threading.Lock()
active_liquidations = set()
# Правка 2 (claim-leak #3, 2026-05-30): per-claim timestamp so a stale claim that
# never reached the receipt path (e.g. _do thread died before _submit_receipt) can be
# evicted by a watchdog. borrower -> ts of when the claim was taken.
_claim_ts: dict[str, float] = {}


def mark_executing(borrower):
    with _exec_lock:
        active_liquidations.add(borrower)
        _claim_ts[borrower] = time.time()


def is_executing(borrower):
    with _exec_lock:
        return borrower in active_liquidations


def clear_execution(borrower):
    with _exec_lock:
        active_liquidations.discard(borrower)
        _claim_ts.pop(borrower, None)


def is_any_executing() -> bool:
    """Return True if any liquidation is currently in-flight.

    Used by arb_executor to guard against nonce conflicts: arb TX is skipped
    when a liquidation is actively executing (shared nonce pool).
    """
    with _exec_lock:
        return bool(active_liquidations)


def try_claim(borrower: str) -> bool:
    """Atomically claim a borrower for execution. Returns True if claim succeeded,
    False if already in-flight (another path got there first).

    FIX-3 (2026-05-23) / BUG-PROLIV-1: replaces the racey
        if is_executing(borrower): skip
        ... mark_executing(borrower)
    pattern. Without atomic check+set, two paths (sniper_loop main + fast lane + predictive)
    can pass is_executing()=False, then both proceed to allocate_nonce → double fire on the
    same borrower with different nonces. Observed in PROLIV logs 18:46:28 (0xb1E28C67 ×4)
    and 20:32:14 (0xc376147C sniper_loop + predictive in same second).
    """
    with _exec_lock:
        if borrower in active_liquidations:
            return False
        active_liquidations.add(borrower)
        _claim_ts[borrower] = time.time()
        return True


def evict_stale_claims(max_age_sec: float = 90.0) -> list[str]:
    """Watchdog: free claims older than max_age_sec that never reached the receipt path.

    Правка 2 (claim-leak #3, 2026-05-30): backstop for the case where _fire_async/_do
    raised before _submit_receipt handed ownership to receipt_collector. Without this,
    such a borrower stays in active_liquidations forever (is_executing==True) → silently
    un-liquidatable until process restart, since there is no other TTL on the claim set.

    max_age_sec must be safely larger than a real in-flight fire: TX_DEADLINE (30s) +
    receipt wait/timeout (~5s) + classify/DB. Default 90s leaves wide margin so a normal
    in-flight liquidation is never evicted mid-flight.

    Returns the list of evicted borrowers (for logging by the caller). Does NOT touch the
    nonce — a leaked claim from vector B already had its TX broadcast (nonce consumed), and
    the pre-broadcast vector A is handled by reset_nonce in _try_execute_aio's except (Правка 1).
    """
    now = time.time()
    with _exec_lock:
        stale = [b for b, ts in _claim_ts.items() if now - ts >= max_age_sec]
        for b in stale:
            active_liquidations.discard(b)
            _claim_ts.pop(b, None)
    return stale


# ── Per-borrower contract-revert blacklist (FIX-3 follow-up for BUG-AUDIT-C) ────
# When a borrower keeps reverting with a CONTRACT-LEVEL error (0xb629b0e4 etc.),
# Aave is liquidatable but our contract guard fails. No amount of retrying helps.
# Block the borrower for a longer period to stop nonce burn.
_CONTRACT_REVERT_THRESHOLD: int = 3       # consecutive reverts before block
_CONTRACT_REVERT_BLOCK_SEC: float = 1800.0  # 30 min — long enough to let position partial-liq elsewhere
# OOG in inner swap call (e.g. USDC/LUSD pool with fragmented ticks) is unfixable
# without a contract change — block for 24h to stop nonce burn.
_OOG_BLOCK_SEC: float = 86400.0
# FIX-PROLIV-DIAG-3 (2026-05-23): not_liquidatable revert threshold.
# 0x006C6daF wstETH/WETH стрельнули 6 раз за 8 мин в проливе, все REVERT
# not_liquidatable (oracle race / cache_drift). Cooldown 10s после revert
# слишком короткий — даём позиции 5 минут отдохнуть.
_NOT_LIQ_THRESHOLD: int = 4               # consecutive not_liquidatable reverts before block
_NOT_LIQ_BLOCK_SEC: float = 300.0         # 5 min — long enough for oracle/cache to settle
_NOT_LIQ_DECAY_SEC: float = 60.0          # reset counter if no revert within this window
# ZOMBIE-FIX-A (2026-05-24): long-window zombie detector. Дополнение к short-window выше.
# Кейс: 0x006C6daF wstETH/WETH ревертит 1-2 раза в час (NOT chain) — short-window
# threshold=4 за 60s никогда не сработает. Но за сутки накапливается 5-10+ revert =
# хронический cache_drift zombie. Long-window blocks 6h после 3 reverts/24h.
# Используется ТОТ ЖЕ _contract_revert_blocked_until для единой точки проверки.
_NOT_LIQ_LONG_THRESHOLD: int = 3          # 3+ not_liquidatable reverts
_NOT_LIQ_LONG_WINDOW_SEC: float = 86400.0 # за 24h
_NOT_LIQ_LONG_BLOCK_SEC: float = 21600.0  # 6h block
# P1 (proliv 2026-05-28): inclusion<0 fast-trip. A not_liquidatable revert with
# inclusion_ms<0 means our TX landed in a block BEFORE the oracle update — a quick
# retry can't fix it (the oracle still reads stale). 7/11 proliv reverts were inclusion<0;
# the 10s cooldown expired (17-44s gaps) and the SAME borrower re-fired still landing early.
# Trip a dedicated short block after 2 such reverts: long enough to skip the oracle-race
# burst (~2-3 rounds), short enough to re-engage if the price keeps dropping.
_NOT_LIQ_INCL_THRESHOLD: int = 2          # consecutive inclusion<0 reverts before block
_NOT_LIQ_INCL_BLOCK_SEC: float = 60.0     # short block — burst suppression, not a 5-min lockout
_NOT_LIQ_INCL_DECAY_SEC: float = 90.0     # reset inclusion counter if no inclusion<0 revert within
_contract_revert_lock = threading.Lock()
_contract_revert_count: dict[str, int] = {}     # borrower -> count
_contract_revert_blocked_until: dict[str, float] = {}  # borrower -> ts
_not_liq_count: dict[str, int] = {}             # borrower -> count
_not_liq_last_ts: dict[str, float] = {}         # borrower -> last revert ts
_not_liq_long_history: dict[str, list[float]] = {}  # borrower -> [ts1, ts2, ...] last 24h
_not_liq_incl_count: dict[str, int] = {}        # borrower -> consecutive inclusion<0 count
_not_liq_incl_last_ts: dict[str, float] = {}    # borrower -> last inclusion<0 revert ts
# GATE 0 #1 (audit 2026-05-30): category of the CURRENT block, so the deep-liquidation
# escape hatch can override ONLY technical (not_liq) blocks — never structural ones
# (swap_oog / repeated contract reverts, which a deeper HF cannot fix) and never a fresh
# inclusion<0 block ("landing too early" — a deeper cache HF doesn't prove on-chain inclusion).
#   "structural" → never overridable;  "not_liq" → overridable when deep+profitable;
#   "incl"       → never overridable (set when the inclusion<0 fast-trip fires).
_block_category: dict[str, str] = {}            # borrower -> "structural" | "not_liq" | "incl"
_deep_override_last: dict[str, float] = {}      # borrower -> ts of last consumed deep-override
_DEEP_OVERRIDE_COOLDOWN_SEC: float = 30.0       # at most one override fire per borrower per 30s


def record_contract_revert(borrower: str, selector: str = "", block_sec: float | None = None) -> bool:
    """Record one contract-level revert for borrower. Returns True if just tripped the block.

    Called by receipt_collector when revert_category == 'revert' (not 'not_liquidatable',
    not 'competitor', not 'slippage'). Selector is logged but counter is per-borrower
    regardless of which selector — repeated different-selector reverts are also blocked.

    block_sec overrides _CONTRACT_REVERT_BLOCK_SEC (e.g. pass _OOG_BLOCK_SEC=86400 for
    swap_oog reverts which are structurally unfixable without a contract change).
    """
    _duration = block_sec if block_sec is not None else _CONTRACT_REVERT_BLOCK_SEC
    now = time.time()
    with _contract_revert_lock:
        n = _contract_revert_count.get(borrower, 0) + 1
        _contract_revert_count[borrower] = n
        if n >= _CONTRACT_REVERT_THRESHOLD:
            _contract_revert_blocked_until[borrower] = now + _duration
            _block_category[borrower] = "structural"  # GATE 0 #1: never deep-overridable
            _contract_revert_count[borrower] = 0  # reset counter — restart on next unblock
            return True
    return False


def is_contract_revert_blocked(borrower: str) -> bool:
    """True if borrower is currently under contract-revert block."""
    with _contract_revert_lock:
        until = _contract_revert_blocked_until.get(borrower, 0.0)
        if until == 0.0:
            return False
        if time.time() >= until:
            _contract_revert_blocked_until.pop(borrower, None)
            return False
        return True


def block_borrower_immediately(borrower: str, block_sec: float) -> None:
    """Immediately block a borrower for block_sec seconds (no threshold needed).

    Used for structurally unfixable reverts (e.g. swap_oog) where one occurrence
    is conclusive evidence — bypasses the _CONTRACT_REVERT_THRESHOLD count.
    """
    with _contract_revert_lock:
        _contract_revert_blocked_until[borrower] = time.time() + block_sec
        _block_category[borrower] = "structural"  # GATE 0 #1: swap_oog etc. — never deep-overridable
        _contract_revert_count[borrower] = 0


def clear_contract_revert(borrower: str) -> None:
    """Clear contract-revert state for borrower (called on successful fill)."""
    with _contract_revert_lock:
        _contract_revert_count.pop(borrower, None)
        _contract_revert_blocked_until.pop(borrower, None)
        _not_liq_count.pop(borrower, None)
        _not_liq_last_ts.pop(borrower, None)
        _not_liq_long_history.pop(borrower, None)  # ZOMBIE-FIX-A
        _not_liq_incl_count.pop(borrower, None)     # P1
        _not_liq_incl_last_ts.pop(borrower, None)   # P1
        _block_category.pop(borrower, None)         # GATE 0 #1
        _deep_override_last.pop(borrower, None)     # GATE 0 #1


def record_not_liquidatable_revert(borrower: str, inclusion_ms: float | None = None) -> bool:
    """Record one `not_liquidatable` revert for borrower. Returns True if just tripped the block.

    P1 (proliv 2026-05-28): pass inclusion_ms — when <0 (TX landed before the oracle update
    block), trip a dedicated short block after _NOT_LIQ_INCL_THRESHOLD such reverts. This is
    a separate, faster path than the 4/60s short-window below, because inclusion<0 is an
    unambiguous "fired too early" signal that a quick retry cannot fix.

    FIX-PROLIV-DIAG-3 (2026-05-23): not_liquidatable обычно = oracle race / cache drift.
    Cooldown 10s после revert слишком короткий когда позиция системно ловится oracle race
    (0x006C6daF wstETH/WETH 6 раз за 8 мин в проливе). После _NOT_LIQ_THRESHOLD ревертов
    подряд блокируем borrower на _NOT_LIQ_BLOCK_SEC = 5 min — даём oracle/cache settle.

    Счётчик сбрасывается если между ревертами прошло > _NOT_LIQ_DECAY_SEC секунд
    (60s) — иначе позиция, которая забралась один раз за 2 мин, никогда не сбросится.

    ZOMBIE-FIX-A (2026-05-24): дополнительно ведём long-window history (24h) для
    хронических zombies — borrowers которые reverts 1-2 раза в час и не попадают
    в short-window threshold. После _NOT_LIQ_LONG_THRESHOLD=3 reverts за 24h →
    _NOT_LIQ_LONG_BLOCK_SEC=6h block. Возвращает True если триггернулся ЛЮБОЙ
    из двух блоков (short OR long).
    """
    now = time.time()
    tripped_short = False
    tripped_long = False
    tripped_incl = False
    with _contract_revert_lock:
        # P1 INCLUSION<0 fast-trip: 2 reverts that landed before the oracle → 60s block.
        if inclusion_ms is not None and inclusion_ms < 0:
            _incl_last = _not_liq_incl_last_ts.get(borrower, 0.0)
            if _incl_last > 0 and (now - _incl_last) > _NOT_LIQ_INCL_DECAY_SEC:
                _incl_n = 1
            else:
                _incl_n = _not_liq_incl_count.get(borrower, 0) + 1
            _not_liq_incl_count[borrower] = _incl_n
            _not_liq_incl_last_ts[borrower] = now
            if _incl_n >= _NOT_LIQ_INCL_THRESHOLD:
                _incl_until = now + _NOT_LIQ_INCL_BLOCK_SEC
                if _incl_until > _contract_revert_blocked_until.get(borrower, 0.0):
                    _contract_revert_blocked_until[borrower] = _incl_until
                _not_liq_incl_count[borrower] = 0
                _not_liq_incl_last_ts.pop(borrower, None)
                tripped_incl = True

        # SHORT-WINDOW: 4 reverts за 60s decay
        last_ts = _not_liq_last_ts.get(borrower, 0.0)
        if last_ts > 0 and (now - last_ts) > _NOT_LIQ_DECAY_SEC:
            n = 1
        else:
            n = _not_liq_count.get(borrower, 0) + 1
        _not_liq_count[borrower] = n
        _not_liq_last_ts[borrower] = now
        if n >= _NOT_LIQ_THRESHOLD:
            _contract_revert_blocked_until[borrower] = now + _NOT_LIQ_BLOCK_SEC
            _not_liq_count[borrower] = 0
            _not_liq_last_ts.pop(borrower, None)
            tripped_short = True

        # ZOMBIE-FIX-A: LONG-WINDOW 3 reverts за 24h → 6h block
        history = _not_liq_long_history.get(borrower, [])
        # Evict timestamps older than 24h (also bound list size)
        history = [t for t in history if now - t < _NOT_LIQ_LONG_WINDOW_SEC]
        history.append(now)
        # P2-2 (2026-05-24): if history pruned to empty before append, borrower recovered
        # and key persists forever. We always append here so key stays while relevant.
        _not_liq_long_history[borrower] = history
        if len(history) >= _NOT_LIQ_LONG_THRESHOLD:
            # Не перезаписываем short-block если он уже длиннее
            existing_until = _contract_revert_blocked_until.get(borrower, 0.0)
            long_until = now + _NOT_LIQ_LONG_BLOCK_SEC
            if long_until > existing_until:
                _contract_revert_blocked_until[borrower] = long_until
            _not_liq_long_history.pop(borrower, None)
            tripped_long = True

        # GATE 0 #1: record block category for the deep-liquidation escape hatch.
        # inclusion<0 dominates — "landing too early" must NOT be deep-overridable even if a
        # not_liq short/long block also tripped on the same revert (incl runs first above and
        # pops its last_ts, so the category flag is the durable signal). Otherwise the block is
        # a plain technical not_liq block → overridable when the position is deep + profitable.
        if tripped_incl:
            _block_category[borrower] = "incl"
        elif tripped_short or tripped_long:
            _block_category[borrower] = "not_liq"

    return tripped_short or tripped_long or tripped_incl


def is_incl_blocked(borrower: str) -> bool:
    """True if borrower's current block is specifically an inclusion<0 oracle-race block.

    Used by Gate 0 to allow oracle_confirmed=True fires to bypass inclusion blocks:
    when oracle is already on-chain, TX cannot land before oracle → inclusion<0 impossible.
    """
    with _contract_revert_lock:
        until = _contract_revert_blocked_until.get(borrower, 0.0)
        if until == 0.0 or time.time() >= until:
            return False
        return _block_category.get(borrower, "") == "incl"


def try_deep_override(borrower: str) -> bool:
    """GATE 0 #1 deep-liquidation escape hatch.

    If `borrower` is currently under a TECHNICAL (not_liq) block, hasn't had a fresh
    inclusion<0 revert, and hasn't consumed an override in the last _DEEP_OVERRIDE_COOLDOWN_SEC,
    consume one override slot and return True (caller may fire past the block this tick).

    Returns False (block stays in force) when:
      • borrower is not actually blocked (nothing to override),
      • the block is structural (swap_oog / repeated contract reverts) — a deeper HF can't fix it,
      • the block is / was an inclusion<0 block, or a fresh inclusion<0 revert is within the
        decay window — "landing too early" is not cured by a deeper cache HF,
      • an override was already consumed within _DEEP_OVERRIDE_COOLDOWN_SEC (rate-limit: at most
        one override fire per borrower per window, so a still-reverting position can't loop).

    The caller (sniper GATE 0) must independently confirm the liquidation is DEEP on the
    oracle-confirmed price and meaningfully profitable before calling this — this function only
    enforces the block-category / inclusion / rate-limit safety rails.
    """
    now = time.time()
    with _contract_revert_lock:
        until = _contract_revert_blocked_until.get(borrower, 0.0)
        if until == 0.0 or now >= until:
            return False  # not blocked → no override needed
        if _block_category.get(borrower, "") != "not_liq":
            return False  # structural / incl — never overridable
        _incl_last = _not_liq_incl_last_ts.get(borrower, 0.0)
        if _incl_last > 0 and (now - _incl_last) < _NOT_LIQ_INCL_DECAY_SEC:
            return False  # fresh inclusion<0 evidence — we ARE landing early
        if now - _deep_override_last.get(borrower, 0.0) < _DEEP_OVERRIDE_COOLDOWN_SEC:
            return False  # already used an override slot recently
        _deep_override_last[borrower] = now
        return True


def periodic_evict_revert_state() -> None:
    """Evict stale entries from revert-tracking dicts.

    P2-2 (2026-05-24): _not_liq_long_history keys persist for borrowers that recovered
    without a successful liquidation (clear_contract_revert never called). After 24h all
    their timestamps expire, but the key stays. Also evict expired _contract_revert_blocked_until
    entries and zero-count _contract_revert_count entries to keep dict sizes bounded.
    Call from sniper_loop periodic maintenance (e.g. every 3600s).
    """
    now = time.time()
    with _contract_revert_lock:
        # _not_liq_long_history: drop borrowers whose entire history is >24h old
        dead = [b for b, h in _not_liq_long_history.items()
                if not h or all(now - t >= _NOT_LIQ_LONG_WINDOW_SEC for t in h)]
        for b in dead:
            _not_liq_long_history.pop(b, None)
        # _contract_revert_blocked_until: drop expired entries (is_contract_revert_blocked
        # already lazily removes on read, but periodic sweep catches unread ones)
        expired_blocks = [b for b, until in _contract_revert_blocked_until.items()
                          if now >= until]
        for b in expired_blocks:
            _contract_revert_blocked_until.pop(b, None)
        # _contract_revert_count: drop zero-count entries (reset after block)
        zero_counts = [b for b, n in _contract_revert_count.items() if n == 0]
        for b in zero_counts:
            _contract_revert_count.pop(b, None)
        # P1: drop inclusion<0 counters whose last revert is past the decay window
        _incl_dead = [b for b, t in _not_liq_incl_last_ts.items()
                      if now - t >= _NOT_LIQ_INCL_DECAY_SEC]
        for b in _incl_dead:
            _not_liq_incl_count.pop(b, None)
            _not_liq_incl_last_ts.pop(b, None)
        # GATE 0 #1: drop block-category / override-stamp for borrowers no longer blocked
        _cat_dead = [b for b in _block_category
                     if _contract_revert_blocked_until.get(b, 0.0) <= now]
        for b in _cat_dead:
            _block_category.pop(b, None)
        _ovr_dead = [b for b, t in _deep_override_last.items()
                     if now - t >= _DEEP_OVERRIDE_COOLDOWN_SEC]
        for b in _ovr_dead:
            _deep_override_last.pop(b, None)


# ── Shared nonce management ────────────────────────────────────────────────────
# Atomic nonce allocation supports multi-borrower execution per tick.
# allocate_nonce(count) atomically reserves `count` consecutive nonces.
# reset_nonce(n) resets the hint (e.g., after revert chain).
# Value of -1 means "unknown" — pre-signing is skipped until first value is set.

_nonce_lock: threading.Lock = threading.Lock()
_nonce_hint: int = -1


def set_nonce_hint(n: int) -> None:
    """Set nonce hint to a specific value. Used by execution_worker on init."""
    global _nonce_hint
    with _nonce_lock:
        _nonce_hint = n


def get_nonce_hint() -> int:
    """Read current nonce hint without modifying it."""
    with _nonce_lock:
        return _nonce_hint


def allocate_nonce(count: int = 1) -> int:
    """Atomically allocate `count` consecutive nonces. Returns first nonce.

    Returns -1 if nonce is unknown (not yet initialised by execution_worker).
    After allocation, _nonce_hint is incremented by `count`.
    """
    global _nonce_hint
    with _nonce_lock:
        if _nonce_hint < 0:
            return -1
        first = _nonce_hint
        _nonce_hint += count
        return first


def reset_nonce(n: int) -> None:
    """Reset nonce hint (e.g., after revert — reverted tx didn't consume nonce)."""
    global _nonce_hint
    with _nonce_lock:
        _nonce_hint = n


def advance_nonce_from_chain(on_chain_nonce: int) -> None:
    """Advance nonce hint to on_chain_nonce if it is ahead of current hint.

    Called by arb_executor after a TX error to resync without regressing.
    Never moves the hint backwards — safe to call concurrently with
    sniper_loop / execution_worker which may have already allocated higher nonces.
    """
    global _nonce_hint
    with _nonce_lock:
        if on_chain_nonce > _nonce_hint:
            _nonce_hint = on_chain_nonce
