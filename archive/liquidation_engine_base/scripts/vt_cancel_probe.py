"""P3.7 (ревью 10.11): проба отмены условной tx кодом движка — v6_batch._vt_cancel_send на живом секвенсере.

До 10.11 путь отмены (VTC2/VTC3/VTCA/VTQ2) в проде не исполнился ни разу, а на нём держатся снятие держателя полосы
(P3: крупный раунд снимает мелкого, в т.ч. в N*) и быстрая отмена ложной головы (P3.6).
Кошелёк — пробный A из ~/probes/c3/keys.json (НЕ полоса движка: nonce живого сервиса не трогаем).
Шаги: 1) tx «0 себе» с условием block ∈ [head+W, head+W+20] (ждёт ≈W×0.2 с); 2) через 1 с — _vt_cancel_send (пустая tx
тем же nonce, ставка ×V6_VT_CANCEL_BUMP, условие block ≤ cur+20); 3) ждём: отмена легла до head+W, исходная — нет,
счётчик nonce +1. Стоимость ≈ 2 × 21k × (base + ≤1 gwei) ≈ $0.0001.
usage (на сервере, из /opt/le-base): venv/bin/python3 -u vt_cancel_probe.py --out probe.jsonl [--wallet A] [--wait 40]"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.getcwd())                         # раннер запускает из /opt/le-base (код движка)

from eth_account import Account

import config  # noqa: F401  (env прода)
from services import base_time as bt
from services import validity_tx as vt
from workers import v6_batch as v6

KEYS = "/home/ubuntu/probes/c3/keys.json"


def _rpc(method, params):
    r = vt._session.post(config.RPC_NATIVE or config.RPC_WARM, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                                                       "params": params}, timeout=8).json()
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error']}")
    return r["result"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--wallet", default="A")
    ap.add_argument("--wait", type=int, default=40)
    ap.add_argument("--tip", type=float, default=0.2)
    a = ap.parse_args()
    keys = json.load(open(KEYS))
    acct = Account.from_key(keys[a.wallet]["key"] if isinstance(keys[a.wallet], dict) else keys[a.wallet])
    me = acct.address
    head = int(_rpc("eth_blockNumber", []), 16)
    base = int(_rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    bal = int(_rpc("eth_getBalance", [me, "latest"]), 16)
    n0 = vt.chain_nonce(me)
    tip = int(a.tip * 1e9)
    mf = base * 4 + tip
    lo, hi = head + a.wait, head + a.wait + 20
    tx = {"chainId": config.CHAIN_ID, "type": 2, "nonce": n0, "to": me, "value": 0, "data": b"", "gas": 21_000,
          "maxPriorityFeePerGas": tip, "maxFeePerGas": mf}
    s = acct.sign_transaction(tx)
    raw = bytes(s.raw_transaction)
    h0 = "0x" + s.hash.hex().removeprefix("0x")
    ok, res = vt.send(raw, [vt.pred_block(">=", lo), vt.pred_block("<=", hi)])
    print(f"кошелёк {me[:10]} баланс {bal / 1e18:.6f} ETH nonce {n0} head {head} base {base / 1e9:.4f} gwei")
    print(f"1) исходная nonce {n0} tip {a.tip} условие block ∈ [{lo}, {hi}] → {'принята' if ok else 'ОТКАЗ ' + res}")
    out = {"ts": time.time(), "wallet": me, "nonce": n0, "head": head, "lo": lo, "hi": hi, "orig": h0,
           "orig_accepted": ok, "orig_resp": res}
    if ok:
        time.sleep(1.0)
        cur = int(_rpc("eth_blockNumber", []), 16)
        bt.first_block_at = lambda _t, _c=cur: _c          # голова с узла (якорь Denim вне процесса движка не поднят)
        v6._base_wei = lambda: base
        entries = [{"nonce": n0, "hs": [h0], "tip0": tip, "tip_sent": tip, "max_fee": mf, "landed": False}]
        pick = {"st": {"asset": "PROBE", "round": 0}, "acct": acct, "entries": entries, "ctx": {}}
        box = [0]
        t_c = time.time()
        sent = v6._vt_cancel_send({"asset": "PROBE", "round": 1}, pick, 1000.0, box, wait=False)
        hc = entries[0]["hs"][-1] if box[0] else ""
        print(f"2) _vt_cancel_send → {sent} (tx {box[0]}) cur {cur} hash {hc[:12]}")
        out.update(cancel_sent=box[0], cancel_hash=hc, cancel_cur=cur)
        rc_c = rc_0 = None
        until = time.time() + (hi - cur) * 0.2 + 15
        while time.time() < until and not (rc_c or rc_0):
            if hc:
                rc_c = vt._session.post(config.RPC_NATIVE or config.RPC_WARM, json={
                    "jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [hc]},
                    timeout=8).json().get("result")
            rc_0 = vt._session.post(config.RPC_NATIVE or config.RPC_WARM, json={
                "jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [h0]},
                timeout=8).json().get("result")
            time.sleep(0.3)
        time.sleep(3.0)
        n1 = vt.chain_nonce(me)
        c_blk = int(rc_c["blockNumber"], 16) if rc_c else None
        out.update(cancel_block=c_blk, cancel_after_s=round(time.time() - t_c, 1) if rc_c else None,
                   orig_landed=bool(rc_0), nonce_after=n1)
        verdict = ("OK" if (rc_c and not rc_0 and c_blk < lo and n1 == n0 + 1)
                   else "FAIL")
        out["verdict"] = verdict
        print(f"3) отмена {'легла в блок ' + str(c_blk) if rc_c else 'НЕ легла'} (до условия {lo}: "
              f"{'да' if c_blk and c_blk < lo else 'нет'}); исходная {'ЛЕГЛА' if rc_0 else 'не легла'}; "
              f"nonce {n0} → {n1} ⇒ {verdict}")
    else:
        out["verdict"] = "FAIL_PLACE"
    with open(a.out, "a") as f:
        f.write(json.dumps(out) + "\n")


if __name__ == "__main__":
    main()
