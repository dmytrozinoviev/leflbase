"""G19 (16.12): ручной кодек Multicall3.aggregate3 — байт-в-байт как eth_abi; битый ответ узла — ошибка, не мусор."""
import os
import random

import pytest
from eth_abi import decode as abi_decode
from eth_abi import encode as abi_encode

from chain import codec


def test_encode_decode_match_eth_abi():
    rnd = random.Random(16)
    for n in (0, 1, 2, 150):
        calls = [("0x" + os.urandom(20).hex(), rnd.random() < .5, os.urandom(rnd.choice([0, 4, 31, 32, 33, 68, 100])))
                 for _ in range(n)]
        assert codec.encode_aggregate3(calls) == codec._AGG3 + abi_encode(["(address,bool,bytes)[]"], [calls])
        resp = [(rnd.random() < .8, os.urandom(rnd.choice([0, 1, 32, 96, 193]))) for _ in range(n)]
        raw = abi_encode(["(bool,bytes)[]"], [resp])
        assert codec.decode_aggregate3(raw) == list(abi_decode(["(bool,bytes)[]"], raw)[0]) == resp
    upper = "0x" + "AB" * 20                                     # адрес в верхнем регистре — те же байты
    assert codec.encode_aggregate3([(upper, True, b"\x01")]) == codec.encode_aggregate3([(upper.lower(), True, b"\x01")])


def test_bad_input_and_truncated_answer_raise():
    with pytest.raises(ValueError):
        codec.encode_aggregate3([("0x1234", True, b"")])
    raw = abi_encode(["(bool,bytes)[]"], [[(True, b"\x01" * 64)] * 3])
    for cut in (0, 31, 64, 100, len(raw) - 1):
        with pytest.raises(ValueError):
            codec.decode_aggregate3(raw[:cut])
    huge = (32).to_bytes(32, "big") + (10 ** 6).to_bytes(32, "big")  # длина массива больше данных
    with pytest.raises(ValueError):
        codec.decode_aggregate3(huge)


def test_strict_answer_and_input():
    raw = abi_encode(["(bool,bytes)[]"], [[(True, b"\x01")] * 3])
    assert len(codec.decode_aggregate3(raw, expect=3)) == 3
    with pytest.raises(ValueError):
        codec.decode_aggregate3(raw, expect=2)                  # число ответов сверяется до разбора
    bad = bytearray(raw)
    el0 = 64 + int.from_bytes(raw[64:96], "big")                 # первый элемент: слово bool
    bad[el0 + 31] = 2
    with pytest.raises(ValueError):
        codec.decode_aggregate3(bytes(bad))
    with pytest.raises(ValueError):
        codec.encode_aggregate3([("0x" + "ab" * 19 + " a", True, b"")])
    with pytest.raises(ValueError):
        codec.encode_aggregate3([("0x" + "ab" * 20, True, 5)])
