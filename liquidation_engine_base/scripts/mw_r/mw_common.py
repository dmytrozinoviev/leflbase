"""MW-R (12.10.2026): общее для пробников доп-ресёрча Moonwell — узлы, Multicall3, логи окнами, метаданные рынков.

Запуск — только на Hetzner (`~/research/ms/mw/`, venv исследований): опирается на `ms_scan.Chain` скана рынков
(пейсинг, кулдауны на 429, общий дедлайн ответа). Только чтение, без ключей; Alchemy и платный Ankr не трогаем.

Узлы: eth_call на архивных блоках — mainnet.base.org / base.drpc.org / blastapi (Multicall3 работает на всех трёх);
getLogs — только Tenderly (окно 1000 блоков по всей истории; dRPC и blastapi бесплатно — 10 000 / 10 блоков и не
на архиве, проверено 12.10).
"""
import gzip
import json
import os
import random
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from eth_abi import decode, encode
from eth_utils import keccak

sys.path.insert(0, "/home/ubuntu/research/ms")
from ms_scan import Chain  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open("/home/ubuntu/research/ms/chains.json"))["8453"]
CALL_NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-mainnet.public.blastapi.io"]
LOG_NODES = ["https://gateway.tenderly.co/public/base", "https://base.gateway.tenderly.co"]
LOG_WIN = 1000
LOG_GAP = 0.3          # с между запросами к одному узлу Tenderly: ≈ 3.3/с на узел (замер 12.10: 4/с на двоих — 429 1 из 80)
_log_last = {}
_log_lock = threading.Lock()


def _post_json(url, body, timeout):
    req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    return json.loads(urllib.request.urlopen(req, timeout=timeout).read())


def get_logs(q, node, timeout=40, tries=12):
    """eth_getLogs к Tenderly со своим темпом: ровная пауза на узел и короткая пауза 1–3 с на 429.
    Chain.rpc на 429 выключает узел на 30 с — при двух узлах скан R4 падал до 0.5 окна/с (12.10)."""
    nodes = [node] + [n for n in LOG_NODES if n != node]
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs", "params": [q]}).encode()
    last = None
    for k in range(tries):
        url = nodes[k % len(nodes)]
        with _log_lock:
            t = max(time.time(), _log_last.get(url, 0) + LOG_GAP)
            _log_last[url] = t
        time.sleep(max(0.0, t - time.time()))
        try:
            d = _post_json(url, body, timeout)
            if "result" in d and d["result"] is not None:
                return d["result"]
            last = str(d.get("error"))[:120]
        except Exception as e:                          # noqa: BLE001
            last = str(e)[:120]
        time.sleep(random.uniform(1, 3) if k < 4 else min(30, 2 ** (k - 2)))
    raise RuntimeError(f"eth_getLogs {q['fromBlock']}: {last}")

CMP = "0xfbb21d0380bee3312b33c4353c8936a0f13ef26c"          # Comptroller
ORA = "0xec942be8a8114bfd0396a5052c36027f2ca6a9d0"          # ChainlinkOracle (getFeed(symbol))
MC3 = "0xca11bde05977b3631167028862be2a173976ca11"
MORPHO = "0xbbbbbbbbbb9cc5e90e3b3af64bdaf62c37eeffcb"
WETH = "0x4200000000000000000000000000000000000006"
GENESIS_TS = 1686789347                                      # Base: ts(b) = GENESIS_TS + 2·b (проверяется в R0)


def S(sig):
    return "0x" + keccak(text=sig).hex()[:8]


def T(sig):
    return "0x" + keccak(text=sig).hex()


EV = {
    "Mint": T("Mint(address,uint256,uint256)"),
    "Redeem": T("Redeem(address,uint256,uint256)"),
    "Borrow": T("Borrow(address,uint256,uint256,uint256)"),
    "RepayBorrow": T("RepayBorrow(address,address,uint256,uint256,uint256)"),
    "LiquidateBorrow": T("LiquidateBorrow(address,address,uint256,address,uint256)"),
    "ReservesAdded": T("ReservesAdded(address,uint256,uint256)"),
    "ReservesReduced": T("ReservesReduced(address,uint256,uint256)"),
    "AnswerUpdated": T("AnswerUpdated(int256,uint256,uint256)"),
    "PriceUpdatedEarlyAndLiquidated": T("PriceUpdatedEarlyAndLiquidated(address,uint256,address,address,uint256,uint256)"),
}
EV_NAME = {v: k for k, v in EV.items()}


def chain(gap=0.15):
    c = Chain(8453, CFG, lambda m: print(m, file=sys.stderr, flush=True))
    c.call_nodes = list(CALL_NODES)
    c.gap = gap
    return c


def blk(b):
    return b if isinstance(b, str) else hex(b)


def p32(a):
    return a[2:].lower().rjust(64, "0")


def word(r, i=0):
    return int(r[2 + 64 * i: 66 + 64 * i], 16)


def sword(r, i=0):
    v = word(r, i)
    return v - (1 << 256) if v >> 255 else v


def call(c, to, data, b="latest", tries=6):
    return c.rpc("eth_call", [{"to": to, "data": data}, blk(b)], tries=tries, timeout=20)


def mc(c, calls, b="latest", chunk=200):
    """Multicall3.aggregate3 (allowFailure) → список bytes|None. calls: [(target, calldata_hex)]."""
    out = []
    for i in range(0, len(calls), chunk):
        part = calls[i:i + chunk]
        data = S("aggregate3((address,bool,bytes)[])") + encode(
            ["(address,bool,bytes)[]"], [[(t, True, bytes.fromhex(d[2:])) for t, d in part]]).hex()
        r = call(c, MC3, data, b)
        res = decode(["(bool,bytes)[]"], bytes.fromhex(r[2:]))[0]
        out += [rd if ok else None for ok, rd in res]
    return out


def u(bs, i=0):
    return int.from_bytes(bs[32 * i: 32 * i + 32], "big") if bs is not None and len(bs) >= 32 * (i + 1) else None


def ts_of(b):
    return GENESIS_TS + 2 * b


def block_of(ts):
    return (ts - GENESIS_TS) // 2


# ── логи окнами по 1000 (Tenderly), с чекпоинтом ──────────────────────────────

def scan_logs(c, lo, hi, addresses, topics0, out_path, threads=2, progress_every=200):
    """Все логи [lo, hi] по адресам и topic0 (OR). Чекпоинт в out_path + '.part' (jsonl по окнам) — перезапуск продолжит."""
    part = out_path + ".part"
    done = set()
    if os.path.exists(part):
        for line in open(part):
            try:
                done.add(json.loads(line)["w"])
            except Exception:                           # noqa: BLE001 — оборванная строка
                pass
    wins = [w for w in range(lo, hi + 1, LOG_WIN) if w not in done]
    lk = threading.Lock()
    fh = open(part, "a")
    cnt = [0, 0]
    t0 = time.time()

    def work(i):
        w = wins[i]
        node = LOG_NODES[i % len(LOG_NODES)]
        q = {"fromBlock": hex(w), "toBlock": hex(min(w + LOG_WIN - 1, hi)), "address": addresses, "topics": [topics0]}
        r = None
        for k in range(3):
            try:
                r = get_logs(q, node)
                break
            except Exception as e:                      # noqa: BLE001
                time.sleep(30)
                err = str(e)[:120]
        if r is None:
            print(f"[scan] окно {w} потеряно: {err}", file=sys.stderr, flush=True)
            return
        slim = [{"a": l["address"].lower(), "t": l["topics"], "d": l["data"], "b": int(l["blockNumber"], 16),
                 "x": l["transactionHash"], "i": int(l["logIndex"], 16), "ti": int(l["transactionIndex"], 16)} for l in r]
        with lk:
            fh.write(json.dumps({"w": w, "logs": slim}) + "\n")
            cnt[0] += 1
            cnt[1] += len(slim)
            if cnt[0] % progress_every == 0:
                fh.flush()
                el = time.time() - t0
                print(f"[scan] {cnt[0]}/{len(wins)} окон, логов {cnt[1]}, {cnt[0] / el:.1f} окон/с, "
                      f"ETA {(len(wins) - cnt[0]) / max(cnt[0] / el, 1e-9) / 60:.0f} мин", file=sys.stderr, flush=True)

    with ThreadPoolExecutor(threads) as ex:
        list(ex.map(work, range(len(wins))))
    fh.close()
    # сборка потоком: окна по порядку → по строке на лог (jsonl.gz); в памяти — только смещения окон.
    # 94 сут ≈ 1.4M логов (mUSDC Mint/Redeem каждые ~8 блоков) — один JSON в памяти грозил OOM на Hetzner.
    offs = {}
    with open(part, "rb") as f:
        while True:
            pos = f.tell()
            line = f.readline()
            if not line:
                break
            try:
                w = json.loads(line)["w"]
            except Exception:                           # noqa: BLE001 — оборванная строка
                continue
            offs.setdefault(w, pos)
    missing = [w for w in range(lo, hi + 1, LOG_WIN) if w not in offs]
    n = 0
    with open(part, "rb") as f, gzip.open(out_path, "wt") as g:
        for w in sorted(offs):
            f.seek(offs[w])
            for l in sorted(json.loads(f.readline())["logs"], key=lambda l: (l["b"], l["i"])):
                g.write(json.dumps(l, separators=(",", ":")) + "\n")
                n += 1
    json.dump({"lo": lo, "hi": hi, "missing_windows": missing, "n_logs": n}, open(out_path + ".meta.json", "w"))
    return n, missing


def load_meta():
    return json.load(open(os.path.join(HERE, "mw_meta.json")))


LOGS_PATH = os.path.join(HERE, "mw_logs.jsonl.gz")


def logs_meta():
    return json.load(open(LOGS_PATH + ".meta.json"))


def iter_logs(names=None, addrs=None):
    """Логи окна по порядку (b, i); фильтр по имени события и адресу эмиттера."""
    for line in gzip.open(LOGS_PATH, "rt"):
        l = json.loads(line)
        if names and EV_NAME.get(l["t"][0]) not in names:
            continue
        if addrs and l["a"] not in addrs:
            continue
        yield l


def dw(l, i):
    """i-е слово data лога (uint)."""
    d = l["d"]
    return int(d[2 + 64 * i: 66 + 64 * i], 16)


def da(l, i):
    """i-е слово data лога как адрес."""
    return "0x" + l["d"][2 + 64 * i + 24: 66 + 64 * i]


def ev_name(l):
    return EV_NAME.get(l["t"][0])


def anchors_path():
    return os.path.join(HERE, "mw_anchors.json.gz")


AGGS_LOGS_PATH = os.path.join(HERE, "mw_logs_aggs.jsonl.gz")


def iter_rounds():
    """AnswerUpdated из mw_logs и из досканированных прежних агрегаторов (mw_logs_aggs)."""
    for p in (LOGS_PATH, AGGS_LOGS_PATH):
        if not os.path.exists(p):
            continue
        for line in gzip.open(p, "rt"):
            l = json.loads(line)
            if l["t"][0] == EV["AnswerUpdated"]:
                yield l


def agg_history():
    """{proxy: [(agg, from, to, typeAndVersion)]} из mw_agg_history.json (mw_logs_aggs.py)."""
    p = os.path.join(HERE, "mw_agg_history.json")
    if not os.path.exists(p):
        return {}
    return {k: [tuple(s) for s in v["spans"]] for k, v in json.load(open(p)).items()}


def agg_at_block(hist, proxy, b):
    for a, f, t, tv in hist.get(proxy, []):
        if f <= b <= t:
            return a, tv
    sp = hist.get(proxy)
    return (sp[-1][0], sp[-1][3]) if sp else (None, None)
