"""
Shared engine state for Telegram bot.
Single source of truth for mode (PAPER/LIVE) and running flag.
"""
import threading
import time

import config

_lock = threading.Lock()

_state = {
    "running": True,
    "mode": "PAPER" if config.PAPER_MODE else "LIVE",
    "start_time": time.time(),
    "stop_pending_user": None,      # user_id waiting for /stop_engine YES confirmation
}

# Queue of (user_id, borrower) tuples waiting for sniper YES/NO confirmation.
# List instead of single slot — prevents overwrite race when multiple alerts fire quickly.
_sniper_pending: list[tuple[int, str]] = []


def get() -> dict:
    with _lock:
        return dict(_state)


def is_running() -> bool:
    with _lock:
        return _state["running"]


def set_running(val: bool):
    with _lock:
        _state["running"] = val


def get_mode() -> str:
    with _lock:
        return _state["mode"]


def set_mode(mode: str):
    """Set mode and sync config.PAPER_MODE so execution_worker picks it up dynamically."""
    with _lock:
        _state["mode"] = mode
        config.PAPER_MODE = (mode == "PAPER")


def set_stop_pending(user_id: int):
    with _lock:
        _state["stop_pending_user"] = user_id


def pop_stop_pending(user_id: int) -> bool:
    """Consume the pending stop confirmation for user_id. Returns True if it was pending."""
    with _lock:
        if _state["stop_pending_user"] == user_id:
            _state["stop_pending_user"] = None
            return True
        return False


def set_sniper_pending(user_id: int, borrower: str):
    """Enqueue a sniper confirmation request. Deduplicates same (user, borrower) pair."""
    key = borrower.lower()
    with _lock:
        if not any(u == user_id and b.lower() == key for u, b in _sniper_pending):
            _sniper_pending.append((user_id, borrower))


def pop_sniper_pending(user_id: int) -> str | None:
    """Consume the oldest pending sniper confirmation for user_id. Returns borrower or None."""
    with _lock:
        for i, (u, b) in enumerate(_sniper_pending):
            if u == user_id:
                _sniper_pending.pop(i)
                return b
        return None


_withdraw_pending: dict[int, int] = {}  # user_id → amount_wei (0 = withdraw all)


def set_withdraw_pending(user_id: int, amount_wei: int = 0):
    with _lock:
        _withdraw_pending[user_id] = amount_wei


def pop_withdraw_pending(user_id: int) -> int | None:
    """Return queued amount_wei (0 = all) or None if no pending withdrawal."""
    with _lock:
        return _withdraw_pending.pop(user_id, None)


_deposit_awaiting_amount: set[int] = set()  # user_ids waiting to type ETH amount
_deposit_pending: dict[int, int] = {}       # user_id → amount_wei, awaiting YES


def set_deposit_awaiting_amount(user_id: int):
    with _lock:
        _deposit_awaiting_amount.add(user_id)


def pop_deposit_awaiting_amount(user_id: int) -> bool:
    with _lock:
        if user_id in _deposit_awaiting_amount:
            _deposit_awaiting_amount.discard(user_id)
            return True
        return False


def set_deposit_pending(user_id: int, amount_wei: int):
    with _lock:
        _deposit_pending[user_id] = amount_wei


def pop_deposit_pending(user_id: int) -> int | None:
    with _lock:
        return _deposit_pending.pop(user_id, None)
