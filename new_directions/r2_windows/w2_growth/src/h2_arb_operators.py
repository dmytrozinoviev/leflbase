#!/usr/bin/env python3
"""R2 W2 H2 — есть ли молодые среди 13 устойчивых арб-операторов Base (С2 §8, выборки S8 22–28.10).

Разовый разбор с Mac, только RPC (архив состояния Base есть у бесплатных drpc / mainnet.base.org / blastapi / Tenderly):
  1. 13 устойчивых = в плюсе ≥ 5 из 7 дней 22–28.10 и в среднем ≥ $50/сут чистыми (как в С2 §8), без LP-контрактов;
     ключи и число tx по ключу — из `txs_base.jsonl.gz` тех же дней;
  2. контракт: блок появления кода (бинпоиск eth_getCode), создавшая tx (receipt.contractAddress или фабрика),
     деплойер, хеш байткода (одинаковый байткод у разных контрактов = один оператор);
  3. деплойер: первая своя tx (бинпоиск nonce), nonce сейчас, прошлые контракты по адресам CREATE (nonce < nonce деплоя)
     — живы ли и тот ли байткод;
  4. ключи (до --keys штук, самые активные + самые редкие): первая tx, кто пополнил (tx с to = ключ в блоке первого
     баланса > 0; не нашли — «внутр.»), nonce на других сетях (ключ в ≥ 1 другой сети = оператор не только Base);
  5. возраст оператора = самое раннее из: деплой контракта, первая tx деплойера, первая tx ключа, прошлые контракты.

    python h2_arb_operators.py --s8 ../../w1_denim/data/w1_s8 --out DIR   → stdout: таблица, DIR/h2_operators.json
"""
import argparse
import collections
import concurrent.futures as cf
import glob
import gzip
import hashlib
import json
import os
import sys
import time
import urllib.request

RPCS = ["https://base.drpc.org", "https://mainnet.base.org", "https://base-mainnet.public.blastapi.io",
        "https://base.gateway.tenderly.co"]
OTHER = {   # сеть → узел (latest nonce, архив не нужен)
    "eth": "https://ethereum-rpc.publicnode.com", "arb": "https://arbitrum-one-rpc.publicnode.com",
    "op": "https://optimism-rpc.publicnode.com", "bsc": "https://bsc-rpc.publicnode.com",
    "polygon": "https://polygon-bor-rpc.publicnode.com", "unichain": "https://unichain-rpc.publicnode.com",
    "avax": "https://avalanche-c-chain-rpc.publicnode.com", "hyperevm": "https://rpc.hyperliquid.xyz/evm",
    "monad": "https://rpc.monad.xyz", "linea": "https://linea-rpc.publicnode.com", "sonic": "https://sonic-rpc.publicnode.com",
    "ink": "https://rpc-gel.inkonchain.com", "robinhood": "https://rpc.mainnet.chain.robinhood.com",
}
DAYS = [f"2026-10-{d}" for d in range(22, 29)]
SEC_PER_BLOCK = 2
_n = [0]


def post(url, m, p, timeout=12):
    r = urllib.request.Request(url, headers={"Content-Type": "application/json", "User-Agent": "curl/8"},
                               data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode())
    return json.load(urllib.request.urlopen(r, timeout=timeout))


def rpc(m, p, tries=8):
    for k in range(tries):
        _n[0] += 1
        try:
            d = post(RPCS[(_n[0] + k) % len(RPCS)], m, p)
            if "result" in d:
                return d["result"]
        except Exception:                                 # noqa: BLE001
            pass
        time.sleep(0.3 * (k + 1))
    raise RuntimeError(f"{m} {p} — все узлы отказали")


def h2i(x):
    return int(x, 16) if x else 0


def first_block(pred, lo, hi):
    """Наименьший блок в (lo, hi], где pred истинно (pred монотонен, pred(hi) истинно)."""
    while hi - lo > 1:
        m = (lo + hi) // 2
        lo, hi = (lo, m) if pred(m) else (m, hi)
    return hi


def ts(b):
    return h2i(rpc("eth_getBlockByNumber", [hex(b), False])["timestamp"])


def rlp_create(addr, nonce):
    """Адрес CREATE: keccak(rlp([addr, nonce]))[12:]."""
    a = bytes.fromhex(addr[2:])
    if nonce == 0:
        n = b"\x80"
    elif nonce < 0x80:
        n = bytes([nonce])
    else:
        nb = nonce.to_bytes((nonce.bit_length() + 7) // 8, "big")
        n = bytes([0x80 + len(nb)]) + nb
    body = b"\x94" + a + n
    return "0x" + keccak(bytes([0xc0 + len(body)]) + body)[12:].hex()


def keccak(b):
    try:
        from eth_hash.auto import keccak as k                 # есть в общем venv
        return k(b)
    except ImportError:
        from Crypto.Hash import keccak as kk                  # pycryptodome
        return kk.new(digest_bits=256, data=b).digest()


def steady(s8):
    lp = {a for a, v in json.load(open(f"{s8}/lp_contracts_base.json")).items() if v}
    net, pos = collections.defaultdict(float), collections.Counter()
    meta = collections.defaultdict(dict)
    for d in DAYS:
        for a, v in json.load(open(f"{s8}/{d}/contracts_base.json")).items():
            if a in lp:
                continue
            net[a] += v["net"]
            pos[a] += v["net"] > 0
            m = meta[a]
            m["br"] = m.get("br", 0) + v["br"] / 7
            m["pf50"] = max(m.get("pf50", 0), v["pf50"])
            m["n_arb"] = m.get("n_arb", 0) + v["n_arb"]
    ops = [a for a in net if pos[a] >= 5 and net[a] / 7 >= 50]
    keys = {a: collections.Counter() for a in ops}
    first_seen = {}
    for d in DAYS:
        for line in gzip.open(f"{s8}/{d}/txs_base.jsonl.gz", "rt"):
            r = json.loads(line)
            if r["t"] in keys:
                keys[r["t"]][r["f"]] += 1
                first_seen.setdefault(r["t"], d)
    return [{"a": a, "net_day": round(net[a] / 7, 1), "pos_days": pos[a], "br": round(meta[a]["br"], 2),
             "pf50": meta[a]["pf50"], "keys_n": len(keys[a]), "keys": keys[a].most_common()} for a in
            sorted(ops, key=lambda x: -net[x])]


def creation(a, tip):
    b = first_block(lambda m: rpc("eth_getCode", [a, hex(m)]) not in ("0x", None), 0, tip)
    recs = rpc("eth_getBlockReceipts", [hex(b)])
    tx = next((r for r in recs if (r.get("contractAddress") or "").lower() == a), None)
    via = "create"
    if tx is None:                                         # фабрика/CREATE2: tx в блоке, чьи логи/адреса задевают контракт
        tx = next((r for r in recs if any(lg["address"].lower() == a for lg in r["logs"])), None)
        via = "factory"
    if tx is None:
        tx = max(recs, key=lambda r: h2i(r["gasUsed"]))  # самая тяжёлая tx блока — догадка, помечаем
        via = "factory?"
    return {"block": b, "ts": ts(b), "tx": tx["transactionHash"], "deployer": tx["from"].lower(),
            "factory": (tx.get("to") or "").lower() if via != "create" else None, "via": via}


def first_tx(addr, tip):
    n = h2i(rpc("eth_getTransactionCount", [addr, "latest"]))
    if n == 0:
        return n, None
    b = first_block(lambda m: h2i(rpc("eth_getTransactionCount", [addr, hex(m)])) > 0, 0, tip)
    return n, b


def funder(addr, tip):
    if h2i(rpc("eth_getBalance", [addr, "latest"])) == 0 and h2i(rpc("eth_getTransactionCount", [addr, "latest"])) == 0:
        return None, None
    b = first_block(lambda m: h2i(rpc("eth_getBalance", [addr, hex(m)])) > 0
                    or h2i(rpc("eth_getTransactionCount", [addr, hex(m)])) > 0, 0, tip)
    blk = rpc("eth_getBlockByNumber", [hex(b), True])
    tx = next((t for t in blk["transactions"] if (t.get("to") or "").lower() == addr), None)
    return b, (tx["from"].lower() if tx else "внутр.")


def other_chains(keys):
    seen = {}
    for net, url in OTHER.items():
        tot = 0
        for k in keys:
            try:
                tot += h2i(post(url, "eth_getTransactionCount", [k, "latest"], timeout=8).get("result"))
            except Exception:                                 # noqa: BLE001
                pass
        if tot:
            seen[net] = tot
    return seen


def code_hash(a, block="latest"):
    c = rpc("eth_getCode", [a, block])
    return hashlib.sha256(c.encode()).hexdigest()[:12] if c and c != "0x" else None


def analyse(op, tip, tip_ts, nkeys, prev_cap):
    a = op["a"]
    o = dict(op)
    o["code"] = code_hash(a)
    o["created"] = creation(a, tip)
    dep = o["created"]["deployer"]
    dn, db = first_tx(dep, tip)
    o["deployer"] = {"addr": dep, "nonce": dn, "first_block": db}
    fb, fr = funder(dep, tip)
    o["deployer"].update(fund_block=fb, funder=fr)
    # прошлые контракты деплойера (CREATE с nonce ниже, чем у создавшей tx)
    dep_nonce_at = h2i(rpc("eth_getTransactionCount", [dep, hex(o["created"]["block"] - 1)]))
    prev = []
    for n in range(max(0, dep_nonce_at - prev_cap), dep_nonce_at):
        c = rlp_create(dep, n)
        h = code_hash(c)
        if h:
            prev.append({"nonce": n, "addr": c, "same_code": h == o["code"]})
    o["deployer"]["nonce_at_deploy"] = dep_nonce_at
    o["prev_contracts"] = prev
    oldest_prev = next((p for p in prev), None)
    if oldest_prev:
        oldest_prev["block"] = first_block(lambda m: rpc("eth_getCode", [oldest_prev["addr"], hex(m)]) not in ("0x", None),
                                           0, o["created"]["block"])
    ks = [k for k, _ in op["keys"]]
    pick = list(dict.fromkeys(ks[: nkeys // 2] + ks[-(nkeys - nkeys // 2):]))[:nkeys]
    o["key_info"] = []
    for k in pick:
        n, b = first_tx(k, tip)
        fb, fr = funder(k, tip)
        o["key_info"].append({"key": k, "nonce": n, "first_block": b, "fund_block": fb, "funder": fr})
    o["other_chains"] = other_chains(pick[:4] + [dep])
    blocks = [o["created"]["block"], db, fb] + [ki["first_block"] for ki in o["key_info"]] + \
             [ki["fund_block"] for ki in o["key_info"]] + ([oldest_prev["block"]] if oldest_prev else [])
    first = min(b for b in blocks if b)
    o["op_first_block"] = first
    o["op_age_days"] = round((tip - first) * SEC_PER_BLOCK / 86400, 1)
    o["contract_age_days"] = round((tip_ts - o["created"]["ts"]) / 86400, 1)
    return o


def funders_pass(out, tip):
    """Шаг вверх: каждый пополнитель (ключей и деплойера) — nonce, контракт ли, первая tx, его пополнитель.
    nonce > 100k — «горячий» (биржа/сервис газа): след обрывается, на возраст оператора не влияет."""
    res = json.load(open(f"{out}/h2_operators.json"))
    fs = collections.defaultdict(set)
    for r in res:
        for f in [ki["funder"] for ki in r["key_info"]] + [r["deployer"]["funder"]]:
            if f and f != "внутр.":
                fs[f].add(r["a"][:10])
    info = {}
    for f, who in sorted(fs.items(), key=lambda x: -len(x[1])):
        n = h2i(rpc("eth_getTransactionCount", [f, "latest"]))
        code = rpc("eth_getCode", [f, "latest"]) not in ("0x", None)
        i = {"ops": sorted(who), "nonce": n, "code": code, "hot": n > 100_000}
        if not i["hot"] and not code and n:
            _, b = first_tx(f, tip)
            fb, ff = funder(f, tip)
            i.update(first_block=b, age_days=round((tip - min(x for x in (b, fb) if x)) * SEC_PER_BLOCK / 86400, 1),
                     funder=ff)
        info[f] = i
        print(f"  {f} ops={i['ops']} nonce={n} code={code} hot={i['hot']} age={i.get('age_days')} funder={i.get('funder')}",
              flush=True)
    json.dump(info, open(f"{out}/h2_funders.json", "w"), indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--s8", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--funders", action="store_true", help="только шаг вверх по пополнителям из готового h2_operators.json")
    ap.add_argument("--keys", type=int, default=6, help="ключей на оператора для возраста/пополнителя")
    ap.add_argument("--prev-cap", type=int, default=60, help="сколько прошлых CREATE-адресов деплойера проверять")
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    tip = h2i(rpc("eth_blockNumber", []))
    if a.funders:
        return funders_pass(a.out, tip)
    ops = steady(a.s8)
    tip_ts = ts(tip)
    print(f"устойчивых: {len(ops)}, Σ ${sum(o['net_day'] for o in ops):,.0f}/сут; tip {tip}", flush=True)
    res = []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = {ex.submit(analyse, o, tip, tip_ts, a.keys, a.prev_cap): o["a"] for o in ops}
        for f in cf.as_completed(futs):
            try:
                r = f.result()
                res.append(r)
                print(f"  {r['a'][:10]} контракт {r['contract_age_days']} дн, оператор {r['op_age_days']} дн, "
                      f"прошлых контрактов {len(r['prev_contracts'])}, сети {r['other_chains']}", flush=True)
            except Exception as e:                            # noqa: BLE001
                print(f"  {futs[f][:10]} ОШИБКА {e}", flush=True)
    res.sort(key=lambda r: -r["net_day"])
    json.dump(res, open(f"{a.out}/h2_operators.json", "w"), indent=1)
    codes = collections.Counter(r["code"] for r in res)
    deps = collections.Counter(r["created"]["deployer"] for r in res)
    funders = collections.Counter(ki["funder"] for r in res for ki in r["key_info"] if ki["funder"] not in (None, "внутр."))
    print("\nконтракт     $/сут  дн+ бэкр  ключ  контр.дн опер.дн прош.к(тот же код)  деплойер(nonce)  пополнители ключей  другие сети")
    for r in res:
        fr = collections.Counter(ki["funder"] for ki in r["key_info"])
        print(f"{r['a'][:10]} {r['net_day']:6.0f} {r['pos_days']:3d} {r['br']:4.2f} {r['keys_n']:5d} {r['contract_age_days']:8.0f} "
              f"{r['op_age_days']:7.0f} {len(r['prev_contracts']):3d}({sum(p['same_code'] for p in r['prev_contracts'])})"
              f"  {r['created']['deployer'][:10]}({r['deployer']['nonce']}) {r['created']['via']:8s} "
              + ", ".join(f"{(k or '-')[:10]}×{v}" for k, v in fr.most_common(3)) + f"  {r['other_chains']}")
    print("\nобщий байткод:", {k: v for k, v in codes.items() if v > 1} or "нет")
    print("общий деплойер:", {k: v for k, v in deps.items() if v > 1} or "нет")
    shared = {f: [r["a"][:10] for r in res if any(ki["funder"] == f for ki in r["key_info"])] for f in funders}
    print("общие пополнители:", {f: v for f, v in shared.items() if len(v) > 1} or "нет")
    print(f"\nRPC-вызовов: {_n[0]}")


if __name__ == "__main__":
    main()
