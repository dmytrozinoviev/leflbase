"""BR2a-2 (ревью Base 04.10 §6.4): задержка (R2) и ёмкость (R3) узлов confirm на `latest`, payload confirm.

Зачем сейчас. BR2a-1 (разбор 05.10) показал: `eth_call@pending` на Base — снимок состояния, обновляемый раз
в 5 блоков (0–5 блоков старше `latest`, у всех провайдеров, включая mainnet-preconf); а `latest` у всех живых
узлов несёт цену SVR уже на +0.3 с от ts(N*) и STALE 0. Значит, решение confirm переезжает на `latest`-звенья, и
их состав/порядок выбираются по этому замеру, а не по бенчу 04.09 (там ещё жив Chainstack).

Что меряет (только чтение, $0):
  R2 — последовательные вызовы, постоянная сессия на узел (keep-alive, без TLS на вызов): p50/p95/max, ошибки;
  R3 — всплеск ×`--burst` (= MORPHO_PARALLEL_CANDIDATES, 8) одновременных вызовов на ОДИН узел, раз в
       `--gap` с: сколько уложились в `--budget` мс (MORPHO_CONFIRM_TIMEOUT_MS = 250), ошибки (429/408/…);
  R3s — всплеск ×burst, разложенный по кругу на первые `--spread` узлов списка (как _confirm_sync со SPREAD_N=4).
Payload — тот же, что `MorphoPositionsFetcher.confirm_liquidatable`: Multicall3.aggregate3 из market(id),
oracle.price(), position(id, borrower), IRM.borrowRateView, getCurrentBlockTimestamp — для реальных пар
(рынок, заёмщик) из `liq_gate_skips` (их confirm и проверял).

Запуск — раннером на сервере (правило 12), nice снимается `PROBE_NICE=0`:
  PROBE_NICE=0 bash probes/bin/prod_probe_run.sh br2a2 probes/bin/br2a2_confirm_capacity_probe.py \
       probes/bin/br2a2_report.py --min 15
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
from eth_abi import decode  # noqa: E402

import config  # noqa: E402
from services.morpho_positions_fetcher import (  # noqa: E402
    _AGG3_CALL_OPTS, _ENC_BLOCK_TIMESTAMP, _ENC_MARKET, _ENC_ORACLE_PRICE, _ENC_POSITION,
    _enc_borrow_rate_view, encode_aggregate3)

ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--raw-env", default="", help="BR15c: Имя=ПЕРЕМЕННАЯ,... — URL прямо из .env, мимо карантина config (кандидаты Ankr/GetBlock)")
ap.add_argument("--min", type=float, default=15.0)
ap.add_argument("--burst", type=int, default=int(getattr(config, "MORPHO_PARALLEL_CANDIDATES", 8) or 8))
ap.add_argument("--gap", type=float, default=6.0, help="с между раундами")
ap.add_argument("--budget", type=float, default=float(getattr(config, "MORPHO_CONFIRM_TIMEOUT_MS", 250.0)))
ap.add_argument("--timeout", type=float, default=2.0)
ap.add_argument("--spread", type=int, default=int(getattr(config, "MORPHO_CONFIRM_SPREAD_N", 4)))
ap.add_argument("--pairs", type=int, default=8)
A = ap.parse_args()

MORPHO = config.MORPHO_BLUE_ADDRESS
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
UA = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}

# Кандидаты в latest-цепочку confirm: текущие звенья _get_confirm_fetchers + preconf-головы на latest + платные.
_pre = {u: ("preconf" if "preconf" in u else "base.org" if "mainnet.base.org" in u else "publicnode")
        for u in (getattr(config, "RPC_FLASHBLOCKS_PRECONF_URLS", ()) or ())}
NODES: list = []
_seen: set = set()
for name, url in ([("preconf", u) for u, n in _pre.items() if n == "preconf"]
                  + [(n, getattr(config, a, "")) for n, a in [
                      ("Chainstack", "RPC_CHAINSTACK"), ("publicnode", "RPC_PUBLICNODE"),
                      ("blastapi", "RPC_BLASTAPI"), ("base.org", "RPC_NATIVE"), ("Tenderly", "RPC_TENDERLY"),
                      ("dRPC", "RPC_DRPC"), ("dRPC-key", "RPC_DRPC_KEY"), ("Infura", "RPC_INFURA"),
                      ("ZAN", "RPC_ZAN"), ("GetBlock", "RPC_GETBLOCK"), ("Ankr", "RPC_ANKR")]]):
    if url and url not in _seen:
        _seen.add(url)
        NODES.append((name, url))
# BR15c: кандидаты из .env мимо карантина по хосту (config их обнуляет).
for _chunk in [c for c in A.raw_env.split(",") if "=" in c]:
    _n, _v = (x.strip() for x in _chunk.split("=", 1))
    _u = (os.getenv(_v, "") or "").split()[0] if os.getenv(_v, "").strip() else ""
    if _u.startswith("http") and _u not in _seen:
        _seen.add(_u)
        NODES.append((_n, _u))

_out_lock = threading.Lock()
_fh = open(A.out, "a", buffering=1)
_tls = threading.local()


def emit(row: dict) -> None:
    with _out_lock:
        _fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def sess(name: str) -> requests.Session:
    """Постоянная сессия на (поток, узел) — как HTTPProvider web3 в движке."""
    d = getattr(_tls, "d", None)
    if d is None:
        d = _tls.d = {}
    s = d.get(name)
    if s is None:
        s = d[name] = requests.Session()
        s.headers.update(UA)
    return s


def rpc(name: str, url: str, method: str, params: list, timeout: float):
    r = sess(name).post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                        timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"http {r.status_code}")
    j = r.json()
    if "error" in j:
        raise RuntimeError(str(j["error"].get("message", j["error"]))[:60])
    return j["result"]


def load_pairs() -> list:
    import db.database as db
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT market_id, borrower, MAX(timestamp) AS t FROM liq_gate_skips "
            "WHERE market_id IS NOT NULL AND market_id <> '' GROUP BY market_id, borrower "
            "ORDER BY t DESC LIMIT ?", (A.pairs * 4,)).fetchall()
    out, mids = [], set()
    for r in rows:                      # разные рынки вперёд — разные оракулы/IRM в payload
        mid = str(r[0]).lower()
        if mid in mids and len(out) < A.pairs // 2:
            continue
        mids.add(mid)
        out.append((mid if mid.startswith("0x") else "0x" + mid, str(r[1])))
        if len(out) >= A.pairs:
            break
    return out


def build_payloads(pairs: list) -> list:
    """aggregate3 confirm для каждой пары: параметры рынка и market struct читаются один раз на старте."""
    from web3 import Web3
    ref_name, ref = next((n, u) for n, u in NODES if n in ("publicnode", "blastapi", "Tenderly"))
    out = []
    for mid, borrower in pairs:
        mb = bytes.fromhex(mid[2:])
        try:
            p = rpc(ref_name, ref, "eth_call", [{"to": MORPHO, "data": "0x2c3c9157" + mid[2:]}, "latest"], 4.0)
            loan, coll, oracle, irm, lltv = decode(["address", "address", "address", "address", "uint256"],
                                                   bytes.fromhex(p[2:]))
            m = rpc(ref_name, ref, "eth_call", [{"to": MORPHO, "data": "0x" + _ENC_MARKET(mb).hex()}, "latest"], 4.0)
            mstruct = decode(["uint128"] * 6, bytes.fromhex(m[2:]))
        except Exception as e:      # noqa: BLE001
            print(f"[BR2a2] пара {mid[:10]} пропущена: {e}")
            continue
        mp = {"loanToken": loan, "collateralToken": coll, "oracle": oracle, "irm": irm, "lltv_wad": lltv}
        calls = [
            {"target": MORPHO, "allowFailure": True, "callData": _ENC_MARKET(mb)},
            {"target": Web3.to_checksum_address(oracle), "allowFailure": True, "callData": _ENC_ORACLE_PRICE()},
            {"target": MORPHO, "allowFailure": True,
             "callData": _ENC_POSITION(mb, Web3.to_checksum_address(borrower))},
            {"target": Web3.to_checksum_address(irm), "allowFailure": True,
             "callData": _enc_borrow_rate_view(mp, mstruct)},
            {"target": MC3, "allowFailure": True, "callData": _ENC_BLOCK_TIMESTAMP()},
        ]
        out.append({"mid": mid, "tx": {"to": MC3, "data": "0x" + encode_aggregate3(calls).hex(),
                                       "gas": hex(_AGG3_CALL_OPTS["gas"])}})
    return out


def one(name: str, url: str, pl: dict, kind: str, rnd: int) -> dict:
    t0 = time.time()
    row = {"k": "ans", "kind": kind, "rnd": rnd, "node": name, "mid": pl["mid"][:10], "t": round(t0, 3)}
    try:
        raw = rpc(name, url, "eth_call", [pl["tx"], "latest"], A.timeout)
        row["ok"] = len(raw) > 2
    except Exception as e:      # noqa: BLE001
        row["err"] = type(e).__name__ + ":" + str(e)[:50]
    row["ms"] = round((time.time() - t0) * 1000, 1)
    return row


POOL = ThreadPoolExecutor(max_workers=max(16, A.burst * 2))


def main() -> None:
    pairs = load_pairs()
    pls = build_payloads(pairs)
    if not pls:
        sys.exit("[BR2a2] нет пар (рынок, заёмщик) из liq_gate_skips")
    print(f"[BR2a2] nodes={len(NODES)}: {', '.join(n for n, _ in NODES)}")
    print(f"[BR2a2] payloads={len(pls)} burst={A.burst} budget={A.budget}ms spread={A.spread} gap={A.gap}s")
    emit({"k": "start", "t": time.time(), "nodes": [n for n, _ in NODES], "burst": A.burst,
          "budget": A.budget, "spread": A.spread, "payloads": len(pls)})
    # прогрев: по одному вызову на узел в каждом потоке пула не делаем — замер включает первое соединение
    end = time.time() + A.min * 60
    rnd = 0
    while time.time() < end:
        rnd += 1
        # R2: последовательно, по 3 вызова на узел
        for name, url in NODES:
            for i in range(3):
                emit(one(name, url, pls[(rnd + i) % len(pls)], "seq", rnd))
        # R3: всплеск ×burst на каждый узел по очереди
        for name, url in NODES:
            futs = [POOL.submit(one, name, url, pls[i % len(pls)], "burst", rnd) for i in range(A.burst)]
            for f in futs:
                emit(f.result())
            time.sleep(0.3)
        # R3s: всплеск ×burst, разложенный по первым spread latest-звеньям (без preconf — как цепочка без pending)
        chain = [(n, u) for n, u in NODES if n != "preconf"][:A.spread]
        futs = [POOL.submit(one, *chain[i % len(chain)], pls[i % len(pls)], "spread", rnd) for i in range(A.burst)]
        for f in futs:
            emit(f.result())
        time.sleep(A.gap)
    print(f"[BR2a2] done rounds={rnd}")


if __name__ == "__main__":
    main()
