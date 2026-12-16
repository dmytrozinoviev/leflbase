"""Кодек calldata без web3 (перенос lec core/codec.py): селектор считается один раз на сигнатуру, аргументы —
eth_abi напрямую. Выход байт-в-байт как у web3 `_encode_transaction_data()`. Multicall3.aggregate3 — вручную (G19)."""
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


_W = 32
_OFF_BYTES = (3 * _W).to_bytes(_W, "big")      # смещение bytes внутри кортежа (address, bool, bytes)
_TRUE, _FALSE = (1).to_bytes(_W, "big"), bytes(_W)


def encode_aggregate3(calls: list[tuple[str, bool, bytes]]) -> bytes:
    """[(target, allowFailure, callData)] → calldata Multicall3.aggregate3. Вручную: eth_abi с проверками типов на
    сервере ≈4 мс на пачку 150 — пачки книги шли подряд в цикле событий (G19, 16.12); байт-в-байт как eth_abi (тест)."""
    heads, tails, off = [], [], len(calls) * _W
    for target, allow, data in calls:
        h = target[2:] if target[:2] in ("0x", "0X") else target
        if len(h) != 40 or not isinstance(data, (bytes, bytearray)):
            raise ValueError(f"aggregate3: адрес не 20 байт или данные не bytes: {target!r}")
        a = bytes.fromhex(h)
        data = bytes(data)
        el = (bytes(12) + a + (_TRUE if allow else _FALSE) + _OFF_BYTES + len(data).to_bytes(_W, "big") + data
              + bytes(-len(data) % _W))
        heads.append(off.to_bytes(_W, "big"))
        tails.append(el)
        off += len(el)
    return _AGG3 + _W.to_bytes(_W, "big") + len(calls).to_bytes(_W, "big") + b"".join(heads) + b"".join(tails)


def decode_aggregate3(raw: bytes, expect: int | None = None) -> list[tuple[bool, bytes]]:
    """Ответ aggregate3 `(bool,bytes)[]` → [(success, returnData)]. Вручную (см. encode); битый ответ — ValueError.
    `expect` — число подвызовов: сверка до разбора (недоверенный узел не раздует память указателями на один кусок)."""
    raw = bytes(raw)
    size = len(raw)

    def word(i: int) -> int:
        if i + _W > size:
            raise ValueError("ответ aggregate3 обрезан")
        return int.from_bytes(raw[i:i + _W], "big")
    start = word(0) + _W
    n = word(start - _W)
    if n > (size - start) // _W:
        raise ValueError("ответ aggregate3: длина массива больше данных")
    if expect is not None and n != expect:
        raise ValueError(f"ответ aggregate3: {n} ответов на {expect}")
    out = []
    for k in range(n):
        el = start + word(start + k * _W)
        ok = word(el)
        if ok > 1:
            raise ValueError("ответ aggregate3: bool не 0/1")
        b = el + word(el + _W)
        ln = word(b)
        if b + _W + ln > size:
            raise ValueError("ответ aggregate3: bytes за концом")
        out.append((ok != 0, raw[b + _W:b + _W + ln]))
    return out


def decode(types: list[str], raw: bytes) -> tuple:
    return abi_decode(types, bytes(raw))
