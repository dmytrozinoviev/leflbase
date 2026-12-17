"""Calldata и стражи Morpho (перенос v1 `v6_batch.encode_lite`, `pack_route`, `morpho_position_slot`).

MorphoLiteLiquidator `0x855DBd30…` (v1 `contracts/src/MorphoLiteLiquidator.sol`, колбэк без флеша):
    liquidate(MarketParams mp, address borrower, uint256 minProfit, bytes route)
route — ноги подряд: bps (uint16, 0 = остаток, только у последней) · число хопов (uint8) · хопы (пул 20 б + токен
выхода 20 б). Все хопы — прямой `pool.swap` UniV3-совместимого пула.

Страж — предикат validity tx на слот позиции: цель взяли раньше нас → tx не включается и ничего не стоит (урок 4–5).
"""
from __future__ import annotations

from eth_abi import encode as abi_encode
from eth_utils import keccak, to_checksum_address

from exec.validity import pred_storage

LOW128 = (1 << 128) - 1
POSITION_SLOT = 2                       # mapping(Id => mapping(address => Position)) в Morpho Blue
SEL_LITE = keccak(text="liquidate((address,address,address,address,uint256),address,uint256,bytes)")[:4]
# MorphoLiteLiquidatorV3 (le2 contracts/, сессия 4): Lite V1 + seizedAssets от ядра (16.12: контракт позицию не читает)
SEL_LITE3 = keccak(text="liquidate((address,address,address,address,uint256),address,uint256,uint256,bytes)")[:4]


def pack_route(legs: list[tuple[int, list[tuple[str, str]]]]) -> bytes:
    """[(bps, [(пул, токен выхода), …]), …] → bytes маршрута. Остаток (bps = 0) — только последняя нога."""
    if not legs or any(b == 0 for b, _ in legs[:-1]) or legs[-1][0] != 0:
        raise ValueError("маршрут: остаток (bps=0) обязан быть последней ногой и только ей")
    out = b""
    for bps, hops in legs:
        if not hops or not 0 <= bps < 10_000:
            raise ValueError("маршрут: пустая нога или bps вне [0, 10000)")
        out += int(bps).to_bytes(2, "big") + len(hops).to_bytes(1, "big")
        for pool, tok in hops:
            out += bytes.fromhex(pool[2:]) + bytes.fromhex(tok[2:])
    return out


def encode_lite(params: tuple, borrower: str, min_profit: int, legs: list) -> bytes:
    """params — Market.params(): (loan, coll, oracle, irm, lltv)."""
    mp = tuple(to_checksum_address(a) for a in params[:4]) + (int(params[4]),)
    return SEL_LITE + abi_encode(["(address,address,address,address,uint256)", "address", "uint256", "bytes"],
                                 [mp, to_checksum_address(borrower), int(min_profit), pack_route(legs)])


def encode_lite_v3(params: tuple, borrower: str, seized_assets: int, min_profit: int, legs: list) -> bytes:
    """Lite V3: liquidate(mp, borrower, seizedAssets, minProfit, route); seizedAssets — `math.shot_seized`, 0 — пропуск."""
    mp = tuple(to_checksum_address(a) for a in params[:4]) + (int(params[4]),)
    return SEL_LITE3 + abi_encode(["(address,address,address,address,uint256)", "address", "uint256", "uint256", "bytes"],
                                  [mp, to_checksum_address(borrower), int(seized_assets), int(min_profit), pack_route(legs)])


def route_legs(plan_legs: list[dict]) -> list[tuple[int, list[tuple[str, str]]]]:
    """Ноги плана роутера (`dex/router.Book.plan`) → ноги маршрута контракта [(bps, [(пул, токен выхода)])]."""
    return [(int(l["bps"]), [(a, t) for a, t in l["hops"]]) for l in plan_legs]


def position_slot(market_id: str, borrower: str) -> int:
    """Слот position[id][borrower] + 1: borrowShares (младшие 128 бит) | collateral (старшие 128).
    keccak(borrower · keccak(id · 2)) + 1 — сверено с position() 8/8 (v1 ALS 07.11, блоки 54155414/15)."""
    inner = keccak(bytes.fromhex(market_id[2:].rjust(64, "0")) + POSITION_SLOT.to_bytes(32, "big"))
    return int.from_bytes(keccak(bytes(12) + bytes.fromhex(borrower[2:].rjust(40, "0")) + inner), "big") + 1


def guard_predicate(morpho: str, market_id: str, borrower: str, shares: int, frac: float = 0.5) -> dict:
    """У цели осталось ≥ frac её долей долга (не взята Atlas или конкурентом раньше нас в том же блоке). frac ≥ 1 — порог
    `shares` ровно, без float (17.12: доли ≥ 2^53 — float терял младшие разряды точной границы)."""
    v = int(shares) if frac >= 1.0 else int(shares * frac)
    return pred_storage(morpho, position_slot(market_id, borrower), ">=", max(1, v), LOW128)


def collateral_predicate(morpho: str, market_id: str, borrower: str, collateral: int) -> dict:
    """Залог цели не вырос (тот же слот, старшие 128 бит): заёмщик довнёс залог → позиция могла стать здоровой, Morpho
    откатится (Lite V3 с 16.12 позицию не читает), а газ заплачен (ревью 15.12 M1 п.3). Ликвидация залог только уменьшает — условие не мешает."""
    return pred_storage(morpho, position_slot(market_id, borrower), "<=", int(collateral) << 128, LOW128 << 128)


def collateral_min_predicate(morpho: str, market_id: str, borrower: str, seized: int) -> dict:
    """Залог цели ≥ нашего `seizedAssets` (16.12, размер от ядра): цель частично взяли раньше нас и залога меньше
    изъятия → Morpho откатился бы (переполнение), а газ платится; со стражем tx просто не включается."""
    return pred_storage(morpho, position_slot(market_id, borrower), ">=", int(seized) << 128, LOW128 << 128)
