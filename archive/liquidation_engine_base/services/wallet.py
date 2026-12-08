"""
Shared wallet singleton for signing transactions across workers.

Enables decision_worker to pre-sign transactions (Stage 17 latency optimization)
without duplicating key/account setup logic from execution_worker.
"""

import threading

from eth_account import Account
from eth_account.signers.local import LocalAccount

import config

_lock: threading.Lock = threading.Lock()
_account: LocalAccount | None = None

_all_accounts: list[LocalAccount] | None = None
_all_accounts_lock: threading.Lock = threading.Lock()


def get_account() -> LocalAccount:
    """Return the shared LocalAccount, initializing it once from PRIVATE_KEY."""
    global _account
    if _account is None:
        with _lock:
            if _account is None:
                if not config.PRIVATE_KEY:
                    raise RuntimeError("PRIVATE_KEY not set — cannot initialize wallet")
                _account = Account.from_key(config.PRIVATE_KEY)
    return _account


def get_all_accounts() -> list[LocalAccount]:
    """Return primary account followed by all valid OPERATOR_KEYS accounts."""
    global _all_accounts
    if _all_accounts is None:
        with _all_accounts_lock:
            if _all_accounts is None:
                primary = get_account()
                extras = []
                for key in config.OPERATOR_KEYS:
                    if key:
                        try:
                            extras.append(Account.from_key(key))
                        except Exception:
                            pass
                _all_accounts = [primary] + extras
    return _all_accounts
