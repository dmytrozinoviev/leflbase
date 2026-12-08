"""BR6 (2026-10-05): приёмка calldata движка на призе cbZEC 28.09 — eth_call на архивном узле Base.

Почему не форк Foundry: код cbZEC `0xB2000000…cb2EC` — один байт 0xEF, это нативный токен Base (вызовы
исполняет сам узел). revm его не знает → любой transfer cbZEC на форке = OpcodeNotFound, даже у маршрута
победителя (contracts/foundry/MorphoLiquidatorV5Zec.fork.t.sol проверяет только предпроверку в N*−1).

Здесь: eth_call(блок N*−1 = 51917435, blockOverrides {number: N*, time: ts(N*)}) — состояние конца блока
transmit'а, контекст блока N*: ровно «наша tx первой в N*». Исполняет БОЕВОЙ v5 0xABCDC1df… (в цепи с
51 895 819), вызывает его зонд scripts/br6/BR6Probe.sol — через state override зонд получает код, а в
v5 — operators[зонд] = true (слот 0 маппинга). Зонд возвращает ok, прирост USDC/cbZEC у owner, газ.

    PERIMETER_CBZEC=1 PYTHONPATH=. venv/bin/python scripts/br6_zec_fork_plan.py     # → /tmp/br6_calldata.hex
    PYTHONPATH=. venv/bin/python scripts/br6_zec_callsim.py [/tmp/br6_calldata.hex]
"""
from __future__ import annotations

import os
import sys

import requests
from dotenv import dotenv_values
from eth_abi import decode, encode
from web3 import Web3

V5 = "0xABCDC1df8263e0F446a6132d03C3eA67445fEe81"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
CBZEC = "0xB2000000000000000000008501b13360000cb2EC"
PROBE = "0x00000000000000000000000000000000B6B6B6B6"
FORK_BLOCK, NSTAR, TS_NSTAR = 51917435, 51917436, 1790624219
BORROWER = "0xC8CaD81E488dA2eBd8D63B22852F2F02629c849b"
MP = (USDC, CBZEC, "0xa3CB2d7204F47a468B82C6fAb1CA9675e9F7A272",
      "0x46415998764C29aB2a25CbeA6254146D50D22687", 625 * 10 ** 15)
WINNER_SEIZED, WINNER_PROFIT = 3_041_117_040, 2_534_625_202         # 30.4111704 cbZEC; USDC до газа
P_ZEC_USDC_SS3 = "0x0Fc47C17AF86078d809358db1b4db2DeBC988566"
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIQ_SIG = "liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,(uint256,(uint8,address,address,bytes)[])[])"


def _urls() -> list[str]:
    env = dotenv_values(os.path.join(_HERE, "..", ".env"))
    return [u.strip('"') for u in (env.get("RPC_INFURA"), env.get("RPC_DRPC_KEY"), env.get("RPC_WARM"),
                                   "https://base.gateway.tenderly.co") if u]


def _owner(url: str) -> str:
    r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
        {"to": V5, "data": "0x" + Web3.keccak(text="owner()")[:4].hex()}, hex(FORK_BLOCK)]}, timeout=30).json()
    return Web3.to_checksum_address("0x" + r["result"][-40:])


def sim(url: str, liq_cd: bytes, own: str, nstar: bool) -> tuple:
    code = open(os.path.join(_HERE, "br6", "BR6Probe.runtime.hex")).read().strip()
    slot = Web3.keccak(encode(["address", "uint256"], [PROBE, 0])).hex()
    data = Web3.keccak(text="run(address,bytes,address,address,address)")[:4] + encode(
        ["address", "bytes", "address", "address", "address"], [V5, liq_cd, USDC, CBZEC, own])
    params = [{"from": "0x000000000000000000000000000000000000dEaD", "to": PROBE, "data": "0x" + data.hex(),
               "gas": hex(30_000_000)}, hex(FORK_BLOCK),
              {PROBE: {"code": code}, V5: {"stateDiff": {"0x" + slot.removeprefix("0x"): "0x" + "0" * 63 + "1"}}}]
    if nstar:
        params.append({"number": hex(NSTAR), "time": hex(TS_NSTAR)})
    r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": params},
                      timeout=60).json()
    if "error" in r:
        raise RuntimeError(str(r["error"])[:200])
    ok, d_loan, d_coll, gas, _ret = decode(["bool", "uint256", "uint256", "uint256", "bytes"],
                                           bytes.fromhex(r["result"][2:]))
    return ok, d_loan, d_coll, gas


def winner_calldata() -> bytes:
    legs = [(0, [(0, P_ZEC_USDC_SS3, USDC, b"")])]
    return Web3.keccak(text=_LIQ_SIG)[:4] + encode(
        ["(address,address,address,address,uint256)", "address", "uint256", "uint256", "uint256", "uint256",
         "(uint256,(uint8,address,address,bytes)[])[]"],
        [MP, BORROWER, WINNER_SEIZED, 0, 0, 0, legs])


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/br6_calldata.hex"
    engine = bytes.fromhex(open(path).read().strip().removeprefix("0x"))
    last = None
    for url in _urls():
        host = url.split("/")[2]
        try:
            own = _owner(url)
            cases = [("engine @N* top", engine, True), ("winner route via v5 @N* top", winner_calldata(), True),
                     ("engine @N*-1 (transmit block)", engine, False)]
            print(f"node {host}, v5 {V5}, owner {own}")
            for name, cd, nstar in cases:
                ok, d_loan, d_coll, gas = sim(url, cd, own, nstar)
                print(f"  {name:32s} ok={ok} profit {d_loan / 1e6:>10,.2f} USDC  leftover {d_coll / 1e8:.8f} cbZEC  "
                      f"gas {gas:,}")
            print(f"  winner's own profit (chain)      {WINNER_PROFIT / 1e6:>10,.2f} USDC (до газа 0.173 ETH)")
            return
        except Exception as e:                          # узел без архива / без blockOverrides — следующий
            last = e
            print(f"  {host}: {str(e)[:160]}")
    sys.exit(f"no node answered: {last}")


if __name__ == "__main__":
    main()
