"""VTG-P (16.11.2026): бесплатен ли проигрыш условной tx, которую обошёл конкурент В ТОМ ЖЕ блоке.

Повод — гонка cbETH/AERO на transmit (разбор 16.11): победители — стоящие validity tx с условием на ответ
оракула, проигравшие в блок почти не попадают. Для нас (VT2 + страж VTG2 на borrowShares) несущее допущение:
tx B с условием «триггер случился И слот конкурента не изменился», которую обошла tx C с бОльшими чаевыми
в том же блоке, НЕ включается и ничего не стоит.

Роли (модель гонки на WETH, без чужих контрактов):
  A — «transmit»: WETH.deposit(1 wei) → меняет слот balanceOf[A], малые чаевые
  C — «конкурент»: условие balanceOf[A] > текущего; WETH.deposit(1 wei) → меняет balanceOf[C]; чаевые выше B
  B — «мы»: условие balanceOf[A] > текущего И balanceOf[C] == текущему (страж); WETH.deposit(1 wei)
Варианты:
  guard   — как выше. Ожидание: A, C в одном блоке подряд; B не включена, nonce/баланс B не изменились.
  noguard — контроль: B без стража (только триггер). Ожидание: B ложится за C (страж и правда что-то отсекает).

Запуск локально (наши RPC не трогаем; отправка — mainnet-sequencer, чтение — mainnet.base.org/publicnode):
  python3 scripts/vt_guard_probe.py --keys ~/probes_local/vtg/keys.json --out ~/probes_local/vtg/run.jsonl        # план
  python3 scripts/vt_guard_probe.py ... --go                                                                       # отправка
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

import requests
from eth_account import Account
from eth_utils import keccak

CHAIN_ID = 8453
WETH = "0x4200000000000000000000000000000000000006"
SEQ = "https://mainnet-sequencer.base.org"
READ = ["https://mainnet.base.org", "https://base-rpc.publicnode.com"]
DEPOSIT = bytes.fromhex("d0e30db0")
GAS = 60000

_s = requests.Session()


def rpc(method, params, url=None, timeout=10):
    urls = [url] if url else READ
    last = None
    for u in urls:
        try:
            r = _s.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout).json()
        except Exception as e:  # noqa: BLE001
            last = {"error": {"message": f"{type(e).__name__}: {e}"[:200]}}
            continue
        if url or "error" not in r:
            return r
        last = r
    return last


def res(method, params, url=None):
    r = rpc(method, params, url)
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error']}")
    return r["result"]


def head():
    return int(res("eth_blockNumber", []), 16)


def base_fee():
    return int(res("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)


def bal(a):
    return int(res("eth_getBalance", [a, "latest"]), 16)


def nonce(a):
    return int(res("eth_getTransactionCount", [a, "latest"]), 16)


def slot_of(addr):
    return "0x" + keccak(bytes(12) + bytes.fromhex(addr[2:]) + (3).to_bytes(32, "big")).hex().removeprefix("0x")


def storage(slot):
    return int(res("eth_getStorageAt", [WETH, slot, "latest"]), 16)


def sign(acct, to, value, data, gas, tip, n, bf):
    tx = {"chainId": CHAIN_ID, "type": 2, "nonce": n, "to": to, "value": value, "data": data, "gas": gas,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": bf * 3 + tip}
    s = acct.sign_transaction(tx)
    raw = getattr(s, "raw_transaction", None) or s.rawTransaction
    return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")


def receipt(h, until):
    while time.time() < until:
        r = rpc("eth_getTransactionReceipt", [h])
        if r and r.get("result"):
            return r["result"]
        time.sleep(0.25)
    return None


def wait_ok(h, what, sec=30):
    r = receipt(h, time.time() + sec)
    if not r or r.get("status") != "0x1":
        raise RuntimeError(f"{what}: нет успешной квитанции {h}: {r}")
    return r


def st_pred(slot, op, v):
    return {"type": "storage", "params": {"address": WETH, "slot": slot, "op": op, "value": hex(v)}}


def xfer_mode(args, A, B, C, emit):
    """Дешёвый вариант (21k газа): триггер — nonce(A) вырос (A шлёт перевод себе); C — перевод себе;
    страж B — balance(C) не изменился (газ C его меняет). Нужен, когда пул вытесняет ожидающие при низких чаевых."""
    variants = ["guard", "noguard"]
    for i in range(args.trials):
        v = variants[i % len(variants)]
        try:
            bf = base_fee()
            hd = head()
            nA, nB, nC = nonce(A.address), nonce(B.address), nonce(C.address)
            balC, bB0 = bal(C.address), bal(B.address)
            ub = {"type": "block_number", "params": {"op": "<=", "value": hex(hd + args.lifetime_blocks)}}
            trig = {"type": "nonce", "params": {"address": A.address, "op": ">", "value": hex(nA)}}
            grd = {"type": "balance", "params": {"address": C.address, "op": "=", "value": hex(balC)}}
            raw_c, h_c = sign(C, C.address, 0, b"", 21000, int(args.tip_c_gwei * 1e9), nC, bf)
            raw_b, h_b = sign(B, B.address, 0, b"", 21000, int(args.tip_b_gwei * 1e9), nB, bf)
            rc = rpc("base_sendRawTransactionValidity", [raw_c, {"validity": [trig, ub]}], url=SEQ)
            vb = [trig, grd, ub] if v == "guard" else [trig, ub]
            rb = rpc("base_sendRawTransactionValidity", [raw_b, {"validity": vb}], url=SEQ)
            if "error" in rc or "error" in rb:
                emit({"ev": "vt_error", "i": i, "v": v, "c": rc.get("error"), "b": rb.get("error")})
                time.sleep(3)
                continue
            time.sleep(1.0)
            raw_a, h_a = sign(A, A.address, 0, b"", 21000, int(args.tip_a_gwei * 1e9), nA, bf)
            rpc("eth_sendRawTransaction", [raw_a], url=SEQ)
            until = time.time() + args.lifetime_blocks * 0.2 + 5
            r_a, r_c, r_b = receipt(h_a, until), receipt(h_c, until), receipt(h_b, until)
            while head() <= hd + args.lifetime_blocks + 2:
                time.sleep(0.5)
            r_b = r_b or receipt(h_b, time.time() + 2)
            d = {"ev": "trial", "mode": "xfer", "i": i, "v": v,
                 "tips": [args.tip_a_gwei, args.tip_c_gwei, args.tip_b_gwei]}
            for k, rr in (("a", r_a), ("c", r_c), ("b", r_b)):
                d[k] = (int(rr["blockNumber"], 16), int(rr["transactionIndex"], 16), rr["status"]) if rr else None
            d["b_nonce_moved"] = nonce(B.address) != nB
            d["b_spent_wei"] = bB0 - bal(B.address)
            if v == "guard":
                d["ok"] = bool(r_a and r_c and not r_b and not d["b_nonce_moved"] and d["b_spent_wei"] == 0
                               and r_a["blockNumber"] == r_c["blockNumber"])
            else:
                d["ok"] = bool(r_a and r_c and r_b)
            emit(d)
        except Exception as e:  # noqa: BLE001
            emit({"ev": "trial_exc", "i": i, "v": v, "err": f"{type(e).__name__}: {e}"[:300]})
            time.sleep(3)
    emit({"ev": "end", "bal_eth": {k: bal(a.address) / 1e18 for k, a in (("A", A), ("B", B), ("C", C))}})
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["weth", "xfer"], default="weth")
    ap.add_argument("--keys", required=True, help="json {A,B,C}: приватные ключи пробных кошельков")
    ap.add_argument("--out", required=True)
    ap.add_argument("--trials", type=int, default=9)
    ap.add_argument("--tip-a-gwei", type=float, default=0.02)
    ap.add_argument("--tip-c-gwei", type=float, default=0.08)
    ap.add_argument("--tip-b-gwei", type=float, default=0.04)
    ap.add_argument("--fund-c-eth", type=float, default=0.00008)
    ap.add_argument("--lifetime-blocks", type=int, default=25)
    ap.add_argument("--go", action="store_true")
    args = ap.parse_args()

    keys = json.load(open(os.path.expanduser(args.keys)))
    A, B, C = (Account.from_key(keys[k]) for k in ("A", "B", "C"))
    out = open(os.path.expanduser(args.out), "a", buffering=1)

    def emit(d):
        d["t"] = round(time.time(), 3)
        out.write(json.dumps(d) + "\n")
        print(json.dumps(d), flush=True)

    bf = base_fee()
    per_tx = GAS * (bf + int(args.tip_c_gwei * 1e9))
    plan = {"ev": "plan", "A": A.address, "B": B.address, "C": C.address,
            "bal_eth": {k: bal(a.address) / 1e18 for k, a in (("A", A), ("B", B), ("C", C))},
            "base_gwei": bf / 1e9, "trials": args.trials, "fund_c_eth": args.fund_c_eth,
            "worst_total_eth": round((args.trials * 3 + 2) * per_tx / 1e18, 7)}
    emit(plan)
    if not args.go:
        print("план выше; отправка — с --go")
        return 0
    if args.mode == "xfer":
        return xfer_mode(args, A, B, C, emit)

    # 0. газ на C (из A), если нужно
    if bal(C.address) < args.fund_c_eth * 1e18 / 2:
        raw, h = sign(A, C.address, int(args.fund_c_eth * 1e18), b"", 21000, int(args.tip_a_gwei * 1e9),
                      nonce(A.address), bf)
        res("eth_sendRawTransaction", [raw], url=SEQ)
        wait_ok(h, "перевод на C")
        emit({"ev": "fund_c", "tx": h})

    sA, sC = slot_of(A.address), slot_of(C.address)
    # слоты должны быть ненулевыми и совпадать с balanceOf — первый deposit A и C
    for acct, sl, nm in ((A, sA, "A"), (C, sC, "C")):
        if storage(sl) == 0:
            raw, h = sign(acct, WETH, 1, DEPOSIT, GAS, int(args.tip_a_gwei * 1e9), nonce(acct.address), base_fee())
            res("eth_sendRawTransaction", [raw], url=SEQ)
            wait_ok(h, f"deposit {nm}")
        bo = int(res("eth_call", [{"to": WETH, "data": "0x70a08231" + "00" * 12 + acct.address[2:].lower()},
                                  "latest"]), 16)
        emit({"ev": "slot_check", "who": nm, "slot": sl, "storage": storage(sl), "balanceOf": bo,
              "ok": storage(sl) == bo > 0})

    variants = ["guard", "guard", "noguard"]
    for i in range(args.trials):
        v = variants[i % len(variants)]
        try:
            bf = base_fee()
            hd = head()
            nA, nB, nC = nonce(A.address), nonce(B.address), nonce(C.address)
            curA, curC = storage(sA), storage(sC)
            bB0 = bal(B.address)
            ub = {"type": "block_number", "params": {"op": "<=", "value": hex(hd + args.lifetime_blocks)}}
            trig = st_pred(sA, ">", curA)
            raw_c, h_c = sign(C, WETH, 1, DEPOSIT, GAS, int(args.tip_c_gwei * 1e9), nC, bf)
            raw_b, h_b = sign(B, WETH, 1, DEPOSIT, GAS, int(args.tip_b_gwei * 1e9), nB, bf)
            vb = [trig, st_pred(sC, "=", curC), ub] if v == "guard" else [trig, ub]
            rc = rpc("base_sendRawTransactionValidity", [raw_c, {"validity": [trig, ub]}], url=SEQ)
            rb = rpc("base_sendRawTransactionValidity", [raw_b, {"validity": vb}], url=SEQ)
            if "error" in rc or "error" in rb:
                emit({"ev": "vt_error", "i": i, "v": v, "c": rc.get("error"), "b": rb.get("error")})
                time.sleep(3)
                continue
            time.sleep(1.0)
            raw_a, h_a = sign(A, WETH, 1, DEPOSIT, GAS, int(args.tip_a_gwei * 1e9), nA, bf)
            ra = rpc("eth_sendRawTransaction", [raw_a], url=SEQ)
            if "error" in ra:
                emit({"ev": "a_error", "i": i, "err": ra["error"]})
            until = time.time() + args.lifetime_blocks * 0.2 + 5
            r_a = receipt(h_a, until)
            r_c = receipt(h_c, until)
            r_b = receipt(h_b, until)
            while head() <= hd + args.lifetime_blocks + 2:   # окно B истекло → nonce/баланс B окончательны
                time.sleep(0.5)
            r_b = r_b or receipt(h_b, time.time() + 2)
            d = {"ev": "trial", "i": i, "v": v, "tips": [args.tip_a_gwei, args.tip_c_gwei, args.tip_b_gwei],
                 "h_a": h_a, "h_c": h_c, "h_b": h_b}
            for k, rr in (("a", r_a), ("c", r_c), ("b", r_b)):
                d[f"{k}"] = (int(rr["blockNumber"], 16), int(rr["transactionIndex"], 16), rr["status"]) if rr else None
            d["b_nonce_moved"] = nonce(B.address) != nB
            d["b_spent_wei"] = bB0 - bal(B.address)
            if v == "guard":
                d["ok"] = bool(r_a and r_c and not r_b and not d["b_nonce_moved"] and d["b_spent_wei"] == 0
                               and r_a["blockNumber"] == r_c["blockNumber"])
            else:
                d["ok"] = bool(r_a and r_c and r_b)
            emit(d)
        except Exception as e:  # noqa: BLE001
            emit({"ev": "trial_exc", "i": i, "v": v, "err": f"{type(e).__name__}: {e}"[:300]})
            time.sleep(3)
    emit({"ev": "end", "bal_eth": {k: bal(a.address) / 1e18 for k, a in (("A", A), ("B", B), ("C", C))}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
