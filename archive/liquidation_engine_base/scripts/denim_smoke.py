"""С4a: смоук потока Denim (services/denim_feed) против живой Base Sepolia (Denim с 21.10).

Настоящий denim_feed_worker в режиме auto с меткой DENIM_ACTIVATION_TS = сейчас + --switch-in: переключение
по заголовку вживую. Фильтр logs — Transfer/Deposit/Withdrawal WETH Sepolia (наших фидов на Sepolia нет;
обработчики flashblocks_feed подменены счётчиками — проверяем транспорт, порядок и полноту, а не цены).
Через --drop-at с сокет обрывается снаружи → переподключение + дочитка пропущенных блоков (HTTP Sepolia).
Полнота: в конце — eth_getLogs тем же фильтром по последним блокам против принятого потоком.

  python scripts/denim_smoke.py --minutes 10 --out ~/probes/c4a/smoke.json
Только чтение, ключей нет. Итог — JSON и строка в stdout (раннер шлёт в TG).
С4d (01.11): включение — по цепи (шаг заголовков < 2 с), а Sepolia уже на Denim → переключение на первой паре
заголовков (≈0.2–0.5 с от подписки), метка --switch-in больше ничего не решает (ждём switch_after_s < 2).
DS (01.11): --lanes «виды=кольцо,…» (как DENIM_WS_LANES) — параллельные источники; --drop-host — чей сокет оборвать
(подстрока хоста; пусто — последний открытый). dup — сколько раз обработчик получил уже виденный лог (должно быть 0).
"""
import argparse
import json
import os
import resource
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import requests  # noqa: E402

import config  # noqa: E402

WS = "wss://base-sepolia-rpc.publicnode.com"
HTTP = "https://base-sepolia-rpc.publicnode.com"
HTTP_ALL = "https://base-sepolia.gateway.tenderly.co"   # publicnode без адреса getLogs не отдаёт (-32701)
WETH = "0x4200000000000000000000000000000000000006"
T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=10.0)
    ap.add_argument("--switch-in", type=float, default=60.0)
    ap.add_argument("--drop-at", type=float, default=0.0, help="с от старта; 0 = середина")
    ap.add_argument("--out", default="")
    ap.add_argument("--lanes", default="", help="DENIM_WS_LANES для смоука (параллельные источники)")
    ap.add_argument("--drop-host", default="", help="подстрока хоста, чей сокет оборвать")
    ap.add_argument("--all-transfers", action="store_true",
                    help="Transfer всех контрактов (нагрузка выше прода: сотни логов в блок)")
    a = ap.parse_args()

    config.DENIM_MODE = "auto"
    config.DENIM_ACTIVATION_TS = int(time.time() + a.switch_in)
    config.BASE_GENESIS_TS = 1792605598 - 2 * 48418655     # С4d: генезис Sepolia — якорь Denim решается по нему
    config.DENIM_WS_URLS = (WS,)
    config.DENIM_WS_LANES = a.lanes
    config.FLASHBLOCKS_FEED_ENABLED = True

    import services.denim_feed as dn
    import services.flashblocks_feed as fb

    got: dict = {}                      # (blk, logIndex) → приём
    order_bad = [0]
    dup = [0]
    order_ex: list = []
    last_key = [(0, -1)]

    def _rec(log, *_a):
        k = (int(log["blockNumber"], 16), int(log["logIndex"], 16))
        if k in got:
            dup[0] += 1
        got[k] = time.time()
        if k < last_key[0] and k[0] >= last_key[0][0]:
            order_bad[0] += 1
            order_ex.append([k, last_key[0]])
        last_key[0] = max(last_key[0], k)

    dn._TOPICS[:] = [T_TRANSFER]
    dn._LIQ_TOPICS[:] = [T_TRANSFER]
    fb._LIQ_BORROWER_TOPIC_IDX[T_TRANSFER] = 2
    addrs = [] if a.all_transfers else [WETH]
    fb._watch_addresses = lambda m: addrs
    http = HTTP_ALL if a.all_transfers else HTTP
    fb._preconf_urls = lambda: [http]
    fb._handle_liquidation = _rec
    caught = []
    dn_catchup = dn._catchup

    def _catchup(session, frm, to, kind="gaps"):
        caught.append((kind, frm, to))
        dn_catchup(session, frm, to, kind)
    dn._catchup = _catchup

    lags: list = []                     # приём заголовка − timestampMs, весь прогон (строка 60s их чистит)
    dn_on_head = dn._on_head

    def _on_head(h, t_recv, body_q):
        ts_ms = int(h.get("timestampMs") or "0x0", 16) or int(h.get("timestamp") or "0x0", 16) * 1000
        if ts_ms:
            lags.append(t_recv * 1000.0 - ts_ms)
        return dn_on_head(h, t_recv, body_q)
    dn._on_head = _on_head

    conns = []
    import websockets.sync.client as wsc
    _connect = wsc.connect

    def _spy(*args, **kw):
        c = _connect(*args, **kw)
        conns.append((str(args[0] if args else kw.get("uri", "")), c))
        return c
    wsc.connect = _spy

    r0 = resource.getrusage(resource.RUSAGE_SELF)
    t0 = time.time()
    th = threading.Thread(target=dn.denim_feed_worker, daemon=True)
    th.start()
    drop_at = a.drop_at or a.minutes * 30.0
    dropped = False
    act_at = None
    while time.time() - t0 < a.minutes * 60:
        time.sleep(0.5)
        if act_at is None and dn.active():
            act_at = time.time() - t0
        if not dropped and time.time() - t0 >= drop_at and conns:
            dropped = True
            hit = [c for u, c in conns if a.drop_host and a.drop_host in u] or [conns[-1][1]]
            hit[-1].socket.close()            # обрыв «сети»: recv упадёт, поток переподключится
    from core.kill_switch import KILL_EVENT
    KILL_EVENT.set()
    th.join(10)
    r1 = resource.getrusage(resource.RUSAGE_SELF)
    wall = time.time() - t0
    cpu = (r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime)

    st = dn.get_stats()
    # полнота: логи тем же фильтром за активный отрезок (без последних 5 блоков — могли не дойти до конца)
    head = st["head"]
    blks = sorted({k[0] for k in got})
    lo = blks[0] if blks else head
    hi = head - 5
    ref = set()
    s = requests.Session()
    step = 200 if a.all_transfers else 500
    for frm in range(lo, hi + 1, step):
        to = min(hi, frm + step - 1)
        for attempt in range(6):
            r = s.post(http, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getLogs",
                                   "params": [{"fromBlock": hex(frm), "toBlock": hex(to),
                                               **({} if a.all_transfers else {"address": WETH}),
                                               "topics": [T_TRANSFER]}]},
                       headers=fb._HEADERS, timeout=30).json()
            if "error" not in r:
                break
            time.sleep(2.0 * (attempt + 1))         # Tenderly: -32005 rate limit
        else:
            raise RuntimeError(f"эталон getLogs {frm}..{to}: {r['error']}")
        for log in r.get("result") or []:
            ref.add((int(log["blockNumber"], 16), int(log["logIndex"], 16)))
        time.sleep(0.5)
    mine = {k for k in got if lo <= k[0] <= hi}
    res = {"wall_s": round(wall, 1), "cpu_s": round(cpu, 2), "cpu_pct": round(100 * cpu / wall, 2),
           "switch_after_s": None if act_at is None else round(act_at, 1), "switch_planned_s": a.switch_in,
           "dropped_at_s": round(drop_at, 1) if dropped else None, "catchups": caught,
           "head_lag_ms": _qs(lags), "stats": st, "ref_logs": len(ref), "got_logs": len(mine), "missing": len(ref - mine),
           "extra": len(mine - ref), "dup": dup[0], "lanes": {k: dict(v) for k, v in dn._lanes_st.items()},
           "order_bad": order_bad[0], "order_ex": order_ex[:10], "range": [lo, hi],
           # пропуски по блокам: в окне обрыва (дочитка) или вразброс (тихая потеря провайдера)
           "missing_blocks": _blocks(ref - mine, ref),
           "got_partial_blocks": sum(1 for b in {k[0] for k in ref - mine} if any(k[0] == b for k in mine))}
    line = (f"C4a smoke Sepolia: {wall / 60:.1f} мин, CPU {res['cpu_pct']}%, переключение {res['switch_after_s']} с "
            f"(план {a.switch_in:.0f}), heads={st['heads']} logs={st['logs']} dark={st['logs_dark']} "
            f"reconn={st['reconnects']} gaps={st['gaps']} catchup={catch_n(caught)}, полнота {len(mine)}/{len(ref)} "
            f"(пропуск {res['missing']}, лишних {res['extra']}, дублей {dup[0]}), порядок нарушен {order_bad[0]}, "
            f"заголовок−timestampMs {res['head_lag_ms']}")
    print(line)
    print(json.dumps(res, ensure_ascii=False, default=str))
    if a.out:
        os.makedirs(os.path.dirname(os.path.expanduser(a.out)) or ".", exist_ok=True)
        json.dump(res, open(os.path.expanduser(a.out), "w"), ensure_ascii=False, default=str, indent=1)


def _qs(v):
    if not v:
        return None
    v = sorted(v)
    return {"n": len(v), "p10": round(v[len(v) // 10], 1), "p50": round(v[len(v) // 2], 1),
            "p90": round(v[int(len(v) * 0.9)], 1), "p99": round(v[int(len(v) * 0.99)], 1), "max": round(v[-1], 1)}


def _blocks(miss, ref):
    """{блок: «пропущено/всего»} — первые 40."""
    out = {}
    for b in sorted({k[0] for k in miss})[:40]:
        out[b] = f"{sum(1 for k in miss if k[0] == b)}/{sum(1 for k in ref if k[0] == b)}"
    return out


def catch_n(c):
    return ",".join(f"{k}:{a}..{b}" for k, a, b in c) or "—"


if __name__ == "__main__":
    main()
