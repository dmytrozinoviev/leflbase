"""Цена из calldata transmit Chainlink (S3, 16.10.2026; ← research ms_g7_gnosis_ocr_decode.py, без CLI).

Поймав transmit в `pending`, ядро знает новую цену фида до блока (G7: 3 182 / 3 182 OCR2 + 464 / 464 OCR1 до wei):
  - forward(address,bytes) 0x6fadcf72 — обёртка forwarder-контракта узла (OCR2 на Gnosis), arg0 = агрегатор;
  - OCR2 transmit(bytes32[3],bytes,bytes32[],bytes32[],bytes32) 0xb1dc65a4,
    report = (uint32 observationsTimestamp, bytes32 rawObservers, int192[] observations, int192 juelsPerFeeCoin);
  - OCR1 transmit(bytes,bytes32[],bytes32[],bytes32) 0xc9807539,
    report = (bytes32 rawReportContext, bytes32 rawObservers, int192[] observations).
Медиана = observations[len // 2] (агрегатор требует отсортированные наблюдения и пишет именно её).

`transmit_agg` — дешёвая классификация на hex без разбора ABI (её зовёт опрос pending на каждой tx):
`to` ∈ фидов **или** forward с arg0 ∈ фидов (урок G1: на Gnosis transmit идёт через forwarder, `to` — не агрегатор).
"""
from __future__ import annotations

from dataclasses import dataclass

from eth_abi import decode

FORWARD = "6fadcf72"
OCR2 = "b1dc65a4"
OCR1 = "c9807539"
# AnswerUpdated(int256 indexed current, uint256 indexed roundId, uint256 updatedAt)
ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"


@dataclass(frozen=True)
class Transmit:
    hash: str
    aggregator: str          # lower
    answer: int              # медиана отчёта = новый latestAnswer
    n_obs: int
    ver: str                 # ocr2 / ocr1
    idx: int                 # позиция в блоке pending (порядок применения, если фид дважды)
    price: int               # эффективная цена газа при base pending (S4: δ = 0)
    frm: str = ""
    to: str = ""


def transmit_agg(tx: dict, feeds) -> str | None:
    """tx из eth_getBlockByNumber(…, true) → агрегатор (lower), если это transmit фида из `feeds`, иначе None."""
    to = (tx.get("to") or "").lower()
    if to in feeds:
        return to
    inp = tx.get("input") or ""
    if inp[2:10] == FORWARD and len(inp) >= 74:
        agg = "0x" + inp[34:74].lower()
        if agg in feeds:
            return agg
    return None


def any_agg(tx: dict) -> str | None:
    """Transmit ЛЮБОГО агрегатора OCR (forward → OCR2/OCR1 или прямой) → адресат-агрегатор; для теневых замеров S3."""
    inp = tx.get("input") or ""
    if inp[2:10] == FORWARD and len(inp) >= 210:
        inner_sel = inp[202:210]          # 0x + sel(8) + address(64) + offset(64) + длина(64) → данные с 202
        return "0x" + inp[34:74].lower() if inner_sel in (OCR2, OCR1) else None
    if inp[2:10] in (OCR2, OCR1):
        return (tx.get("to") or "").lower() or None
    return None


def decode_transmit(to: str | None, data) -> tuple[str, int, int, str] | None:
    """→ (агрегатор lower, медиана, n наблюдений, версия) или None, если это не transmit.
    `to` — адресат tx, `data` — calldata (hex с 0x или bytes). Кривой ABI — исключение (не молчим)."""
    if isinstance(data, str):
        data = bytes.fromhex(data[2:] if data.startswith("0x") else data)
    agg = (to or "").lower()
    if data[:4].hex() == FORWARD:
        target, inner = decode(["address", "bytes"], data[4:])
        agg, data = target.lower(), inner
    sel = data[:4].hex()
    if sel == OCR2:
        _, report, _, _, _ = decode(["bytes32[3]", "bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
        _, _, obs, _ = decode(["uint32", "bytes32", "int192[]", "int192"], report)
        ver = "ocr2"
    elif sel == OCR1:
        report, _, _, _ = decode(["bytes", "bytes32[]", "bytes32[]", "bytes32"], data[4:])
        _, _, obs = decode(["bytes32", "bytes32", "int192[]"], report)
        ver = "ocr1"
    else:
        return None
    if not obs:
        return None
    return agg, obs[len(obs) // 2], len(obs), ver


def eff_price(tx: dict, base: int) -> int:
    """Эффективная цена газа tx при base (на неё сортирует валидатор)."""
    if tx.get("maxFeePerGas") and int(tx.get("type", "0x0"), 16) >= 2:
        return min(int(tx["maxFeePerGas"], 16), base + int(tx["maxPriorityFeePerGas"], 16))
    return int(tx.get("gasPrice") or "0x0", 16)


def from_tx(tx: dict, idx: int, base: int, feeds) -> Transmit | None:
    """tx pending → Transmit (только фиды из `feeds`); None — не transmit / не наш фид."""
    if transmit_agg(tx, feeds) is None:
        return None
    d = decode_transmit(tx.get("to"), tx.get("input") or "0x")
    if d is None or d[0] not in feeds:
        return None
    return Transmit(tx["hash"].lower(), d[0], d[1], d[2], d[3], idx, eff_price(tx, base),
                    (tx.get("from") or "").lower(), (tx.get("to") or "").lower())
