"""Кодек calldata без web3 (перенос lec core/codec.py): селектор считается один раз на сигнатуру, аргументы —
eth_abi напрямую. Выход байт-в-байт как у web3 `_encode_transaction_data()`. Плюс ручной Multicall3.aggregate3."""
from __future__ import annotations

from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode
from eth_utils import function_signature_to_4byte_selector


def make_call_encoder(signature: str):
    """«f(address,uint256)» → encode(*args) -> bytes."""
    selector = function_signature_to_4byte_selector(signature)
    inner = signature[signature.index("(") + 1: signature.rindex(")")]
    types = [t.strip() for t in inner.split(",") if t.strip()]

    def encode(*args) -> bytes:
        return selector + abi_encode(types, args)

    encode.selector = selector                  # type: ignore[attr-defined]
    return encode


_AGG3 = function_signature_to_4byte_selector("aggregate3((address,bool,bytes)[])")


def encode_aggregate3(calls: list[tuple[str, bool, bytes]]) -> bytes:
    """[(target, allowFailure, callData)] → calldata Multicall3.aggregate3."""
    return _AGG3 + abi_encode(["(address,bool,bytes)[]"], [list(calls)])


def decode_aggregate3(raw: bytes) -> list[tuple[bool, bytes]]:
    return list(abi_decode(["(bool,bytes)[]"], bytes(raw))[0])


def decode(types: list[str], raw: bytes) -> tuple:
    return abi_decode(types, bytes(raw))
