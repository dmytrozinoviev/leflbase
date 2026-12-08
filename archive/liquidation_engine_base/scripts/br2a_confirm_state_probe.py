"""BR2a (ревью Base 04.10 §5.4, F4): что отвечают узлы confirm в блок применения цены SVR.

Класс дефекта — Arbitrum E2d / N2 / T6: узел отвечает «здорова», потому что его состояние старее цены, которая уже
применена в цепи. На Base confirm (`workers/morpho_gate._confirm_sync`) берёт первый решённый ответ и номер блока ответа
не читает. Здесь — замер, только чтение, $0.

Событие — cutoff-раунд SVR: AnswerUpdated агрегатора Dual в блоке E → цена применяется в N* = E + cutoff/2 + 1
(`workers.svr_shot.apply_block`), время блока детерминировано (ts = genesis + 2·n). Поэтому момент известен заранее:
на отметках `--marks` секунд от ts(N*) каждый узел получает ТОТ ЖЕ вызов, что confirm (один eth_call в Multicall3
aggregate3), с тем же тегом (`pending` у preconf-голов, `latest` у остальных), но с двумя добавками:
getBlockNumber() и getCurrentBlockTimestamp() — номер блока, на состоянии которого исполнен вызов (как будет в BR3),
и latestRoundData() прокси фида — цена, которую читает оракул рынка Morpho.

Через `--settle` с после последней отметки: истина = latestRoundData на ЯВНОМ блоке b у двух опорных узлов (`--ref`;
расходятся — inconcl), фактический блок смены цены F (первый блок E+1…E+12, где цена ≠ цене в E).

Класс ответа (на событии, где цена сменилась):
    ok_new     — b ≥ F и цена = истина(b)               (узел видит применённую цену)
    ok_old     — b < F и цена = истина(b)               (честно отстал номером — BR3 это увидит по b)
    STALE      — цена ≠ истина(b)                        (номер свежий, состояние старое — дефект N4-2/T6)
    fail       — ошибка / таймаут / нет ответа
    inconcl    — истины нет или цена в окне не менялась (разлок Atlas раньше E…N*, другой cutoff)

Запуск на Lightsail (env прода — для узлов с ключами; ключи и URL не печатаются):
    ssh -i ~/.ssh/id_ed25519_le_base_lightsail ubuntu@100.60.101.139 \\
      'cd /opt/le-base && nohup nice -n 10 venv/bin/python3 - --min 120 --out /tmp/br2a.jsonl \\
       > /tmp/br2a.log 2>&1 &' < liquidation_engine_base/scripts/br2a_confirm_state_probe.py
Разбор — `scripts/br2a_report.py /tmp/br2a.jsonl`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, ".")
import requests  # noqa: E402
from eth_abi import decode, encode  # noqa: E402

import config  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--min", type=float, default=120.0, help="длительность, мин")
ap.add_argument("--marks", default="0.3,0.8,1.5,2.3,3.0,4.0", help="с от ts(N*)")
ap.add_argument("--settle", type=float, default=8.0)
ap.add_argument("--timeout", type=float, default=1.0)
ap.add_argument("--ref", default="RPC_PUBLICNODE,RPC_BLASTAPI,RPC_TENDERLY")
ap.add_argument("--logs", default="RPC_INFURA,RPC_TENDERLY", help="узлы опроса логов агрегаторов")
ap.add_argument("--max-events", type=int, default=400)
ap.add_argument("--out", default="/tmp/br2a.jsonl")
ap.add_argument("--raw-env", default="", help="BR15c: Имя=ПЕРЕМЕННАЯ,... — URL прямо из .env, мимо карантина config (кандидаты Ankr/GetBlock)")
A = ap.parse_args()

MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
SEL_AGG3 = bytes.fromhex("82ad56cb")
SEL_BLOCKNUM = bytes.fromhex("42cbb15c")         # getBlockNumber()
SEL_BLOCKTS = bytes.fromhex("0f28c97d")          # getCurrentBlockTimestamp()
SEL_LRD = bytes.fromhex("feaf968c")              # latestRoundData()
ANSWER_UPDATED = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
SECONDARY_ROUND = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
MARKS = [float(x) for x in A.marks.split(",")]
GEN, BT = int(config.BASE_GENESIS_TS), int(config.BASE_BLOCK_TIME_SEC)
CUTOFF = float(getattr(config, "SVR_DEFAULT_CUTOFF_SEC", 10.0))

# узлы: (имя, url, тег). Состав = цепочка confirm прода (morpho_gate._confirm_chain) + кандидаты на замену Chainstack.
_PRE = list(getattr(config, "RPC_FLASHBLOCKS_PRECONF_URLS", ()) or ())
_PRE_NAMES = {"mainnet-preconf.base.org": "preconf", "mainnet.base.org": "base.org",
              "base-rpc.publicnode.com": "publicnode"}
NODES: list = []
for _u in _PRE:
    _n = next((v for k, v in _PRE_NAMES.items() if k in _u), _u.split("/")[2])
    NODES.append((_n, _u, "pending"))
for _n, _attr in [("blastapi", "RPC_BLASTAPI"), ("Tenderly", "RPC_TENDERLY"), ("Infura", "RPC_INFURA"),
                  ("dRPC-key", "RPC_DRPC_KEY"), ("Ankr", "RPC_ANKR"), ("Chainstack", "RPC_CHAINSTACK")]:
    _u = getattr(config, _attr, "")
    if _u:
        NODES.append((_n, _u, "pending"))         # кто ещё отдаёт флешблок-состояние на pending
for _n, _attr in [("Chainstack", "RPC_CHAINSTACK"), ("publicnode", "RPC_PUBLICNODE"),
                  ("blastapi", "RPC_BLASTAPI"), ("BlockPI", "RPC_BLOCKPI"), ("Ankr", "RPC_ANKR"),
                  ("base.org", "RPC_NATIVE"), ("Tenderly", "RPC_TENDERLY"), ("dRPC", "RPC_DRPC"),
                  ("Infura", "RPC_INFURA"), ("dRPC-key", "RPC_DRPC_KEY"), ("GetBlock", "RPC_GETBLOCK"),
                  ("BlockReq", "RPC_BLOCKREQ"), ("Thirdweb", "RPC_THIRDWEB_KEYED"), ("ZAN", "RPC_ZAN"),
                  ("AllThatNode", "RPC_ALLTHATNODE"), ("Dwellir", "RPC_DWELLIR"), ("NodeReal", "RPC_NODEREAL")]:
    _u = getattr(config, _attr, "")
    if _u:
        NODES.append((_n, _u, "latest"))
# BR15c: кандидаты из .env мимо карантина по хосту (config их обнуляет).
for _chunk in [c for c in A.raw_env.split(",") if "=" in c]:
    _n, _v = (x.strip() for x in _chunk.split("=", 1))
    _u = (os.getenv(_v, "") or "").split()[0] if os.getenv(_v, "").strip() else ""
    if _u.startswith("http") and all(_u != x[1] for x in NODES):
        NODES.append((_n, _u, "latest"))

_tls = threading.local()
_out_lock = threading.Lock()
_fh = open(A.out, "a", buffering=1)


def emit(row: dict) -> None:
    with _out_lock:
        _fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def _sess() -> requests.Session:
    s = getattr(_tls, "s", None)
    if s is None:
        s = _tls.s = requests.Session()
    return s


def rpc(url: str, method: str, params: list, timeout: float):
    r = _sess().post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"http {r.status_code}")
    j = r.json()
    if "error" in j:
        raise RuntimeError(str(j["error"].get("message", j["error"]))[:80])
    return j["result"]




def agg3_data(proxy: str) -> str:
    calls = [(MC3, True, SEL_BLOCKNUM), (MC3, True, SEL_BLOCKTS), (proxy, True, SEL_LRD)]
    return "0x" + (SEL_AGG3 + encode(["(address,bool,bytes)[]"], [calls])).hex()


def agg3_parse(raw_hex: str) -> tuple[int, int, int]:
    res = decode(["(bool,bytes)[]"], bytes.fromhex(raw_hex[2:]))[0]
    b = int.from_bytes(res[0][1], "big")
    ts = int.from_bytes(res[1][1], "big")
    ans = decode(["uint80", "int256", "uint256", "uint256", "uint80"], res[2][1])[1]
    return b, ts, int(ans)


def lrd_at(url: str, proxy: str, blk: int) -> int:
    raw = rpc(url, "eth_call", [{"to": proxy, "data": "0x" + SEL_LRD.hex()}, hex(blk)], 4.0)
    return int(decode(["uint80", "int256", "uint256", "uint256", "uint80"], bytes.fromhex(raw[2:]))[1])


REFS = [(n, getattr(config, n, "")) for n in A.ref.split(",") if getattr(config, n, "")]
LOGS = [getattr(config, n, "") for n in A.logs.split(",") if getattr(config, n, "")]


def truth(proxy: str, blk: int) -> int | None:
    """Цена на явном блоке: два опорных узла должны совпасть."""
    got = []
    for _n, u in REFS:
        try:
            got.append(lrd_at(u, proxy, blk))
        except Exception:
            continue
        if len(got) == 2:
            break
    if len(got) < 2 or got[0] != got[1]:
        return None
    return got[0]


def discover() -> dict:
    """aggregator (lower) → (символы, прокси). cbBTC/tBTC делят агрегатор."""
    out: dict = {}
    url = REFS[0][1]
    for sym in sorted(config.DUAL_AGGREGATOR_ASSETS):
        proxy = config.CHAINLINK_FEEDS.get(sym)
        if not proxy:
            continue
        try:
            agg = "0x" + rpc(url, "eth_call", [{"to": proxy, "data": "0x245a7bfc"}, "latest"], 4.0)[-40:]
        except Exception as e:
            print(f"[BR2a] {sym}: aggregator() fail {e}")
            continue
        syms, _p = out.get(agg.lower(), ([], proxy))
        out[agg.lower()] = (syms + [sym], proxy)
    return out


POOL = ThreadPoolExecutor(max_workers=48)


def ask(node: tuple, proxy: str, ev: str, mark: float) -> dict:
    name, url, tag = node
    t0 = time.time()
    row = {"k": "ans", "ev": ev, "mark": mark, "node": name, "tag": tag, "t": round(t0, 3)}
    try:
        raw = rpc(url, "eth_call", [{"to": MC3, "data": agg3_data(proxy)}, tag], A.timeout)
        b, ts, ans = agg3_parse(raw)
        row.update(b=b, bts=ts, px=ans)
    except Exception as e:
        row["err"] = type(e).__name__ + ":" + str(e)[:60]
    row["ms"] = round((time.time() - t0) * 1000, 1)
    return row


def run_event(agg: str, syms: list, proxy: str, e_blk: int, round_id: int) -> None:
    nstar = e_blk + int(CUTOFF // BT) + 1
    t_star = GEN + BT * nstar
    ev = f"{syms[0]}:{round_id}"
    emit({"k": "ev", "ev": ev, "syms": syms, "agg": agg, "E": e_blk, "nstar": nstar, "t_star": t_star,
          "seen": round(time.time(), 3)})
    for m in MARKS:
        dt = t_star + m - time.time()
        if dt > 0:
            time.sleep(dt)
        elif dt < -0.5:
            emit({"k": "late", "ev": ev, "mark": m, "late_s": round(-dt, 2)})
            continue
        futs = [POOL.submit(ask, n, proxy, ev, m) for n in NODES]
        for f in futs:
            emit(f.result())
    time.sleep(A.settle)
    # истина: цена в E…E+12 по опорным узлам, блок смены F
    tr = {}
    for blk in range(e_blk, e_blk + 13):
        tr[blk] = truth(proxy, blk)
    flip = None
    base = tr.get(e_blk)
    if base is not None:
        for blk in range(e_blk + 1, e_blk + 13):
            if tr.get(blk) is not None and tr[blk] != base:
                flip = blk
                break
    emit({"k": "truth", "ev": ev, "tr": {str(k): v for k, v in tr.items()}, "flip": flip})


def main() -> None:
    aggs = discover()
    print(f"[BR2a] nodes={len(NODES)}: " + ", ".join(f"{n}@{t}" for n, _, t in NODES))
    print(f"[BR2a] aggs={len(aggs)}: " + ", ".join(f"{'/'.join(s)}={a[:10]}" for a, (s, _) in aggs.items()))
    print(f"[BR2a] refs={[n for n, _ in REFS]} logs={len(LOGS)} marks={MARKS} cutoff={CUTOFF}")
    emit({"k": "start", "t": time.time(), "nodes": [(n, t) for n, _, t in NODES], "marks": MARKS})
    end = time.time() + A.min * 60
    li = 0
    last = None
    for _try in range(30):            # BR15c 08.10: 429 узла логов на старте (после пробы ёмкости) ронял пробник
        try:
            last = int(rpc(LOGS[li], "eth_blockNumber", [], 4.0), 16)
            break
        except Exception as e:
            print(f"[BR2a] старт: узел логов {li} — {e}; следующий")
            li = (li + 1) % len(LOGS)
            time.sleep(2.0)
    if last is None:
        raise SystemExit("[BR2a] старт: ни один узел логов не ответил за 60 с")
    n_ev = 0
    seen_rounds: set = set()
    while time.time() < end and n_ev < A.max_events:
        time.sleep(2.0)
        try:
            head = int(rpc(LOGS[li], "eth_blockNumber", [], 4.0), 16)
            if head <= last:
                continue
            logs = rpc(LOGS[li], "eth_getLogs", [{"fromBlock": hex(last + 1), "toBlock": hex(head),
                                                 "address": list(aggs.keys()),
                                                 "topics": [[ANSWER_UPDATED, SECONDARY_ROUND]]}], 6.0)
        except Exception as e:
            print(f"[BR2a] logs err {type(e).__name__}: {str(e)[:60]} → next")
            li = (li + 1) % len(LOGS)
            continue
        last = head
        for lg in logs or []:
            agg = lg["address"].lower()
            syms, proxy = aggs.get(agg, ([], None))
            blk = int(lg["blockNumber"], 16)
            if lg["topics"][0] == SECONDARY_ROUND:
                emit({"k": "unlock", "agg": agg, "syms": syms, "blk": blk, "t": round(time.time(), 3)})
                continue
            rid = int(lg["topics"][2], 16)
            if (agg, rid) in seen_rounds or not proxy:
                continue
            seen_rounds.add((agg, rid))
            n_ev += 1
            print(f"[BR2a] ev {syms[0]} round={rid} E={blk} N*={blk + int(CUTOFF // BT) + 1}")
            threading.Thread(target=run_event, args=(agg, syms, proxy, blk, rid), daemon=True).start()
    time.sleep(max(MARKS) + A.settle + 40)
    print(f"[BR2a] done events={n_ev}")


if __name__ == "__main__":
    main()
