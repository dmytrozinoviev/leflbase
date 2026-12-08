"""MW-GOV-SHADOW (27.10): код MoonwellLiquidatorV2 для eth_call с подменой кода (без деплоя).

Берёт deployedBytecode + immutableReferences из артефакта forge (contracts/out_forge — в .gitignore, на прод не
едет) и пишет abi/MoonwellLiquidatorV2.runtime.json. Порядок immutable — по id AST (= порядок объявления:
MORPHO, GOVERNOR, COMPTROLLER, WETH, owner); на старте тени он проверяется геттерами под той же подменой.

    python scripts/mw_v2_runtime_export.py
"""
from __future__ import annotations

import json
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(_HERE, "..", "contracts", "out_forge", "MoonwellLiquidatorV2.sol", "MoonwellLiquidatorV2.json")
DST = os.path.join(_HERE, "..", "abi", "MoonwellLiquidatorV2.runtime.json")
NAMES = ("MORPHO", "GOVERNOR", "COMPTROLLER", "WETH", "owner")


def main() -> None:
    art = json.load(open(SRC))
    db = art["deployedBytecode"]
    refs = db["immutableReferences"]
    ids = sorted(refs, key=int)
    assert len(ids) == len(NAMES), ids
    out = {"object": db["object"], "immutables": {n: refs[i] for n, i in zip(NAMES, ids)},
           "abi": [x for x in art["abi"] if x.get("name") in ("simulateAfterProposal", *NAMES)]}
    with open(DST, "w") as f:
        json.dump(out, f)
    print(f"{DST}: {len(db['object']) // 2 - 1} байт кода, immutables {dict(zip(NAMES, ids))}")


if __name__ == "__main__":
    main()
