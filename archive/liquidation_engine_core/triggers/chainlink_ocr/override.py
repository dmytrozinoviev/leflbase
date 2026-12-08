"""Подмена агрегатора в eth_call (S3, 16.10.2026; ← research ms_g11_gnosis_detect_replay.py).

Ядро видит transmit в pending → знает медиану (decode) → считает состояние ПОСЛЕ него: state override кода
агрегатора (отдаёт новую цену на latestAnswer / latestRoundData) + blockOverrides time/number блока transmit.
Цену и HF считает сам пул (адаптеры CAPO / ratio, e-mode, проценты) — своей модели не нужно (G11: 191 / 191,
|HF_прог − HF_факт| / HF ≤ 3.5e-6).

Несколько transmit в одном pending-блоке — подменяются ВСЕ сразу (ETH и GNO вместе двигают HF позиции);
один фид дважды — побеждает последний по порядку в блоке (агрегатор хранит последний раунд).
"""
from __future__ import annotations

from typing import Iterable


def fake_agg(answer: int, ts: int) -> str:
    """Байткод агрегатора: latestRoundData() 0xfeaf968c → (1, answer, ts, ts, 1); любой другой селектор → answer
    (latestAnswer, а прокси EACAggregatorProxy зовёт агрегатор именно этими двумя)."""
    w = lambda x: x.to_bytes(32, "big", signed=True).hex()   # noqa: E731
    head = "60003560e01c" "8063feaf968c14603957"                       # sel; == latestRoundData → 0x39
    ret = "7f" + w(answer) + "60005260206000f3"                         # return answer
    code = (head + ret +
            "5b" "6001600052" "7f" + w(answer) + "602052" "7f" + w(ts) + "604052" "7f" + w(ts) + "606052"
            "6001608052" "60a06000f3")
    assert len(head + ret) == 0x39 * 2, "сдвиг метки"
    return "0x" + code


def build_state(transmits: Iterable, ts: int) -> dict[str, dict]:
    """transmits (с .aggregator, .answer, .idx) → state override {агрегатор: {"code": …}}; последний по idx — главный."""
    last: dict[str, int] = {}
    for t in sorted(transmits, key=lambda t: t.idx):
        last[t.aggregator] = t.answer
    return {agg: {"code": fake_agg(ans, ts)} for agg, ans in last.items()}


def block_overrides(number: int, ts: int) -> dict[str, str]:
    """Блок, в который войдёт transmit: ratio-адаптеры wstETH / sDAI зависят от времени (G10)."""
    return {"number": hex(number), "time": hex(ts)}
