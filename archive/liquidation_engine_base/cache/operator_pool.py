"""
Independent per-operator nonce management for multi-operator parallel execution.

Audit#81 P1-1: multiple EOA operators send TX simultaneously without nonce conflicts.
Each extra operator has its own nonce counter, independent of the primary account's
shared nonce in execution_state.py (which is also shared with sniper_loop).

Usage:
    # In execution_worker startup (extra operators only):
    import cache.operator_pool as op_pool
    op_pool.register(account, initial_nonce)

    # When building a TX for an extra operator:
    nonce = op_pool.allocate_nonce_for(account)

    # After TX failure — resync nonce from chain:
    op_pool.reset_nonce_for(account, fresh_chain_nonce)
"""

import threading
import time
from eth_account.signers.local import LocalAccount


def _safe() -> bool:
    """BR4 (H2): NONCE_SAFE_RESYNC — откат через пул свободных nonce вместо безусловного reset."""
    try:
        import config
        return bool(getattr(config, "NONCE_SAFE_RESYNC", False))
    except Exception:
        return False


class _OperatorState:
    def __init__(self, account: LocalAccount, nonce: int):
        self.account = account
        self._nonce  = nonce
        self._lock   = threading.Lock()
        # BR4 (H2): освобождённые НЕ последние nonce — выдаются следующими первыми (закрывают дыру).
        self._free: set[int] = set()
        self.last_alloc_ts = 0.0
        # GBL (20.11): полоса «взаймы» под путь 8 governance — до borrow_until nonce выдаётся только borrow_who.
        self.borrow_who = ""
        self.borrow_until = 0.0
        self.borrow_denied = 0

    def _borrowed_by_other(self, who: str | None, now: float) -> bool:
        return bool(self.borrow_who) and now < self.borrow_until and who != self.borrow_who

    def try_borrow(self, who: str, until: float, chain: int, idle_sec: float) -> str:
        """GBL: занять полосу, если в процессе на ней ничего не висит: счётчик == цепь, нет свободных, давно не
        выдавала nonce, не занята другим. Проверка и занятие — под одним замком с allocate. '' — занята успешно."""
        now = time.time()
        with self._lock:
            if self._borrowed_by_other(who, now):
                return f"занята {self.borrow_who}"
            if self._nonce != chain:
                return f"nonce в процессе {self._nonce} ≠ цепь {chain}"
            if self._free:
                return f"свободные nonce {sorted(self._free)[:3]}"
            if now - self.last_alloc_ts < idle_sec:
                return f"выдавала nonce {now - self.last_alloc_ts:.0f} с назад"
            self.borrow_who, self.borrow_until, self.borrow_denied = who, until, 0
            return ""

    def end_borrow(self, who: str) -> int:
        with self._lock:
            if self.borrow_who != who:
                return -1
            d = self.borrow_denied
            self.borrow_who, self.borrow_until, self.borrow_denied = "", 0.0, 0
            return d

    def allocate(self, who: str | None = None) -> int:
        """-1 — полоса занята другим (GBL): все вызывающие уже понимают -1 как no_nonce."""
        with self._lock:
            if self._borrowed_by_other(who, time.time()):
                self.borrow_denied += 1
                return -1
            self.last_alloc_ts = time.time()
            if self._free:
                n = min(self._free)
                self._free.discard(n)
                return n
            n = self._nonce
            self._nonce += 1
            return n

    def release(self, n: int) -> None:
        """BR4 (H2): nonce n выдан, но не ушёл в цепь (ошибка подписи/бродкаста, отмена).

        Последний слот — счётчик вниз (и дальше вниз по свободным под ним); не последний —
        в пул свободных: безусловный reset(n) при чужом n+1 в полёте выдал бы n+1 повторно."""
        note = ""
        with self._lock:
            if n < 0 or n >= self._nonce:
                return
            if n == self._nonce - 1:
                self._nonce -= 1
                while self._nonce - 1 in self._free:
                    self._free.discard(self._nonce - 1)
                    self._nonce -= 1
            else:
                self._free.add(n)
                note = f"(next={self._nonce} free={sorted(self._free)[:6]})"
        if note:
            # PF (03.11 05:32 cbZEC): полоса V6 выдала 147 при цепном 150 — 147 лежал в пуле свободных
            # ~2.5 ч, кто его вернул — не видно. Каждый nonce в пул свободных — строкой (вне замка).
            print(f"[OP_POOL] release {self.account.address[:10]} nonce={n} → free {note}")

    def purge_free_below(self, chain: int) -> list[int]:
        """PF: свободные nonce ниже цепного уже израсходованы — выдать их значит «nonce too low».
        sync_chain чистит их только при расхождении счётчика; при совпадении — здесь."""
        with self._lock:
            stale = sorted(x for x in self._free if x < chain)
            if stale:
                self._free.difference_update(stale)
            return stale

    def release_if_top(self, n: int) -> bool:
        """BR15a: откат n, только если он последний выданный — проверка и откат под одним замком.

        08.10 04:21: SVR_SHOT проверял «я верхний?» и откатывал отдельными вызовами; между ними
        снайпер на той же полосе взял n+1 → n лёг дырой в пул свободных, а n+1 и n+2 ушли в сеть
        и застряли за ней. False — над n уже кто-то есть, откатывать нельзя."""
        with self._lock:
            if n < 0 or n != self._nonce - 1:
                return False
            self._nonce -= 1
            while self._nonce - 1 in self._free:
                self._free.discard(self._nonce - 1)
                self._nonce -= 1
            return True

    def sync_chain(self, chain: int, allow_down: bool) -> str:
        """BR4: сверка с nonce цепи (`pending`). ↑ — всегда безопасно; ↓ — только allow_down
        (вызывающий проверил простой полосы). Возврат: '' | 'up' | 'down'."""
        with self._lock:
            self._free = {x for x in self._free if x >= chain}
            if chain > self._nonce:
                self._nonce = chain
                self._free.clear()
                return "up"
            if chain < self._nonce and allow_down:
                self._nonce = chain
                self._free.clear()
                return "down"
            return ""

    def free_count(self) -> int:
        with self._lock:
            return len(self._free)

    def reset(self, n: int) -> None:
        with self._lock:
            self._nonce = n

    def advance(self, on_chain: int) -> None:
        """Advance nonce if chain is ahead (safe to call concurrently)."""
        with self._lock:
            if on_chain > self._nonce:
                self._nonce = on_chain

    def current(self) -> int:
        """Read current nonce hint (thread-safe)."""
        with self._lock:
            return self._nonce


# Global registry: lowercase address → _OperatorState
_registry: dict[str, _OperatorState] = {}
_registry_lock = threading.Lock()

# ── G5 (пролив 2026-09-02): кэш балансов операторов ──────────────────────────────
# Под EIP-1559 нода резервирует gasLimit × maxFeePerGas, поэтому баланс кошелька —
# это ПОТОЛОК подписуемой сделки, а не «сколько мы заплатим». 02.09 tx на $29.68 не
# ушла вообще (`insufficient funds for gas` на операторе с 0.0004 ETH), а гейт узнал
# об этом уже из исключения при подписи. Часовой чек в sniper_loop и так читает эти
# балансы — здесь они просто становятся доступны горячему пути, чтобы он мог урезать
# ставку до подписуемой ВМЕСТО отказа. RPC-вызовов не добавляет.
_balances: dict[str, tuple] = {}          # addr.lower() → (wei, ts)
_bal_lock = threading.Lock()


def set_balance_wei(address: str, wei: int, ts: float | None = None) -> None:
    import time as _t
    if not address:
        return
    with _bal_lock:
        _balances[address.lower()] = (int(wei), float(ts if ts is not None else _t.time()))


def debit_balance_wei(address: str, wei: int) -> None:
    """BD (15.10): списать расход своей tx (квитанция) с кэша. Время записи не трогаем —
    часовое перечитывание остаётся источником правды. Пол 1 wei: 0 значит «неизвестен»
    (fail-open), а пустой кошелёк должен оставаться известным."""
    if not address or wei <= 0:
        return
    with _bal_lock:
        entry = _balances.get(address.lower())
        if entry:
            _balances[address.lower()] = (max(1, entry[0] - int(wei)), entry[1])


def get_balance_wei(address: str, max_age_sec: float = 7200.0) -> int:
    """Последний известный баланс оператора (wei); 0 — неизвестен или протух.

    0 трактуется вызывающим кодом как «ограничения нет» (fail-open): не знать баланс
    и поэтому НЕ отправить транзакцию было бы хуже, чем отправить её по полной ставке —
    ровно то поведение, что было до этого фикса."""
    import time as _t
    if not address:
        return 0
    with _bal_lock:
        entry = _balances.get(address.lower())
    if not entry:
        return 0
    wei, ts = entry
    return wei if (_t.time() - ts) <= max_age_sec else 0


# ── LC (пролив 29.10 20:42): обязательства полосы ───────────────────────────────
# Кэш баланса списывается только по квитанции (BD), а бюджет выстрела считался от него. Раунды
# WETH/cbADA/cbETH подписали на 0x3F41272b nonce 62–75 подряд: cbADA (nonce 74) получил бюджет от
# 0.0050 ETH, пока 62–73 тратили газ, — в цепи осталось 0.0041 при gasLimit × maxFee 0.0046. Узел
# её принял, включить не смог: nonce полосы стоял на 74 54 с (блоки 53258596–622), за ним — cbETH
# $3 518 (nonce 75, not_found). Учёт ниже: (адрес, nonce) → gasLimit × maxFee подписанной и ещё не
# севшей tx; свободный баланс = кэш − обязательства. Снимается квитанцией, откатом nonce или по TTL.
_commits: dict[str, dict[int, tuple[int, float]]] = {}    # addr.lower() → {nonce: (wei, ts)}


def _lc_on() -> bool:
    try:
        import config
        return bool(getattr(config, "LANE_COMMIT", True))
    except Exception:
        return True


def commit_spend(address: str, nonce: int, wei: int) -> None:
    """Подписанная tx полосы держит gasLimit × maxFee до посадки (повтор nonce — перезапись)."""
    if not address or nonce is None or nonce < 0 or wei <= 0:
        return
    with _bal_lock:
        _commits.setdefault(address.lower(), {})[int(nonce)] = (int(wei), time.time())


def uncommit_spend(address: str, nonce: int, *, and_above: bool = False) -> None:
    """Снять обязательство nonce (and_above — и всех выше: полоса откатана к цепи)."""
    if not address or nonce is None or nonce < 0:
        return
    with _bal_lock:
        d = _commits.get(address.lower())
        if not d:
            return
        for n in [n for n in d if n == nonce or (and_above and n > nonce)]:
            d.pop(n, None)


def committed_wei(address: str, now: float | None = None) -> int:
    if not address:
        return 0
    try:
        import config
        ttl = float(getattr(config, "LANE_COMMIT_TTL_SEC", 60.0))
    except Exception:
        ttl = 60.0
    now = time.time() if now is None else now
    with _bal_lock:
        d = _commits.get(address.lower())
        if not d:
            return 0
        for n in [n for n, (_w, ts) in d.items() if now - ts > ttl]:
            d.pop(n, None)
        return sum(w for w, _ts in d.values())


def free_balance_wei(address: str, max_age_sec: float = 7200.0) -> int:
    """Баланс полосы за вычетом обязательств. 0 — неизвестен (fail-open, как get_balance_wei);
    1 — известен и весь занят (вызывающий код урежет ставку или откажет)."""
    bal = get_balance_wei(address) if max_age_sec == 7200.0 else get_balance_wei(address, max_age_sec)
    if bal <= 0 or not _lc_on():
        return bal
    return max(1, bal - committed_wei(address))


def get_balances_snapshot() -> dict:
    with _bal_lock:
        return {a: w for a, (w, _ts) in _balances.items()}


def register(account: LocalAccount, nonce: int) -> None:
    """Register an extra operator account with its initial nonce."""
    with _registry_lock:
        _registry[account.address.lower()] = _OperatorState(account, nonce)
    print(f"[OP_POOL] registered {account.address} nonce={nonce}")


def allocate_nonce_for(account: LocalAccount, who: str | None = None) -> int:
    """Atomically allocate next nonce for a registered extra operator.
    GBL: полоса занята (borrow) другим — -1 (no_nonce у всех вызывающих); who — владелец займа."""
    state = _registry.get(account.address.lower())
    if state is None:
        raise RuntimeError(f"[OP_POOL] operator {account.address} not registered")
    return state.allocate(who) if who is not None else state.allocate()


def try_borrow(address: str, who: str, until: float, chain: int, idle_sec: float) -> str:
    """GBL (20.11): занять полосу до until (см. _OperatorState.try_borrow). '' — занята; иначе причина отказа."""
    state = _registry.get(address.lower())
    if state is None:
        return "не зарегистрирована"
    return state.try_borrow(who, until, chain, idle_sec)


def end_borrow(address: str, who: str) -> int:
    """GBL: вернуть полосу. Возврат — сколько выдач nonce другим потребителям было отклонено за займ (-1 — не наша)."""
    state = _registry.get(address.lower())
    return state.end_borrow(who) if state is not None else -1


def borrowed_by(address: str) -> str:
    """GBL: кто держит полосу сейчас ('' — никто или займ истёк)."""
    state = _registry.get(address.lower())
    if state is None:
        return ""
    with state._lock:
        return state.borrow_who if state.borrow_who and time.time() < state.borrow_until else ""


def reset_nonce_for(account: LocalAccount, n: int) -> None:
    """Reset nonce after failure (reverted TX returns nonce to pool).

    BR4 (H2): под NONCE_SAFE_RESYNC — release(n) (последний слот → вниз, иначе в пул свободных)."""
    state = _registry.get(account.address.lower())
    if state is not None:
        if _safe():
            state.release(n)
            uncommit_spend(account.address, n)
        else:
            state.reset(n)
            uncommit_spend(account.address, n, and_above=True)


def release_if_top_for(account: LocalAccount, n: int) -> bool:
    """BR15a: атомарный откат последнего выданного nonce (см. _OperatorState.release_if_top)."""
    state = _registry.get(account.address.lower())
    ok = state.release_if_top(n) if state is not None else False
    if ok:
        uncommit_spend(account.address, n)
    return ok


def release_nonce_by_address(address: str, n: int) -> None:
    """BR4 (H2): release по адресу (receipt-путь знает только адрес оператора)."""
    state = _registry.get(address.lower())
    if state is not None:
        state.release(n)
        uncommit_spend(address, n)


def sync_chain_by_address(address: str, chain: int, idle_sec: float) -> tuple[str, int, int]:
    """BR4: сверка полосы с цепью. ↓ разрешён, только если полоса не выдавала nonce idle_sec.
    Возврат: (действие '' | 'up' | 'down', локальный до, свободных до)."""
    state = _registry.get(address.lower())
    if state is None:
        return "", -1, 0
    before, free = state.current(), state.free_count()
    idle = time.time() - state.last_alloc_ts >= idle_sec
    return state.sync_chain(chain, allow_down=idle), before, free


def purge_free_below_by_address(address: str, chain: int) -> list[int]:
    """PF: снять из пула свободных nonce полосы всё ниже цепного (израсходованные)."""
    state = _registry.get(address.lower())
    return state.purge_free_below(chain) if state is not None else []


def last_alloc_ts_for_address(address: str) -> float:
    state = _registry.get(address.lower())
    return state.last_alloc_ts if state is not None else 0.0


def fit_lanes(pool: list) -> list:
    """BR4 (G1): под LANE_BALANCE_FIT — кошельки с ИЗВЕСТНЫМ свежим балансом ниже
    OPERATOR_LOW_ETH из выбора полос исключаются (выстрел с них умер бы в insufficient funds).
    Неизвестный баланс — годен (fail-open, как G5). Негодны все — пул как есть."""
    try:
        import config
        if not bool(getattr(config, "LANE_BALANCE_FIT", False)) or not pool:
            return pool
        low_wei = int(float(getattr(config, "OPERATOR_LOW_ETH", 0.0002)) * 1e18)
    except Exception:
        return pool
    max_age = float(getattr(config, "LANE_BALANCE_MAX_AGE_SEC", 7200.0))
    now = time.time()
    fit = []
    for a in pool:
        with _bal_lock:
            entry = _balances.get(a.address.lower())
        if entry is None or now - entry[1] > max_age or entry[0] >= low_wei:
            fit.append(a)
    return fit or pool


def advance_nonce_for(account: LocalAccount, on_chain: int) -> None:
    """Advance nonce hint if chain moved ahead (e.g. another TX confirmed)."""
    state = _registry.get(account.address.lower())
    if state is not None:
        state.advance(on_chain)


def is_registered(account: LocalAccount) -> bool:
    return account.address.lower() in _registry


# ── #12 multi-EOA fire lanes (sniper_loop, 2026-05-30) ──────────────────────────
# sniper_loop routes overflow-cascade fires to extra operators (round-robin EOA).
# It enumerates registered operators and, on FAIL/timeout receipt, resyncs the right
# operator's nonce BY ADDRESS (the receipt path only carries the operator address,
# not the LocalAccount object).

def list_operators() -> list[LocalAccount]:
    """Snapshot of all currently-registered extra-operator accounts."""
    with _registry_lock:
        return [st.account for st in _registry.values()]


def is_registered_address(address: str) -> bool:
    return address.lower() in _registry


def get_nonce_for_address(address: str) -> int | None:
    """Current nonce hint for a registered operator (None if not registered)."""
    state = _registry.get(address.lower())
    return state.current() if state is not None else None


def reset_nonce_for_address(address: str, n: int) -> None:
    """Reset an operator's nonce by address (FAIL/timeout resync from chain-pending).

    Mirrors execution_state.reset_nonce for the shared pool: used only when a TX was
    NOT consumed (broadcast_fail / dropped). NEVER on a confirmed revert (Arbitrum:
    a reverted TX still consumes the nonce).
    """
    state = _registry.get(address.lower())
    if state is not None:
        state.reset(n)
        uncommit_spend(address, n, and_above=True)


def advance_nonce_by_address(address: str, to_at_least: int) -> None:
    """Advance nonce by address if to_at_least > current (multi-op fire path)."""
    state = _registry.get(address.lower())
    if state is not None:
        state.advance(to_at_least)
