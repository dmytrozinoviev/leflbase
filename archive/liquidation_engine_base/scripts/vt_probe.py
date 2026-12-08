"""VT (05.11.2026): проба validity transactions Base после Denim — пересчитывает ли сборщик условие ВНУТРИ блока.

Вопрос: tx B, отправленная заранее через `base_sendRawTransactionValidity` с условием на состояние, которое меняет
наша tx A, — ложится в ТОТ ЖЕ блок сразу за A (условие пересчитывается после каждой tx), в следующий (проверка на
старте сборки блока) или позже (опрос пула)?

Кошельки — пробные A/B из ~/probes/c3/keys.json (НЕ движка: nonce прода не трогаем, рестарт не нужен).
Пробник ждёт пополнения A (≥ --min-fund ETH), сам переводит часть на B.

Варианты (по кругу):
  st_hi  — storage: WETH.balanceOf[A] (слот keccak(A,3)) > текущего; A = WETH.deposit(1 wei); tip B > tip A
  st_lo  — то же, tip B < tip A
  nc_hi  — nonce(A) > текущего; tip B > tip A
  ctl    — storage ≥ текущего (истинно сразу): базовая задержка приёма validity tx, A не шлётся

Запуск (на сервере, через раннер):
  prod_probe_run.sh vt probes/bin/vt_probe.py probes/bin/vt_report.py --trials 30
Только наши две tx на попытку; газ ≈ 66k × (base + tip) ≈ $0.01–0.02 за попытку.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

import requests
from eth_account import Account
from eth_utils import keccak

CHAIN_ID = 8453
WETH = "0x4200000000000000000000000000000000000006"
SEQ = "https://mainnet-sequencer.base.org"
READ = ["https://mainnet.base.org", "https://base-rpc.publicnode.com"]
KEYS = "/home/ubuntu/probes/c3/keys.json"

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


def h32(x: int) -> str:
    return "0x" + x.to_bytes(32, "big").hex()


def head() -> int:
    return int(res("eth_blockNumber", []), 16)


def base_fee() -> int:
    return int(res("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)


def bal(a):
    return int(res("eth_getBalance", [a, "latest"]), 16)


def nonce(a):
    return int(res("eth_getTransactionCount", [a, "latest"]), 16)


def sign(acct, to, value, data, gas, tip, n):
    mf = base_fee() * 3 + tip
    tx = {"chainId": CHAIN_ID, "type": 2, "nonce": n, "to": to, "value": value, "data": data, "gas": gas,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": mf}
    s = acct.sign_transaction(tx)
    raw = getattr(s, "raw_transaction", None) or s.rawTransaction
    return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")


def receipt(h, until):
    while time.time() < until:
        r = rpc("eth_getTransactionReceipt", [h])
        if r and r.get("result"):
            return r["result"]
        time.sleep(0.2)
    return None


def wait_receipt_or_die(h, what, sec=30):
    r = receipt(h, time.time() + sec)
    if not r or r.get("status") != "0x1":
        raise RuntimeError(f"{what}: нет успешной квитанции {h}: {r}")
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--trials", type=int, default=30)
    ap.add_argument("--min-fund", type=float, default=0.0006)
    ap.add_argument("--wait-fund-h", type=float, default=12.0)
    ap.add_argument("--tip-a-gwei", type=float, default=0.05)
    ap.add_argument("--tip-hi-gwei", type=float, default=0.10)
    ap.add_argument("--tip-lo-gwei", type=float, default=0.02)
    ap.add_argument("--lifetime-blocks", type=int, default=60)
    args = ap.parse_args()

    keys = json.load(open(KEYS))
    A, B = Account.from_key(keys["A"]), Account.from_key(keys["B"])
    out = open(args.out, "a", buffering=1)

    def emit(d):
        d["t"] = time.time()
        out.write(json.dumps(d) + "\n")
        print(json.dumps(d), flush=True)

    emit({"ev": "start", "A": A.address, "B": B.address, "args": vars(args)})

    # 0. ждём пополнения A
    t_end = time.time() + args.wait_fund_h * 3600
    while bal(A.address) < args.min_fund * 1e18:
        if time.time() > t_end:
            emit({"ev": "abort", "why": "A не пополнен"})
            return 2
        time.sleep(20)
    emit({"ev": "funded", "A_wei": bal(A.address), "B_wei": bal(B.address)})

    # 1. газ на B
    if bal(B.address) < 0.0002e18:
        give = bal(A.address) * 4 // 10
        raw, h = sign(A, B.address, give, b"", 21000, int(args.tip_a_gwei * 1e9), nonce(A.address))
        res("eth_sendRawTransaction", [raw], url=SEQ)
        wait_receipt_or_die(h, "перевод на B")
        emit({"ev": "fund_b", "wei": give, "tx": h})

    # 2. слот WETH.balanceOf[A]: первый deposit + сверка storage == balanceOf
    slot = h32(int.from_bytes(keccak(bytes(12) + bytes.fromhex(A.address[2:]) + (3).to_bytes(32, "big")), "big"))
    raw, h = sign(A, WETH, 1, bytes.fromhex("d0e30db0"), 60000, int(args.tip_a_gwei * 1e9), nonce(A.address))
    res("eth_sendRawTransaction", [raw], url=SEQ)
    wait_receipt_or_die(h, "WETH deposit")
    st = int(res("eth_getStorageAt", [WETH, slot, "latest"]), 16)
    bo = int(res("eth_call", [{"to": WETH, "data": "0x70a08231" + "00" * 12 + A.address[2:].lower()}, "latest"]), 16)
    slot_ok = st == bo and st > 0
    emit({"ev": "slot_check", "slot": slot, "storage": st, "balanceOf": bo, "ok": slot_ok})

    variants = ["st_hi", "st_lo", "nc_hi", "ctl"] if slot_ok else ["nc_hi"]
    fmt = "min"                                  # формат value: min (0x1f) → pad32 при ошибке формата
    vt_err = 0
    for i in range(args.trials):
        v = variants[i % len(variants)]
        try:
            hd = head()
            nA, nB = nonce(A.address), nonce(B.address)
            cur = int(res("eth_getStorageAt", [WETH, slot, "latest"]), 16)
            hexv = (lambda x: hex(x)) if fmt == "min" else h32
            if v in ("st_hi", "st_lo"):
                pred = {"type": "storage", "params": {"address": WETH, "slot": slot, "op": ">", "value": hexv(cur)}}
            elif v == "ctl":
                pred = {"type": "storage", "params": {"address": WETH, "slot": slot, "op": ">=", "value": hexv(cur)}}
            else:
                pred = {"type": "nonce", "params": {"address": A.address, "op": ">", "value": hex(nA)}}
            ub = {"type": "block_number", "params": {"op": "<=", "value": hex(hd + args.lifetime_blocks)}}
            tip_b = args.tip_lo_gwei if v == "st_lo" else args.tip_hi_gwei
            raw_b, h_b = sign(B, B.address, 0, b"", 21000, int(tip_b * 1e9), nB)
            t_b = time.time()
            r = rpc("base_sendRawTransactionValidity", [raw_b, {"validity": [pred, ub]}], url=SEQ)
            if "error" in r and fmt == "min" and "hex" in json.dumps(r["error"]).lower():
                fmt = "pad"
                emit({"ev": "fmt_switch", "err": r["error"]})
                continue
            if "error" in r:
                emit({"ev": "vt_error", "i": i, "v": v, "err": r["error"]})
                vt_err += 1
                if vt_err >= 4:
                    emit({"ev": "abort", "why": "4 ошибки base_sendRawTransactionValidity подряд"})
                    break
                time.sleep(2)
                continue
            vt_err = 0
            h_a = None
            t_a = None
            if v != "ctl":
                time.sleep(1.0)                  # B заведомо в пуле до A (5 блоков Denim)
                raw_a, h_a = sign(A, WETH, 1, bytes.fromhex("d0e30db0"), 60000, int(args.tip_a_gwei * 1e9), nA)
                t_a = time.time()
                ra = rpc("eth_sendRawTransaction", [raw_a], url=SEQ)
                if "error" in ra:
                    emit({"ev": "a_error", "i": i, "err": ra["error"]})
            until = time.time() + args.lifetime_blocks * 0.2 + 6
            rb = receipt(h_b, until)
            ra_ = receipt(h_a, time.time() + 6) if h_a else None
            d = {"ev": "trial", "i": i, "v": v, "head_send": hd, "tip_a": args.tip_a_gwei, "tip_b": tip_b,
                 "h_a": h_a, "h_b": h_b, "t_b_send": t_b, "t_a_send": t_a}
            for k, rr in (("a", ra_), ("b", rb)):
                if rr:
                    d[f"blk_{k}"] = int(rr["blockNumber"], 16)
                    d[f"idx_{k}"] = int(rr["transactionIndex"], 16)
                    d[f"st_{k}"] = rr.get("status")
            if rb and ra_:
                d["dblk"] = d["blk_b"] - d["blk_a"]
            if rb:
                blk = res("eth_getBlockByNumber", [hex(d["blk_b"]), False])
                d["ntx_blk_b"] = len(blk.get("transactions") or [])
                d["ts_ms_b"] = int(blk["timestampMs"], 16) if blk.get("timestampMs") else None
                d["lat_b_ms"] = round(d["ts_ms_b"] - (t_a or t_b) * 1000) if d.get("ts_ms_b") else None
            emit(d)
            if not rb:                           # B не легла: ждём истечения, nonce B тот же
                while head() <= hd + args.lifetime_blocks + 2:
                    time.sleep(1)
        except Exception as e:  # noqa: BLE001
            emit({"ev": "trial_exc", "i": i, "v": v, "err": f"{type(e).__name__}: {e}"[:300]})
            time.sleep(3)
    emit({"ev": "end", "A_wei": bal(A.address), "B_wei": bal(B.address)})
    return 0


if __name__ == "__main__":
    sys.exit(main())
