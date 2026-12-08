"""Замер RPC-провайдеров С ПРОД-ХОСТА — только чтение (RPC-ревизия 27.09, docs/2026-09-27_RPC_REVISION.md).

Запуск на le-base:
    scp scripts/rpc_probe_prod.py ubuntu@100.60.101.139:/tmp/
    ssh ubuntu@100.60.101.139 'cd /opt/le-base && venv/bin/python3 /tmp/rpc_probe_prod.py [--heavy]'

Печатает имя переменной и хост — ключи не печатает. Alchemy пропускается (не используем).
Базовый прогон по каждому URL из config.RPC_*: 5× eth_blockNumber (p50), aggregate3 ×700,
getLogs 1k/10k блоков по Morpho core, getLogs на `pending`, 10 параллельных запросов.
--heavy: реальный вызов состояния рынков Morpho (как у morpho_attack) —
3 раза с паузой и 15 раз подряд, для кандидатов на тяжёлые роли.
"""
import sys, os, time, json, statistics, concurrent.futures as cf
sys.path.insert(0, "/opt/le-base")
os.chdir("/opt/le-base")
import requests
import config
from eth_abi import encode
from web3 import Web3

MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
PRECONF = "https://mainnet-preconf.base.org"


def call(u, method, params, timeout=8):
    t = time.time()
    try:
        h = {"Content-Type": "application/json"}
        if "tatum" in u and getattr(config, "TATUM_API_KEY", ""):
            h["x-api-key"] = config.TATUM_API_KEY
        r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                          headers=h, timeout=timeout)
        dt = (time.time() - t) * 1000
        if r.status_code != 200:
            return dt, None, f"HTTP{r.status_code}"
        b = r.json()
        if "error" in b:
            return dt, None, f"E:{b['error'].get('code')} {str(b['error'].get('message'))[:40]}"
        return dt, b.get("result"), None
    except Exception as e:
        return (time.time() - t) * 1000, None, type(e).__name__


def agg3(calls):
    return "0x82ad56cb" + encode(["(address,bool,bytes)[]"], [calls]).hex()


def targets():
    urls = {}
    for n in sorted(dir(config)):
        u = getattr(config, n)
        if n.startswith("RPC_") and isinstance(u, str) and u.startswith("http") and "alchemy" not in u:
            urls.setdefault(u.strip(), n)
    urls.setdefault(PRECONF, "PRECONF")
    return urls


def basic():
    light = agg3([(MC3, True, bytes.fromhex("42cbb15c"))] * 700)   # getBlockNumber()
    for u, n in targets().items():
        r = {"name": n, "host": u.split("//")[1].split("/")[0]}
        dts, errs, bns = [], [], []
        for _ in range(5):
            dt, res, err = call(u, "eth_blockNumber", [])
            (errs.append(err) if err else (dts.append(dt), bns.append(int(res, 16))))
            time.sleep(0.25)
        r["p50"] = round(statistics.median(dts)) if dts else None
        r["bn_err"] = f"{len(errs)}/5" + (f" {errs[0]}" if errs else "")
        dt, res, err = call(u, "eth_call", [{"to": MC3, "data": light}, "latest"], timeout=10)
        r["mc700"] = f"ok {dt:.0f}ms" if res and len(res) > 1000 else (err or "short")
        if bns:
            hi = max(bns)
            for label, span in (("logs1k", 1000), ("logs10k", 10000)):
                dt, res, err = call(u, "eth_getLogs", [{"fromBlock": hex(hi - span), "toBlock": hex(hi),
                                                        "address": MORPHO}], timeout=12)
                r[label] = f"ok {len(res)} {dt:.0f}ms" if isinstance(res, list) else (err or "?")
        dt, res, err = call(u, "eth_getLogs", [{"fromBlock": "pending", "toBlock": "pending",
                                                "address": MORPHO}], timeout=5)
        r["pend"] = f"ok {dt:.0f}ms" if isinstance(res, list) else (err or "?")
        with cf.ThreadPoolExecutor(10) as ex:
            out = list(ex.map(lambda _: call(u, "eth_blockNumber", [], timeout=5), range(10)))
        bad = [e for _, _, e in out if e]
        r["burst10"] = f"{10 - len(bad)}/10" + (f" {bad[0]}" if bad else "")
        print(json.dumps(r, ensure_ascii=False), flush=True)
        time.sleep(0.5)


def heavy():
    q = '{ markets(first: 400, where:{chainId_in:[8453]}) { items { marketId oracle { address } } } }'
    items = requests.post("https://blue-api.morpho.org/graphql", json={"query": q},
                          timeout=20).json()["data"]["markets"]["items"]
    items = [(i["marketId"], (i.get("oracle") or {}).get("address")) for i in items]
    items = [(m, o) for m, o in items if o and int(o, 16)][:343]
    sm, sp = Web3.keccak(text="market(bytes32)")[:4], Web3.keccak(text="price()")[:4]
    calls = []
    for m, o in items:
        calls += [(MORPHO, True, sm + bytes.fromhex(m[2:])), (Web3.to_checksum_address(o), True, sp)]
    data = agg3(calls)
    print(f"heavy: {len(items)} рынков, {len(calls)} подвызовов, calldata {len(data) // 2} Б", flush=True)

    def one(u):
        dt, res, err = call(u, "eth_call", [{"to": MC3, "data": data, "gas": hex(50_000_000)}, "latest"], timeout=10)
        return "ok" if res else err

    for u, n in targets().items():
        spaced = []
        for _ in range(3):
            spaced.append(one(u)); time.sleep(1.5)
        seq = [one(u) for _ in range(15)]
        print(f"{n:22s} spaced={spaced}  seq15 ok={seq.count('ok')}/15 "
              f"first_fail={next((i for i, x in enumerate(seq) if x != 'ok'), None)} {set(seq) - {'ok'} or ''}",
              flush=True)
        time.sleep(3)


if __name__ == "__main__":
    heavy() if "--heavy" in sys.argv else basic()
