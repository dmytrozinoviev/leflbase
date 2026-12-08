"""Cached calldata encoder (← v3 services/calldata_codec.py; в lec web3 нет вовсе, кодек — основной путь).

web3's `contract.functions.X(args)._encode_transaction_data()` re-runs the full
ABI validation / normalization / keccak-selector pipeline on EVERY invocation
(`is_hex_address`, `to_checksum_address`, `is_0x_prefixed`, `recursive_map`,
`map_collection`, `function_abi_to_4byte_selector` → keccak …).

In the positions fetchers that path runs millions of times per minute
(N sub-calls × borrowers × refresh cycles × 4 breakdown workers + Compound),
and a GIL profile on Ohio attributed ~80% of GIL-held CPU to it — directly
starving the sniper hot path during refresh bursts.

This precomputes the 4-byte selector ONCE per signature (the only keccak) and
encodes args with `eth_abi.encode` directly. Output is byte-identical to
web3's `_encode_transaction_data()` (verified against the live ABIs). Address
args may be passed checksummed OR lowercase — eth_abi accepts both, so callers
can drop the per-call `Web3.to_checksum_address(...)` on static token addresses.
"""

from eth_abi import encode as _abi_encode
from eth_abi import decode as _abi_decode
from eth_utils import function_signature_to_4byte_selector


def make_call_encoder(signature: str):
    """Return encode(*args) -> bytes for a function signature.

    `signature` is the canonical solidity signature, e.g.
    "getUserReserveData(address,address)". The selector keccak runs once here,
    at module import time, not per call.
    """
    selector = function_signature_to_4byte_selector(signature)
    inner = signature[signature.index("(") + 1: signature.rindex(")")]
    types = [t.strip() for t in inner.split(",") if t.strip()]

    def encode(*args) -> bytes:
        return selector + _abi_encode(types, args)

    return encode


# ── Multicall3.aggregate3 manual codec ────────────────────────────────────────
# Bypasses web3's contract.functions.aggregate3(calls).call() path, whose
# recursive_map / map_collection normalization over the (address,bool,bytes)[]
# array (checksum-validating every `target`, formatting every callData) and the
# matching output decode were the SECOND hot spot in a GIL profile after the
# per-call encoder fix. We encode the input and decode the output with eth_abi
# directly and issue a raw eth_call. Output is identical to web3's decoded form:
# a list of (success: bool, returnData: bytes) tuples.
_AGG3_SELECTOR = function_signature_to_4byte_selector("aggregate3((address,bool,bytes)[])")
_AGG3_IN_TYPES = ["(address,bool,bytes)[]"]
_AGG3_OUT_TYPES = ["(bool,bytes)[]"]


def encode_aggregate3(calls) -> bytes:
    """Encode Multicall3.aggregate3 calldata from a list of call dicts.

    `calls`: iterable of {"target": addr, "allowFailure": bool, "callData": bytes}.
    `target` may be checksummed or lowercase; `callData` must be bytes.
    """
    tuples = [(c["target"], c["allowFailure"], c["callData"]) for c in calls]
    return _AGG3_SELECTOR + _abi_encode(_AGG3_IN_TYPES, [tuples])


def decode_aggregate3(raw: bytes):
    """Decode aggregate3 return bytes → list of (success: bool, returnData: bytes)."""
    return _abi_decode(_AGG3_OUT_TYPES, bytes(raw))[0]
