#!/usr/bin/env python3
"""BR14a (2026-10-07): газ наших планов v5 против победителей открытых ликвидаций Morpho Base.

Вопрос (BR0 §5.13, BR13 Q4). Лидер `0x0d35bdf9` тратит 0.42–0.82M газа против нашего ЛИМИТА 1.07–1.8M — при том
же % приза у него вдвое больше gwei. Чаевые списываются с фактического газа (gasUsed), а баланс полосы узел
резервирует под gasLimit × maxFee, и урезка ставки (`clamp_fee_to_balance`) делит баланс на лимит. Разрыв
раскладывается на три множителя — каждый лечится по-своему:
  1. лимит / факт      — запас MORPHO_V5_GAS_LIMIT_MULT (1.3) и надбавки модели: `.env`;
  2. модель / факт     — точность `gas_estimate` (делитель ставки): константы `v5_pools`;
  3. наш факт / победитель — сам маршрут (ноги, хопы, площадки): код / контракт → BR14b.

Источники (только чтение, RPC — квитанции и tx победителей):
  • --br9  probe.jsonl реплея BR9e (30 сут, тики + колпак 8% = настройки прода с R8b): по событию наш план
    (`plan_gas`, `plan_legs`, ноги/хопы), газ исполнения нашего calldata зондом (`sim_gas`), победитель (`win_gas`);
  • --br13 probe.jsonl BR13 (26.08–07.10): все не-Atlas ликвидации — профиль газа победителей и лидера.
Наш полный газ = sim_gas (исполнение внутри зонда) + 21 000 + calldata (16/4 газа за байт; calldata собирается
по ногам плана с реальными суммами, адреса рынка — заглушки той же длины). L1-плата Base в ставку не входит.

  prod_probe_run.sh br14a probes/bin/br14a_gas_probe.py probes/bin/br14a_report.py \\
      --br9 ~/probes/br9e_20261005_1328/probe.jsonl --br13 ~/probes/br13_20261007_1149/probe.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import time

import requests
from dotenv import dotenv_values
from eth_abi import encode
from eth_utils import keccak

V5 = "0xabcdc1df8263e0f446a6132d03c3ea67445fee81"
LEADER = "0x0d35bdf9"
LIQ_SIG = ("liquidate((address,address,address,address,uint256),address,uint256,uint256,uint256,uint256,"
           "(uint256,(uint8,address,address,bytes)[])[])")
T = {k: "0x" + keccak(text=s).hex() for k, s in {
    "v3": "Swap(address,address,int256,int256,uint160,uint128,int24)",                      # UniV3 / Slipstream / Pancake
    "pcs3": "Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)",     # PancakeV3 (с протокольной комиссией)
    "v2": "Swap(address,uint256,uint256,uint256,uint256,address)",                          # UniV2-клоны
    "aero2": "Swap(address,address,uint256,uint256,uint256,uint256)",                       # Aerodrome classic
    "v4": "Swap(bytes32,address,int128,int128,uint160,uint128,int24,uint24)",               # Uniswap V4
    "bal": "Swap(bytes32,address,address,uint256,uint256)",                                 # Balancer V2
    "flash_morpho": "FlashLoan(address,address,uint256)",
    "transfer": "Transfer(address,address,uint256)",
}.items()}
ADDR = "0x" + "11" * 20


def our_calldata(ev: dict) -> bytes:
    """Calldata v5 по ногам плана: длина точная, нулевые байты — как у боевого (суммы реальные)."""
    legs_in = ev.get("plan_legs") or []
    n = len(legs_in)
    legs = [(0 if i == n - 1 else int(lg["amount"]), [(0, h[0], ADDR, b"") for h in lg["hops"]])
            for i, lg in enumerate(legs_in)]
    return keccak(text=LIQ_SIG)[:4] + encode(
        ["(address,address,address,address,uint256)", "address", "uint256", "uint256", "uint256", "uint256",
         "(uint256,(uint8,address,address,bytes)[])[]"],
        [(ADDR, ADDR, ADDR, ADDR, 860 * 10 ** 15), ev["borrower"], int(ev.get("plan_seized") or 1),
         10 ** 6, 1_790_000_000, 0, legs])


def intrinsic(cd: bytes) -> int:
    return 21_000 + sum(4 if b == 0 else 16 for b in cd)


class Rpc:
    def __init__(self, urls: list):
        self.urls, self.i, self.n, self.fail = urls, 0, 0, 0

    def __call__(self, method: str, params: list, tries: int = 6):
        err = None
        for k in range(tries):
            url = self.urls[self.i % len(self.urls)]
            try:
                self.n += 1
                r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  timeout=30).json()
                if r.get("result") is not None:
                    return r["result"]
                err = str(r.get("error") or r)[:120]
            except Exception as ex:     # noqa: BLE001
                err = str(ex)[:120]
            self.i += 1
            time.sleep(min(6.0, 0.5 * (k + 1)))
        self.fail += 1
        raise RuntimeError(f"{method}: {err}")


def tx_profile(rpc: Rpc, h: str) -> dict:
    tx = rpc("eth_getTransactionByHash", [h])
    rc = rpc("eth_getTransactionReceipt", [h])
    cd = bytes.fromhex((tx.get("input") or "0x")[2:])
    sw = {k: 0 for k in ("v3", "pcs3", "v2", "aero2", "v4", "bal")}
    flash = transfers = 0
    pools = set()
    for lg in rc.get("logs", []):
        t0 = lg["topics"][0] if lg["topics"] else ""
        for k in sw:
            if t0 == T[k]:
                sw[k] += 1
                pools.add(lg["address"].lower())
        flash += t0 == T["flash_morpho"]
        transfers += t0 == T["transfer"]
    return {"w_used": int(rc["gasUsed"], 16), "w_limit": int(tx["gas"], 16), "w_cd": len(cd),
            "w_intr": intrinsic(cd), "w_status": int(rc.get("status", "0x1"), 16),
            "w_swaps": sum(sw.values()), "w_sw": {k: v for k, v in sw.items() if v}, "w_pools": len(pools),
            "w_flash": flash, "w_transfers": transfers, "w_logs": len(rc.get("logs", [])),
            "w_to": (tx.get("to") or "").lower(), "w_from": (tx.get("from") or "").lower(),
            "w_sel": "0x" + cd[:4].hex()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--br9", required=True)
    ap.add_argument("--br13", required=True)
    ap.add_argument("--dotenv", default=os.environ.get("BR9_DOTENV") or "/opt/le-base/.env")
    a = ap.parse_args()
    env = dotenv_values(a.dotenv)
    mult = float(env.get("MORPHO_V5_GAS_LIMIT_MULT") or 1.3)
    urls = [u.strip().strip('"') for u in (env.get("RPC_INFURA"), env.get("RPC_DRPC_KEY"),
                                           env.get("RPC_BLASTAPI"), "https://base.gateway.tenderly.co") if u]
    rpc = Rpc(urls)
    out = open(a.out, "w")
    seen: set = set()
    t0 = time.time()

    n_ev = 0
    for line in open(a.br9):
        ev = json.loads(line) if line.strip() else {}
        if ev.get("k") != "ev" or not ev.get("sim_gas") or not ev.get("plan_gas") or ev.get("seg") == "atlas":
            continue
        cd = our_calldata(ev)
        row = {"k": "ev", "src": "br9e", "tx": ev["tx"], "bn": ev["bn"], "ts": ev["ts"], "pair": ev["pair"],
               "cls": ev.get("cls"), "prem_usd": ev.get("prem_usd"), "est_usd": ev.get("est_usd"),
               "tip_gwei": ev.get("tip_gwei"), "legs": ev.get("legs"),
               "hops": sum(len(lg["hops"]) for lg in ev.get("plan_legs") or []),
               "venues": sorted({h[3] for lg in ev.get("plan_legs") or [] for h in lg["hops"]}),
               "plan_gas": ev["plan_gas"], "limit": max(ev["plan_gas"], int(ev["plan_gas"] * mult)),
               "sim_gas": ev["sim_gas"], "our_cd": len(cd), "our_intr": intrinsic(cd),
               "sim_ok": ev.get("cls") not in ("sim_revert", "sim_skip"), "mult": mult}
        row["our_used"] = row["sim_gas"] + row["our_intr"]
        try:
            row.update(tx_profile(rpc, ev["tx"]))
        except Exception as ex:     # noqa: BLE001  сбой RPC — третий исход, не ноль
            row["rpc_fail"] = str(ex)[:120]
        row["leader"] = LEADER in (row.get("w_from", ev.get("from", "")) + row.get("w_to", ev.get("to", "")))
        out.write(json.dumps(row) + "\n")
        seen.add(ev["tx"])
        n_ev += 1
    out.flush()
    print(f"[BR14a] br9e событий {n_ev}, rpc {rpc.n}, сбоев {rpc.fail}, {time.time() - t0:.0f} с", flush=True)

    n_liq = 0
    for line in open(a.br13):
        r = json.loads(line) if line.strip() else {}
        for lq in r.get("liqs") or []:
            if lq.get("atlas") or lq.get("unknown_tx") or not lq.get("tx") or lq["tx"] in seen:
                continue
            seen.add(lq["tx"])
            row = {"k": "liq", "src": "br13", "tx": lq["tx"], "bn": lq["blk"], "pair": lq["pair"],
                   "prem_usd": lq.get("prem_usd"), "tip_gwei": lq.get("tip_gwei"), "rel": lq.get("rel"),
                   "cls": r.get("cls")}
            try:
                row.update(tx_profile(rpc, lq["tx"]))
            except Exception as ex:     # noqa: BLE001
                row["rpc_fail"] = str(ex)[:120]
            row["leader"] = LEADER in (row.get("w_from", lq.get("from", "")) + row.get("w_to", lq.get("to", "")))
            out.write(json.dumps(row) + "\n")
            n_liq += 1
    out.write(json.dumps({"k": "meta", "br9": a.br9, "br13": a.br13, "ev": n_ev, "liq": n_liq, "mult": mult,
                          "rpc": rpc.n, "rpc_fail": rpc.fail, "sec": round(time.time() - t0)}) + "\n")
    print(f"[BR14a] br13 ликвидаций {n_liq}, rpc {rpc.n}, сбоев {rpc.fail}, {time.time() - t0:.0f} с", flush=True)


if __name__ == "__main__":
    main()
