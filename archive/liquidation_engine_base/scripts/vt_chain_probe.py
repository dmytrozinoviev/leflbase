"""VTC (06.11.2026): проба цепочки validity tx на одной полосе — как секвенсер считает баланс и порядок.

Вопросы для VT6 «цепочкой» (одиночные tx по крупным остаткам Atlas + хвостовая пачка, nonce n, n+1, …):
  1. Принимает ли секвенсер n+1, n+2, пока n ждёт условия, если Σ(лимит газа × maxFee) > баланса
     (баланс считается суммой по ждущим nonce или каждая tx против полного баланса)?
  2. Когда условие становится истинным — ложится ли вся цепочка в ОДИН блок по порядку nonce
     (tip убывает с nonce — «desc»; растёт — «asc»)?

Кошелёк — пробный A или B из ~/probes/c3/keys.json (НЕ движка). Tx — перевод 0 себе (расход 21k газа), лимит газа
раздут так, чтобы каждая tx «держала» frac × баланса; условие — block ≥ head+wait (истинно через ~wait×0.2 с).
Стоимость: 21k × (base + tip) на tx ≈ $0.00002 × 3 × 2 попытки.
usage: vt_chain_probe.py [--wallet B] [--frac 0.6] [--n 3] [--wait 40]
"""
from __future__ import annotations

import argparse
import json
import time

import requests
from eth_account import Account

CHAIN_ID = 8453
SEQ = "https://mainnet-sequencer.base.org"
READ = "https://mainnet.base.org"
KEYS = "/home/ubuntu/probes/c3/keys.json"
_s = requests.Session()


def rpc(method, params, url=READ):
    r = _s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=10).json()
    return r


def res(method, params):
    r = rpc(method, params)
    if "error" in r:
        raise RuntimeError(f"{method}: {r['error']}")
    return r["result"]


def trial(acct, tips_gwei, frac, wait):
    me = acct.address
    bal = int(res("eth_getBalance", [me, "latest"]), 16)
    n0 = int(res("eth_getTransactionCount", [me, "latest"]), 16)
    base = int(res("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
    head = int(res("eth_blockNumber", []), 16)
    lo, hi = head + wait, head + wait + 30
    preds = [{"type": "block_number", "params": {"op": ">=", "value": hex(lo)}},
             {"type": "block_number", "params": {"op": "<=", "value": hex(hi)}}]
    sent = []
    for i, tg in enumerate(tips_gwei):
        tip = int(tg * 1e9)
        mf = base * 4 + tip
        gas = max(21_000, int(bal * frac) // mf)
        tx = {"chainId": CHAIN_ID, "type": 2, "nonce": n0 + i, "to": me, "value": 0, "data": b"", "gas": gas,
              "maxPriorityFeePerGas": tip, "maxFeePerGas": mf}
        s = acct.sign_transaction(tx)
        raw = "0x" + (getattr(s, "raw_transaction", None) or s.rawTransaction).hex().removeprefix("0x")
        h = "0x" + s.hash.hex().removeprefix("0x")
        r = rpc("base_sendRawTransactionValidity", [raw, {"validity": preds}], url=SEQ)
        ok = "error" not in r
        sent.append({"nonce": n0 + i, "tip": tg, "gas_limit": gas, "commit_eth": gas * mf / 1e18,
                     "accepted": ok, "resp": (r.get("result") if ok else r.get("error")), "hash": h})
        print(f"  nonce {n0 + i} tip {tg} gas {gas} commit {gas * mf / 1e18:.6f} ETH "
              f"(Σ {sum(x['commit_eth'] for x in sent) / (bal / 1e18):.2f}× баланса) → "
              f"{'принята' if ok else 'ОТКАЗ ' + str(r.get('error'))[:160]}", flush=True)
    print(f"  баланс {bal / 1e18:.6f} ETH, условие block ≥ {lo} (сейчас {head}), жду посадки…", flush=True)
    landed = []
    until = time.time() + (hi - head) * 0.2 + 20
    for x in sent:
        if not x["accepted"]:
            continue
        while time.time() < until:
            rc = rpc("eth_getTransactionReceipt", [x["hash"]]).get("result")
            if rc:
                landed.append((x["nonce"], int(rc["blockNumber"], 16), int(rc["transactionIndex"], 16), x["tip"]))
                break
            time.sleep(0.3)
    print(f"  легли (nonce, блок, idx, tip): {landed}", flush=True)
    n1 = int(res("eth_getTransactionCount", [me, "latest"]), 16)
    return {"tips": tips_gwei, "frac": frac, "bal_eth": bal / 1e18, "lo": lo, "head": head, "sent": sent,
            "landed": landed, "nonce_before": n0, "nonce_after": n1}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--wallet", default="B")
    ap.add_argument("--frac", type=float, default=0.6)
    ap.add_argument("--n", type=int, default=3)
    ap.add_argument("--wait", type=int, default=40)
    ap.add_argument("--out", default="/home/ubuntu/probes/vt_chain_probe.jsonl")
    a = ap.parse_args()
    acct = Account.from_key(json.load(open(KEYS))[a.wallet])
    print(f"кошелёк {a.wallet} {acct.address}", flush=True)
    out = open(a.out, "a")
    for name, tips in (("desc", [0.30, 0.20, 0.10][:a.n]), ("asc", [0.10, 0.20, 0.30][:a.n])):
        print(f"[{name}] tip по nonce {tips}, каждая держит {a.frac:.0%} баланса", flush=True)
        r = trial(acct, tips, a.frac, a.wait)
        r["name"] = name
        out.write(json.dumps(r) + "\n")
        out.flush()
        time.sleep(2)


if __name__ == "__main__":
    main()
