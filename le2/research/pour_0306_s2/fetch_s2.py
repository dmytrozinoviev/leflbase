"""Сессия 2 (план сессий §4): сбор сырых данных пролива 03–06.12 на Hetzner pylnist. Только чтение, только бесключевые.

Решение владельца 15.12 (§7 п.9): малыми дозами — на тех же бесключевых узлах живут процессы lec и арб-исследований.
Поэтому: один поток; не чаще MIN_GAP_S между любыми запросами (≈2/с на все узлы вместе); узел после 429/ошибки
остывает 30→300 с; в минуты QUIET (окно разведчика pp_scout в :05 и :35) — тишина. Ankr и Alchemy — нигде.

Запуск (через раннер, nice 15, итог в TG):
  bash ~/research/bin/run_probe.sh le2_s2 ~/research/venv/bin/python ~/research/le2_s2/fetch_s2.py ~/research/le2_s2/data
Повторный запуск продолжает с контрольных точек. `--limit N` — не больше N запросов (смоук).

Фазы → файлы в <data>/:
  1 receipts.jsonl  — [hash, квитанция: status, gas, egp, from, to, idx, blk, logs [[адрес, топики, data]]]
  2 oracle.jsonl    — [from, to, [логи AnswerUpdated / SecondaryRoundIdUpdated]] кусками по LOG_SPAN блоков
  3 pools.json      — пулы из Swap-логов квитанций: token0, token1, fee (на latest); залог → пулы
    states.jsonl    — [блок, {пул: [slot0 hex | None, liquidity hex | None, getReserves hex | None]}] (архив eth_call)
"""
import argparse
import json
import os
import random
import sys
import time
import urllib.request

MIN_GAP_S = 0.5
QUIET = {5, 6, 7, 8, 35, 36, 37, 38}           # минуты часа без запросов (pp_scout: cron 5,35; сервер EET — сдвиг
                                                 # на целые часы, минуты совпадают с UTC)
LOG_SPAN = 1000                                  # Tenderly ≤ 1000 блоков на getLogs
TIMEOUT_S = 20
UA = "Mozilla/5.0"

# Бесключевые узлы по методам (le2 networks/base/network.toml; архив состояния — reference_base_free_archive_state).
RECEIPT = ["https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io", "https://mainnet.base.org",
           "https://base.drpc.org", "https://base-rpc.publicnode.com"]
LOGS = ["https://base.gateway.tenderly.co", "https://mainnet.base.org"]
ARCHIVE_CALL = ["https://base.gateway.tenderly.co", "https://base-mainnet.public.blastapi.io", "https://mainnet.base.org",
                "https://base.drpc.org"]

SWAP_V3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SWAP_PCS = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
SWAP_V2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
SWAP_AERO = "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b"   # Aerodrome classic (Solidly)
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
SEL = {"token0": "0x0dfe1681", "token1": "0xd21220a7", "fee": "0xddca3f43", "slot0": "0x3850c7bd",
       "liquidity": "0x1a686502", "reserves": "0x0902f1ac", "agg3": "0x82ad56cb"}

_last = 0.0
_cool: dict[str, float] = {}
_fails: dict[str, int] = {}
STATS: dict[str, list[int]] = {}
_budget = [None]          # --limit


def keccak_topic(sig: str) -> str:
    try:
        from eth_hash.auto import keccak
    except ImportError:                                                   # pragma: no cover
        from Crypto.Hash import keccak as k                               # type: ignore
        return "0x" + k.new(digest_bits=256, data=sig.encode()).hexdigest()
    return "0x" + keccak(sig.encode()).hex()


def _pace() -> None:
    global _last
    while time.gmtime().tm_min in QUIET:
        time.sleep(20)
    d = MIN_GAP_S - (time.monotonic() - _last)
    if d > 0:
        time.sleep(d)
    _last = time.monotonic()


def rpc(urls: list[str], method: str, params: list, tries: int = 12):
    """Один запрос, узел — случайный из неостывших. None — не удалось за tries попыток (не вердикт: фаза повторит)."""
    err = None
    for i in range(tries):
        if _budget[0] is not None:
            if _budget[0] <= 0:
                raise SystemExit("limit")
            _budget[0] -= 1
        now = time.time()
        live = [u for u in urls if _cool.get(u, 0) <= now]
        if not live:
            time.sleep(max(1.0, min(_cool[u] for u in urls) - now))
            continue
        u = random.choice(live)
        _pace()
        st = STATS.setdefault(u.split("/")[2], [0, 0])
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
            req = urllib.request.Request(u, body, {"content-type": "application/json", "user-agent": UA})
            r = json.loads(urllib.request.urlopen(req, timeout=TIMEOUT_S).read())
            if "error" not in r and r.get("result") is not None:
                st[0] += 1
                _fails[u] = 0
                return r["result"]
            err = r.get("error")
        except Exception as x:   # HTTP 429/5xx, таймаут — узел остывает
            err = str(x)
        st[1] += 1
        _fails[u] = _fails.get(u, 0) + 1
        _cool[u] = time.time() + min(300, 30 * 2 ** min(_fails[u] - 1, 4))
    print(f"[rpc] {method} не удалось: {str(err)[:160]}", file=sys.stderr, flush=True)
    return None


def _done(path: str) -> set:
    s = set()
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, "rb+") as f:           # обрыв (kill) посреди строки: следующая запись не должна к ней прилипнуть
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
    if os.path.exists(path):
        for line in open(path):
            try:
                s.add(json.dumps(json.loads(line)[0]))
            except ValueError:   # обрыв на середине строки
                pass
    return s


def phase_receipts(inp: dict, d: str) -> int:
    path = f"{d}/receipts.jsonl"
    done = _done(path)
    todo = [h for h, _ in inp["txs"] if json.dumps(h) not in done]
    print(f"квитанции: всего {len(inp['txs'])}, осталось {len(todo)}", file=sys.stderr, flush=True)
    miss = 0
    with open(path, "a") as f:
        for i, h in enumerate(todo, 1):
            r = rpc(RECEIPT, "eth_getTransactionReceipt", [h])
            if not r:
                miss += 1
                continue
            f.write(json.dumps([h, {"status": int(r["status"], 16), "gas": int(r["gasUsed"], 16),
                                    "egp": int(r.get("effectiveGasPrice") or "0x0", 16), "from": r["from"].lower(),
                                    "to": (r.get("to") or "").lower(), "idx": int(r["transactionIndex"], 16),
                                    "blk": int(r["blockNumber"], 16),
                                    "logs": [[x["address"].lower(), x["topics"], x["data"]] for x in r["logs"]]}]) + "\n")
            if i % 500 == 0:
                f.flush()
                print(f"  квитанции {i}/{len(todo)}", file=sys.stderr, flush=True)
    print(f"квитанции: не получено {miss} (повтор — перезапуском)", file=sys.stderr, flush=True)
    return miss


def phase_oracle(inp: dict, d: str) -> None:
    path = f"{d}/oracle.jsonl"
    done = _done(path)
    t1 = keccak_topic("AnswerUpdated(int256,uint256,uint256)")       # как le2 oracle/aggregators.py
    t2 = keccak_topic("SecondaryRoundIdUpdated(uint32)")
    spans = [(a, min(inp["hi"], a + LOG_SPAN - 1)) for a in range(inp["lo"], inp["hi"] + 1, LOG_SPAN)]
    todo = [s for s in spans if json.dumps(s[0]) not in done]
    print(f"логи оракулов: кусков {len(spans)}, осталось {len(todo)}", file=sys.stderr, flush=True)
    with open(path, "a") as f:
        for i, (a, b) in enumerate(todo, 1):
            r = rpc(LOGS, "eth_getLogs", [{"fromBlock": hex(a), "toBlock": hex(b), "topics": [[t1, t2]]}])
            if r is None:
                continue
            f.write(json.dumps([a, b, [[x["address"].lower(), x["topics"], x["data"], int(x["blockNumber"], 16),
                                        int(x["transactionIndex"], 16), x["transactionHash"]] for x in r]]) + "\n")
            if i % 100 == 0:
                f.flush()
                print(f"  логи {i}/{len(todo)}", file=sys.stderr, flush=True)


def _word(h: str, i: int) -> str:
    return "0x" + h[2 + 64 * i: 2 + 64 * (i + 1)]


def _agg3(calls: list[tuple[str, str]]) -> str:
    """Multicall3.aggregate3((address,bool allowFailure,bytes)[]) — ABI вручную, без зависимостей."""
    n = len(calls)
    head, tail, off = [], [], 32 * n
    for to, data in calls:
        raw = bytes.fromhex(data[2:])
        pad = raw + b"\0" * ((32 - len(raw) % 32) % 32)
        el = (bytes.fromhex(to[2:].rjust(64, "0")) + (1).to_bytes(32, "big") + (96).to_bytes(32, "big")
              + len(raw).to_bytes(32, "big") + pad)
        head.append(off.to_bytes(32, "big"))
        tail.append(el)
        off += len(el)
    body = (32).to_bytes(32, "big") + n.to_bytes(32, "big") + b"".join(head) + b"".join(tail)
    return SEL["agg3"] + body.hex()


def _dec_agg3(h: str) -> list:
    """(bool success, bytes returnData)[] → [hex | None]."""
    b = bytes.fromhex(h[2:])
    n = int.from_bytes(b[32:64], "big")
    out = []
    for i in range(n):
        p = 64 + int.from_bytes(b[64 + 32 * i: 96 + 32 * i], "big")
        ok = int.from_bytes(b[p: p + 32], "big")
        q = p + int.from_bytes(b[p + 32: p + 64], "big")
        ln = int.from_bytes(b[q: q + 32], "big")
        out.append("0x" + b[q + 32: q + 32 + ln].hex() if ok and ln else None)
    return out


def phase_pools(inp: dict, d: str) -> None:
    rec = {}
    for line in open(f"{d}/receipts.jsonl"):
        try:
            h, v = json.loads(line)
        except ValueError:
            continue
        rec[h] = v
    by_coll: dict[str, set] = {}
    pools = set()
    for h, v in rec.items():
        ps = {a for a, tp, _ in v["logs"] if tp and tp[0] in (SWAP_V3, SWAP_PCS, SWAP_V2, SWAP_AERO)}
        pools |= ps
        for c in inp["tx_coll"].get(h, []):
            by_coll.setdefault(c, set()).update(ps)
    meta_path = f"{d}/pools.json"
    meta = json.load(open(meta_path))["meta"] if os.path.exists(meta_path) else {}
    for p in sorted(pools - set(meta)):
        r = rpc(ARCHIVE_CALL, "eth_call", [{"to": MC3, "data": _agg3([(p, SEL["token0"]), (p, SEL["token1"]),
                                                                       (p, SEL["fee"])])}, "latest"])
        if r is None:
            continue
        t0, t1, fee = _dec_agg3(r)
        meta[p] = {"token0": "0x" + t0[-40:] if t0 else None, "token1": "0x" + t1[-40:] if t1 else None,
                   "fee": int(fee[:66], 16) if fee else None}
    json.dump({"meta": meta, "by_coll": {c: sorted(s) for c, s in by_coll.items()}}, open(meta_path, "w"))
    print(f"пулы: {len(pools)} (метаданные {len(meta)}), залогов {len(by_coll)}", file=sys.stderr, flush=True)

    path = f"{d}/states.jsonl"
    done = _done(path)
    todo = [(b, cs) for b, cs in inp["blocks"] if json.dumps(b) not in done]
    print(f"снимки пулов: блоков {len(inp['blocks'])}, осталось {len(todo)}", file=sys.stderr, flush=True)
    with open(path, "a") as f:
        for i, (b, cs) in enumerate(todo, 1):
            ps = sorted({p for c in cs for p in by_coll.get(c, ())})
            if not ps:
                f.write(json.dumps([b, {}]) + "\n")
                continue
            calls = [(p, SEL[k]) for p in ps for k in ("slot0", "liquidity", "reserves")]
            r = rpc(ARCHIVE_CALL, "eth_call", [{"to": MC3, "data": _agg3(calls)}, hex(b)])
            if r is None:
                continue
            res = _dec_agg3(r)
            f.write(json.dumps([b, {p: res[3 * j: 3 * j + 3] for j, p in enumerate(ps)}]) + "\n")
            if i % 200 == 0:
                f.flush()
                print(f"  снимки {i}/{len(todo)}", file=sys.stderr, flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("data")
    ap.add_argument("--limit", type=int, default=None, help="не больше N запросов (смоук)")
    a = ap.parse_args()
    _budget[0] = a.limit
    d = a.data
    inp = json.load(open(f"{d}/inputs.json"))
    t0 = time.time()
    try:
        miss = phase_receipts(inp, d)
        phase_oracle(inp, d)
        if miss:     # снимки пишутся по блоку один раз: при неполном наборе пулов часть осталась бы без снимков навсегда
            print(f"снимки пулов пропущены: нет {miss} квитанций — перезапустить", file=sys.stderr, flush=True)
        else:
            phase_pools(inp, d)
    except SystemExit as x:
        print(f"остановлено: {x}", file=sys.stderr)
    nrec = sum(1 for _ in open(f"{d}/receipts.jsonl")) if os.path.exists(f"{d}/receipts.jsonl") else 0
    nlog = sum(1 for _ in open(f"{d}/oracle.jsonl")) if os.path.exists(f"{d}/oracle.jsonl") else 0
    nst = sum(1 for _ in open(f"{d}/states.jsonl")) if os.path.exists(f"{d}/states.jsonl") else 0
    print(f"le2 сессия 2 — сбор пролива 03–06.12 на pylnist за {(time.time() - t0) / 3600:.1f} ч")
    print(f"квитанции {nrec}/{len(inp['txs'])}; куски логов оракулов {nlog}; снимки пулов {nst}/{len(inp['blocks'])}")
    print("узлы ok/сбой: " + ", ".join(f"{h} {v[0]}/{v[1]}" for h, v in sorted(STATS.items())))
    print("что сделать: перезапустить тем же раннером, если чего-то не хватает; разбор — локально (analyze_s2).")


if __name__ == "__main__":
    main()
