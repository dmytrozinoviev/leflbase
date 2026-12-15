"""Векторы форка Lite V3 на блоках пролива 03–06.12 (сессия 4, план сессий §4) из квитанций сбора сессии 2. Без сети.

Запуск: python3 fork_vectors.py <data/ сбора (inputs.json, receipts.jsonl)> <выход vectors.json> [N]

Берём победителей Morpho вне Atlas в порядке inputs.json (cbBTC по марже первыми): одна ликвидация в tx, её свопы —
только пулы V3 (Uniswap/SlipStream — топик Uniswap, Pancake — свой), 1–2 свопа подряд (одна нога, ≤ 2 хопа: сравнимо с
одиночкой Lite). Токены пулов и цепочку «залог → … → заём» проверяет сам форк-тест (`contracts/test/
MorphoLiteV3.fork.t.sol`): чтение token0/token1 на форке. Вектор: tx победителя (форк — перед ней), заёмщик, рынок,
изъятый залог (наш maxSeized), газ победителя, пулы и направления свопов.
"""
import json
import sys

from eth_utils import keccak

MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
T_LIQ = "0x" + keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
T_SWAP_UNI = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
T_SWAP_PCS = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex()
MAX_SWAPS = 2


def words(data: str) -> list[int]:
    d = data[2:]
    return [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]


def signed(x: int) -> int:
    return x - (1 << 256) if x >= 1 << 255 else x


def vector(h: str, rc: dict) -> dict | None:
    if rc.get("status") not in (1, "0x1", True) or (rc.get("to") or "").lower() == ATLAS:
        return None
    liq = [lg for lg in rc["logs"] if lg[0] == MORPHO and lg[1] and lg[1][0] == T_LIQ]
    swaps = [lg for lg in rc["logs"] if lg[1] and lg[1][0] in (T_SWAP_UNI, T_SWAP_PCS)]
    if len(liq) != 1 or not 1 <= len(swaps) <= MAX_SWAPS:
        return None
    _a, topics, data = liq[0]
    w = words(data)                                  # repaidAssets, repaidShares, seizedAssets, badDebt…
    pools, zf1 = [], []
    for addr, _t, d in swaps:
        a0 = signed(words(d)[0])
        pools.append(addr)
        zf1.append(a0 > 0)                           # пулу пришёл token0 → продавали token0
    return {"tx": h, "blk": int(rc["blk"]), "idx": int(rc["idx"]), "id": topics[1],
            "borrower": "0x" + topics[3][-40:], "repaid": str(w[0]), "seized": str(w[2]), "gas": int(rc["gas"]),
            "egp": int(rc["egp"]), "pools": pools, "zf1": zf1}


def main(d: str, out: str, n: int = 12) -> None:
    inp = json.load(open(f"{d}/inputs.json"))
    order = [h for h, p in inp["txs"] if p == 1]
    rank = {h: i for i, h in enumerate(order)}
    got: dict[str, dict] = {}
    for line in open(f"{d}/receipts.jsonl"):
        try:
            h, rc = json.loads(line)
        except (ValueError, TypeError):
            continue                                 # оборванная строка сбора
        if h in rank and rc and (v := vector(h, rc)):
            got[h] = v
    vs = sorted(got.values(), key=lambda v: rank[v["tx"]])[:n]
    json.dump({"n": len(vs), "v": vs}, open(out, "w"), indent=1)
    print(f"кандидатов {len(order)}, годных {len(got)}, в векторах {len(vs)} "
          f"(свопов 1: {sum(len(v['pools']) == 1 for v in vs)}, 2: {sum(len(v['pools']) == 2 for v in vs)})")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 12)
