"""SG (15.10): подпись через coincurve (libsecp256k1) вместо чисто питоновского ECDSA eth_keys.
Замер на проде: 6.3 → 0.77 мс на подпись (под нагрузкой 13 мс), подписанная tx побайтово та же."""

import hashlib

from eth_account import Account
from eth_keys import KeyAPI

_KEY = "0x" + "4c" * 32
_TX = {"to": "0x" + "11" * 20, "data": "0x" + "ab" * 900, "gas": 10 ** 6, "maxFeePerGas": 10 ** 9,
       "maxPriorityFeePerGas": 10 ** 8, "nonce": 7, "chainId": 8453, "value": 0, "type": 2}
# эталон: сырая tx, подписанная на проде обоими бэкендами (cmp — побайтово равны), sha256
_GOLDEN_SHA = "eaae53e4e5819a5107b94e6972be676a2887dc72694d2879aa1751caea753ab9"


def test_default_backend_is_coincurve():
    """Упадёт, если зависимость coincurve пропала — подпись молча вернётся к 6–13 мс."""
    assert type(KeyAPI().backend).__name__ == "CoinCurveECCBackend"


def test_signed_tx_matches_golden():
    raw = bytes(Account.from_key(_KEY).sign_transaction(_TX).raw_transaction)
    assert len(raw) == 1015 and hashlib.sha256(raw).hexdigest() == _GOLDEN_SHA


def test_native_and_coincurve_sign_identically():
    native = KeyAPI("eth_keys.backends.NativeECCBackend")
    cc = KeyAPI("eth_keys.backends.CoinCurveECCBackend")
    for i in range(5):
        msg = hashlib.sha3_256(bytes([i]) * 32).digest()
        pk_n = native.PrivateKey(bytes.fromhex("4c" * 32))
        pk_c = cc.PrivateKey(bytes.fromhex("4c" * 32))
        assert native.ecdsa_sign(msg, pk_n).to_bytes() == cc.ecdsa_sign(msg, pk_c).to_bytes()
