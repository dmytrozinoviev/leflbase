"""MW-LITE (20.11): calldata лайта из кода движка (moonwell_shot.encode_lite_*) для E2E форк-теста
contracts/foundry/MoonwellLite.fork.t.sol (test_E*): тот же разбор маршрута в контракте, что пишет Python.

    venv/bin/python scripts/mw_lite_calldata.py   → contracts/foundry/data/mw_lite_calldata.json
"""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402
from workers import moonwell_shot as shot  # noqa: E402

config.MOONWELL_CONTRACT_V4 = True
config.MOONWELL_CONTRACT_V5 = True
USDC, WETH, CBBTC = ("0x833589fcd6edb6e08f4c7c32d4f71b54bda02913", "0x4200000000000000000000000000000000000006",
                     "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf")
MK = {"a": SimpleNamespace(underlying=USDC, symbol="USDC"), "b": SimpleNamespace(underlying=WETH, symbol="WETH"),
      "c": SimpleNamespace(underlying=CBBTC, symbol="cbBTC")}
M_USDC, M_CBXRP, M_CBBTC = ("0xedc817a28e8b93b03976fbd4a3ddbc9f7d176c22", "0xb4fb8fed5b3aaa8434f0b19b1b623d977e07e86d",
                            "0xf877acafa28c19b96727966690b2f44d35ad5976")
W_CBXRP = "0xb6af8c9a9d1e847494bc7c8f845ba4c0355251e9"
out = {
    # P1 14.11: наш раунд, 1 нога cbXRP→WETH→USDC, стражи: redeem ≥ 20k cbXRP, долг ≥ 75% (как floor_debt)
    "p1": shot.encode_lite_paid(M_USDC, M_CBXRP, "0xc00d6c06822e5d68059d6e79116b376aa440e8bf", 25437188658,
                                500_000, 0, W_CBXRP,
                                [{"amount": 0, "hops": [("0xf0844016f0e92099d3d56ee13c6a50df59e08781", "cbXRP", "WETH", "s"),
                                                        ("0xd0b53d9277642d899df5c87a3966a349a798f224", "WETH", "USDC", "s")]}],
                                MK, min_redeem=20_000 * 10**6, min_debt=int(50874377316 * 0.75)),
    # C: сухой кэш cbBTC, прямой путь, одна нога cbBTC→USDC
    "c": shot.encode_lite_liquidate(M_USDC, M_CBBTC, "0x7b6300131a4f4002545ff420ba5100d4a8779223", 4552184479,
                                    500_000, 0,
                                    [{"amount": 0, "hops": [("0xfbb6eed8e7aa03b138556eedaf5d271a5e1e43ef", "cbBTC", "USDC", "u")]}],
                                    MK, min_redeem=1),
}
p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "contracts/foundry/data/mw_lite_calldata.json")
json.dump({k: "0x" + v.hex() for k, v in out.items()}, open(p, "w"), indent=1)
print(p, {k: len(v) for k, v in out.items()})
