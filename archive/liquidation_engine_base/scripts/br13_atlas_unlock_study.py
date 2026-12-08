"""BR13 (2026-10-07) — когда Atlas НЕ разлочивает раунд с целями: классы раундов Dual-фидов периметра за N суток.

План — liquidation_engine_base_v2/docs/2026-10_BASE_PROGRAM/2026-10-07_BR13_ATLAS_UNLOCK_STUDY.md (§3 классы, §4 данные).

Что делает (только чтение RPC; БД, движок и .env не трогает):
  1. один проход getLogs окнами по 8 000 блоков (Infura; отказ → окна по 1 000 на Tenderly): агрегаторы периметра
     (`AnswerUpdated` = transmit раунда, `SecondaryRoundIdUpdated` = разлок Atlas, номер раунда в topics[1]),
     Morpho (`Liquidate`, `Borrow`), Atlas EntryPoint (`SolverTxResult` — бид/успех солвера, `MetacallResult`);
  2. N* = первый блок с ts > ts(transmit) + cutoff (как workers/svr_shot.apply_block); разлок «до N*» = блок < N*;
  3. рынки Morpho, чей оракул (MorphoChainlinkOracleV2: BASE/QUOTE_FEED_1/2) читает агрегатор раунда;
     ликвидации этих рынков в окне [transmit, N*+5] → раунд (последний transmit фида перед ликвидацией);
  4. tx ликвидаций → to/selector (Atlas — то же правило, что движок), отправитель, ставка, idx;
  5. C0 (раунд без разлока и без ликвидаций, но позиции ликвидируемы на N*): HF Morpho линеен по oracle.price(),
     поэтому суточный снимок позиций кандидатов × (цена раунда / цена фида на снимке)^±1 → HF < 1.01 → точная
     проверка aggregate3 (market, oracle.price(), position) на конце N*. Кандидаты — `Borrow` рынков за окно + запас
     `--borrow-lookback-days`. Позиции, открытые и упавшие внутри суток, не видны → оценка снизу (§9);
  6. признаки H1–H6: сдвиг цены раунда (bp), задержка transmit → разлок, раунды других фидов ±30 блоков,
     Atlas-metacall в [transmit, N*] (с разлоком/без), бид и успех солверов, час UTC.
jsonl: `round` (раунд с классом и признаками), `meta`. Разбор — br13_report.py.

Запуск — на сервере раннером (правило 12):
  nohup bash ~/probes/bin/prod_probe_run.sh br13 ~/probes/bin/br13_atlas_unlock_study.py \\
       ~/probes/bin/br13_report.py --days 90 </dev/null >/dev/null 2>&1 &
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (".", ROOT, os.path.join(ROOT, "scripts"), os.path.dirname(os.path.abspath(__file__))):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import requests  # noqa: E402
from eth_abi import decode, encode  # noqa: E402
from eth_utils import keccak  # noqa: E402

import config  # noqa: E402


def _t(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def _sel(sig: str) -> bytes:
    return keccak(text=sig)[:4]


T_ANSWER = "0x0559884fd3a460db3073b7fc896cc77986f16e378210ded43186175bf646fc5f"
T_SECONDARY = "0x8d530b9ddc4b318d28fdd4c3a21fcfecece54c1a72a824f262985b99afef009b"
T_LIQ = _t("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
T_BORROW = _t("Borrow(bytes32,address,address,address,uint256,uint256)")
T_SOLVER = "0x94e79da376f3bc5202c947c2466a329832d3e9af2f4e094a18c160868453273c"
T_METACALL = "0x1c8af9222013876e762969f616bf76d9bd3a356e39ce598256dd515b6cb7f82b"
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
BLOCK_SEC = 2
WINDOW = 8_000
HF_PREFILTER = 1.01            # 2-сут проба: 1.03 → 1146 подозрительных, 0 попаданий
LIQ_TAIL = 5                    # окно ликвидаций раунда: [transmit, N* + 5]
NEIGHBOR_BLOCKS = 15            # «раунды других фидов рядом» — ±30 с


def lif(lltv: float) -> float:
    return min(1.15, 1 / (0.3 * lltv + 0.7)) - 1


class Rpc:
    """Infura — основной (getLogs 8 000 блоков, архив); запасные — по кругу. Три исхода: результат / revert → None /
    исключение после попыток (сбой — не вердикт, считается в meta)."""

    def __init__(self, urls: list):
        self.urls, self.i, self.n, self.fail = list(urls), 0, 0, 0

    def __call__(self, method: str, params: list, tries: int = 8, url: str | None = None):
        err = None
        for k in range(tries):
            u = url or self.urls[self.i % len(self.urls)]
            try:
                self.n += 1
                r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                                  timeout=40).json()
                if "result" in r:
                    return r["result"]
                e = r.get("error") or {}
                if "revert" in str(e).lower():
                    return None
                err = str(e)[:160] if e else str(r)[:160]
            except Exception as ex:     # noqa: BLE001
                err = str(ex)[:160]
            if url is None:
                self.i += 1
            time.sleep(min(8.0, 0.7 * (k + 1)))
        self.fail += 1
        raise RuntimeError(f"{method}: {err}")

    def logs(self, b: int, e: int, addresses: list, topics: list) -> list:
        """Окно на основном узле; не вышло — окна по 1 000 по кругу (Tenderly держит 1 000)."""
        q = {"fromBlock": hex(b), "toBlock": hex(e), "address": addresses, "topics": topics}
        try:
            return self("eth_getLogs", [q], tries=5, url=self.urls[0])
        except RuntimeError:
            if e - b < 1000:
                return self("eth_getLogs", [q], tries=8)
            out = []
            for s in range(b, e + 1, 1000):
                out += self.logs(s, min(s + 999, e), addresses, topics)
            return out

    def agg3(self, calls: list, block: int) -> list | None:
        data = _sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"], [calls])
        r = self("eth_call", [{"to": MC3, "data": "0x" + data.hex(), "gas": hex(60_000_000)}, hex(block)])
        if r is None:
            return None
        return decode(["(bool,bytes)[]"], bytes.fromhex(r[2:]))[0]


def archive_urls() -> list:
    if os.environ.get("BR13_RPC"):
        return [u.strip() for u in os.environ["BR13_RPC"].split(",") if u.strip()]
    return [u for u in (getattr(config, n, "") for n in ("RPC_INFURA", "RPC_TENDERLY", "RPC_DRPC_KEY")) if u]


def perimeter_feeds(rpc: Rpc) -> dict:
    """agg (lower) → {assets, cutoff, proxy}. cbBTC и tBTC читают один агрегатор — один фид."""
    feeds = dict(getattr(config, "CHAINLINK_FEEDS", {}))
    feeds.setdefault("cbZEC", "0xC4a161651546983083AeDDDEc5878A2eAf604890")
    dual = set(getattr(config, "DUAL_AGGREGATOR_ASSETS", ())) | {"cbZEC"}
    cut_by = dict(getattr(config, "SVR_CUTOFF_SEC_BY_ASSET", {}))
    cut_by.setdefault("cbZEC", 1.0)
    cut_by.setdefault("AAVE", 30.0)
    out: dict = {}
    for a in sorted(dual):
        proxy = feeds.get(a)
        if not proxy:
            continue
        r = rpc("eth_call", [{"to": proxy, "data": "0x245a7bfc"}, "latest"])
        if not r or len(r) < 66:
            continue
        agg = "0x" + r[-40:].lower()
        e = out.setdefault(agg, {"assets": [], "proxy": proxy.lower(),
                                 "cutoff": float(cut_by.get(a, getattr(config, "SVR_DEFAULT_CUTOFF_SEC", 10.0))),
                                 "scale": float(config.chainlink_scale(a))})
        e["assets"].append(a)
    return out


def n_star(ev_blk: int, cutoff: float) -> int:
    return int(ev_blk) + int(float(cutoff) // BLOCK_SEC) + 1


def word_addr(b: bytes) -> str | None:
    return ("0x" + b[12:32].hex()) if b and len(b) >= 32 else None


def market_feeds(rpc: Rpc, mids: list, feed_aggs: dict, head: int) -> dict:
    """market id → {loan, coll, oracle, lltv, legs: [(agg, ±1)]} для рынков, чей оракул читает фид периметра."""
    morpho = config.MORPHO_BLUE_ADDRESS
    out: dict = {}
    proxy_agg: dict = {}
    for i in range(0, len(mids), 100):
        chunk = mids[i:i + 100]
        res = rpc.agg3([(morpho, True, _sel("idToMarketParams(bytes32)") + bytes.fromhex(m[2:])) for m in chunk], head)
        for m, (ok, d) in zip(chunk, res or []):
            if ok and len(d) >= 160:
                loan, coll, orc, _irm, lltv = decode(["address", "address", "address", "address", "uint256"], d)
                out[m] = {"loan": loan.lower(), "coll": coll.lower(), "oracle": orc.lower(), "lltv": lltv / 1e18}
    sels = [("BASE_FEED_1()", 1), ("BASE_FEED_2()", 1), ("QUOTE_FEED_1()", -1), ("QUOTE_FEED_2()", -1)]
    ms = list(out)
    for i in range(0, len(ms), 50):
        chunk = ms[i:i + 50]
        calls = [(out[m]["oracle"], True, _sel(s)) for m in chunk for s, _ in sels]
        res = rpc.agg3(calls, head) or []
        for j, m in enumerate(chunk):
            legs = []
            for k, (_s, sign) in enumerate(sels):
                ok, d = res[j * 4 + k] if j * 4 + k < len(res) else (False, b"")
                f = word_addr(d) if ok else None
                if f and int(f, 16):
                    legs.append((f, sign))
            out[m]["feed_proxies"] = legs
    proxies = sorted({f for m in out.values() for f, _ in m.get("feed_proxies", [])})
    for i in range(0, len(proxies), 100):
        chunk = proxies[i:i + 100]
        res = rpc.agg3([(p, True, bytes.fromhex("245a7bfc")) for p in chunk], head) or []
        for p, (ok, d) in zip(chunk, res):
            proxy_agg[p] = word_addr(d) if ok else None
    for m, mk in out.items():
        mk["legs"] = [(proxy_agg.get(p) or p, s) for p, s in mk.get("feed_proxies", [])
                      if (proxy_agg.get(p) or p) in feed_aggs]
    return {m: mk for m, mk in out.items() if mk["legs"]}


def hf_from(market_res, price_res, pos_res, lltv: float) -> float | None:
    """HF Morpho на прочитанном состоянии (без начисления процентов — грубо в сторону «здоровее»)."""
    try:
        mk = decode(["uint128"] * 6, market_res)
        tba, tbs = int(mk[2]), int(mk[3])
        (price,) = decode(["uint256"], price_res)
        _ss, bs, coll = decode(["uint256", "uint128", "uint128"], pos_res)
    except Exception:       # noqa: BLE001
        return None
    if bs <= 0 or coll <= 0 or tbs <= 0 or price <= 0:
        return None
    borrow = bs * tba // tbs
    if borrow <= 0:
        return None
    return coll * price / 10 ** 36 * lltv / borrow


def snapshot(rpc: Rpc, mid: str, mk: dict, borrowers: list, block: int) -> tuple[dict, dict]:
    """→ ({borrower: (hf, borrow_raw)}, {"price": oracle.price()}). Сбой — пусто (считается в meta)."""
    morpho = config.MORPHO_BLUE_ADDRESS
    mb = bytes.fromhex(mid[2:])
    hf: dict = {}
    head = [(morpho, True, _sel("market(bytes32)") + mb), (mk["oracle"], True, _sel("price()"))]
    price = None
    for i in range(0, max(1, len(borrowers)), 300):
        chunk = borrowers[i:i + 300]
        calls = head + [(morpho, True, _sel("position(bytes32,address)") + mb + bytes(12) + bytes.fromhex(b[2:]))
                        for b in chunk]
        res = rpc.agg3(calls, block)
        if not res or not res[0][0] or not res[1][0]:
            continue
        price = decode(["uint256"], res[1][1])[0]
        mk_dec = decode(["uint128"] * 6, res[0][1])
        for b, (ok, d) in zip(chunk, res[2:]):
            if not ok:
                continue
            h = hf_from(res[0][1], res[1][1], d, mk["lltv"])
            if h is not None:
                _ss, bs, _c = decode(["uint256", "uint128", "uint128"], d)
                hf[b] = (h, bs * int(mk_dec[2]) // max(1, int(mk_dec[3])))
    return hf, {"price": price}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=90.0)
    ap.add_argument("--borrow-lookback-days", type=float, default=90.0,
                    help="запас Borrow до начала окна — кандидаты C0")
    ap.add_argument("--no-c0", action="store_true")
    ap.add_argument("--snap-hours", type=float, default=24.0)
    ap.add_argument("--hf-prefilter", type=float, default=HF_PREFILTER)
    a = ap.parse_args()
    urls = archive_urls()
    if not urls:
        sys.exit("нет RPC_INFURA / BR13_RPC — нужен узел с историческим getLogs")
    rpc = Rpc(urls)
    t0 = time.time()
    head = int(rpc("eth_blockNumber", []), 16)
    start = head - int(a.days * 86400 / BLOCK_SEC)
    feeds = perimeter_feeds(rpc)
    print(f"[BR13] фиды: " + ", ".join(f"{'+'.join(v['assets'])}={k[:10]} cutoff={v['cutoff']:g}"
                                      for k, v in feeds.items()), flush=True)
    morpho = config.MORPHO_BLUE_ADDRESS.lower()
    atlas = str(getattr(config, "ATLAS_ENTRYPOINT_BASE", "0x583dcfef0d240dc80753f0f0b26513fee27d9b77")).lower()
    eps = {str(x).lower() for x in getattr(config, "ATLAS_ENTRYPOINTS", ())} | {atlas}

    # ── 1. логи окна ─────────────────────────────────────────────────────────
    addrs = list(feeds) + [morpho, atlas]
    topics = [[T_ANSWER, T_SECONDARY, T_LIQ, T_BORROW, T_SOLVER, T_METACALL]]
    rounds, unlocks, liqs, borrows, atlas_tx = [], {}, [], {}, {}
    b = start
    nwin = 0
    while b <= head:
        e = min(b + WINDOW - 1, head)
        for lg in rpc.logs(b, e, addrs, topics):
            t0_, addr = lg["topics"][0], lg["address"].lower()
            bn, idx = int(lg["blockNumber"], 16), int(lg["transactionIndex"], 16)
            if addr in feeds and t0_ == T_ANSWER:
                ans = int(lg["topics"][1], 16)
                if ans >= 2 ** 255:
                    ans -= 2 ** 256
                rounds.append({"agg": addr, "round": int(lg["topics"][2], 16), "ev_blk": bn, "ev_idx": idx,
                               "answer": ans / feeds[addr]["scale"], "tx": lg["transactionHash"]})
            elif addr in feeds and t0_ == T_SECONDARY:
                unlocks[(addr, int(lg["topics"][1], 16))] = {"blk": bn, "idx": idx, "tx": lg["transactionHash"]}
            elif addr == morpho and t0_ == T_LIQ:
                d = lg["data"][2:]
                w = [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]
                liqs.append({"blk": bn, "idx": idx, "market": lg["topics"][1], "caller": "0x" + lg["topics"][2][26:],
                             "borrower": "0x" + lg["topics"][3][26:], "repaid": w[0] if w else 0,
                             "bad_debt": w[3] if len(w) > 3 else 0, "tx": lg["transactionHash"]})
            elif addr == morpho and t0_ == T_BORROW:
                borrows.setdefault(lg["topics"][1], set()).add("0x" + lg["topics"][2][26:])
            elif addr == atlas and t0_ in (T_SOLVER, T_METACALL):
                x = atlas_tx.setdefault(lg["transactionHash"], {"blk": bn, "idx": idx, "solvers": 0, "solver_ok": 0,
                                                               "bid_wei": 0, "metacall": False})
                if t0_ == T_METACALL:
                    x["metacall"] = True
                else:
                    d = lg["data"][2:]
                    w = [int(d[i:i + 64], 16) for i in range(0, min(len(d), 256), 64)]
                    x["solvers"] += 1
                    if len(w) > 3 and w[3]:
                        x["solver_ok"] += 1
                        x["bid_wei"] += w[1]
        nwin += 1
        if nwin % 50 == 0:
            print(f"[BR13] логи: {b - start}/{head - start} блоков, раундов {len(rounds)}, разлоков {len(unlocks)}, "
                  f"ликвидаций {len(liqs)}, rpc={rpc.n}", flush=True)
        b = e + 1
    print(f"[BR13] логи готовы: раундов {len(rounds)}, разлоков {len(unlocks)}, ликвидаций Morpho {len(liqs)}, "
          f"Atlas tx {len(atlas_tx)}, rpc={rpc.n} ({time.time() - t0:.0f} с)", flush=True)

    # ── 2. рынки фидов ───────────────────────────────────────────────────────
    mids = sorted({lg["market"] for lg in liqs} | set(borrows))
    markets = market_feeds(rpc, mids, feeds, head)
    agg_markets: dict = {}
    for m, mk in markets.items():
        for agg, sign in mk["legs"]:
            agg_markets.setdefault(agg, []).append((m, sign))
    print(f"[BR13] рынков Morpho с фидом периметра: {len(markets)} из {len(mids)}", flush=True)

    # токены: символ, decimals, цена (DefiLlama, текущая)
    toks = sorted({mk["loan"] for mk in markets.values()} | {mk["coll"] for mk in markets.values()})
    meta_t: dict = {}
    res = rpc.agg3([(t, True, _sel("symbol()")) for t in toks] + [(t, True, _sel("decimals()")) for t in toks], head) or []
    for i, t in enumerate(toks):
        sym, dec = "?", 18
        try:
            ok, d = res[i]
            if ok:
                sym = decode(["string"], d)[0] if len(d) >= 96 else d.rstrip(b"\0").decode(errors="ignore")
            ok, d = res[len(toks) + i]
            if ok:
                dec = decode(["uint8"], d)[0]
        except Exception:       # noqa: BLE001
            pass
        meta_t[t] = {"sym": sym, "dec": dec}
    from base_market_watch import llama_prices
    px = llama_prices(toks)

    # ── 3. tx ликвидаций рынков периметра ───────────────────────────────────
    liqs = [x for x in liqs if x["market"] in markets]
    txs = sorted({x["tx"] for x in liqs} | {u["tx"] for u in unlocks.values()})
    with ThreadPoolExecutor(4) as ex:
        txinfo = dict(zip(txs, ex.map(lambda h: _safe(rpc, "eth_getTransactionByHash", [h]), txs)))
    for x in liqs:
        tx = txinfo.get(x["tx"]) or {}
        mk = markets[x["market"]]
        to = (tx.get("to") or "").lower()
        x["to"], x["from"] = to, (tx.get("from") or "").lower()
        x["tip_gwei"] = int(tx.get("maxPriorityFeePerGas") or tx.get("gasPrice") or "0x0", 16) / 1e9
        x["atlas"] = bool(tx) and (to in eps or (tx.get("input") or "")[:10].lower() == config.ATLAS_METACALL_SELECTOR)
        x["unknown_tx"] = not tx
        p = px.get(mk["loan"])
        x["repaid_usd"] = (x["repaid"] / 10 ** meta_t.get(mk["loan"], {}).get("dec", 18) * p) if p is not None else None
        x["prem_usd"] = x["repaid_usd"] * lif(mk["lltv"]) if x["repaid_usd"] is not None else None
        x["pair"] = f'{meta_t.get(mk["coll"], {}).get("sym")}/{meta_t.get(mk["loan"], {}).get("sym")}'

    # ── 4. раунды: N*, разлок, ликвидации, признаки ─────────────────────────
    rounds.sort(key=lambda r: (r["ev_blk"], r["ev_idx"]))
    prev_ans: dict = {}
    by_agg: dict = {}
    for r in rounds:
        f = feeds[r["agg"]]
        r["assets"] = f["assets"]
        r["n_star"] = n_star(r["ev_blk"], f["cutoff"])
        p0 = prev_ans.get(r["agg"])
        r["move_bp"] = (r["answer"] / p0 - 1) * 1e4 if p0 else None
        prev_ans[r["agg"]] = r["answer"]
        u = unlocks.get((r["agg"], r["round"]))
        r["unlock_blk"] = u["blk"] if u else None
        r["unlocked"] = bool(u) and u["blk"] < r["n_star"]
        r["unlock_delay_blk"] = (u["blk"] - r["ev_blk"]) if u else None
        r["unlock_tip_gwei"] = (int((txinfo.get(u["tx"]) or {}).get("maxPriorityFeePerGas") or "0x0", 16) / 1e9
                                if u else None)
        if u and u["tx"] in atlas_tx:
            at = atlas_tx[u["tx"]]
            r["unlock_solvers"], r["unlock_solver_ok"], r["unlock_bid_eth"] = (at["solvers"], at["solver_ok"],
                                                                              at["bid_wei"] / 1e18)
        r["hour"] = time.gmtime(_ts(r["ev_blk"])).tm_hour
        r["ts"] = _ts(r["ev_blk"])
        r["markets"] = [m for m, _ in agg_markets.get(r["agg"], [])]
        r["liqs"] = []
        by_agg.setdefault(r["agg"], []).append(r)
    # ликвидация → последний раунд фида её рынка с ev_blk ≤ blk ≤ N*+5
    for x in liqs:
        best = None
        for agg, _s in markets[x["market"]]["legs"]:
            for r in reversed(by_agg.get(agg, [])):
                if r["ev_blk"] <= x["blk"]:
                    if x["blk"] <= r["n_star"] + LIQ_TAIL and (best is None or r["ev_blk"] > best["ev_blk"]):
                        best = r
                    break
        if best is not None:
            best["liqs"].append({k: x[k] for k in ("blk", "idx", "borrower", "market", "pair", "repaid_usd", "prem_usd",
                                                   "atlas", "unknown_tx", "to", "from", "tip_gwei", "tx", "bad_debt")}
                                | {"rel": x["blk"] - best["n_star"]})
            x["round"] = (best["agg"], best["round"])
        else:
            # вне окон раундов (BR13 разбор): последний раунд каждого фида рынка до ликвидации — отставание от его N*
            x["prev"] = []
            for agg, _s in markets[x["market"]]["legs"]:
                for r in reversed(by_agg.get(agg, [])):
                    if r["ev_blk"] <= x["blk"]:
                        x["prev"].append({"agg": agg, "assets": r["assets"], "round": r["round"], "n_star": r["n_star"],
                                          "unlocked": r["unlocked"], "lag_blk": x["blk"] - r["n_star"]})
                        break
    # соседи и Atlas-metacall в окне раунда
    ev_sorted = [(r["ev_blk"], r["agg"]) for r in rounds]
    atl_sorted = sorted((v["blk"], h) for h, v in atlas_tx.items())
    import bisect
    ev_blks = [e for e, _ in ev_sorted]
    at_blks = [b_ for b_, _ in atl_sorted]
    for r in rounds:
        lo, hi = bisect.bisect_left(ev_blks, r["ev_blk"] - NEIGHBOR_BLOCKS), bisect.bisect_right(ev_blks, r["ev_blk"] + NEIGHBOR_BLOCKS)
        r["neighbors"] = len({ev_sorted[i][1] for i in range(lo, hi)} - {r["agg"]})
        lo, hi = bisect.bisect_left(at_blks, r["ev_blk"]), bisect.bisect_left(at_blks, r["n_star"])
        mc = [atlas_tx[atl_sorted[i][1]] for i in range(lo, hi)]
        r["atlas_metacalls"] = len(mc)
        r["atlas_solvers"] = sum(m["solvers"] for m in mc)
        r["atlas_solver_ok"] = sum(m["solver_ok"] for m in mc)

    # ── 5. C0: ликвидируемо на N*, но никто не взял ─────────────────────────
    c0_stats = {"rounds_checked": 0, "prefiltered": 0, "exact_calls": 0, "snap_calls": 0, "snap_fail": 0}
    if not a.no_c0:
        _c0(rpc, a, rounds, markets, agg_markets, borrows, head, start, feeds, meta_t, px, c0_stats)

    # ── 6. классы ────────────────────────────────────────────────────────────
    for r in rounds:
        at = [x for x in r["liqs"] if x["atlas"]]
        if r["unlocked"]:
            r["cls"] = "A" if at else ("A'" if r["liqs"] else "B")
        else:
            r["cls"] = "C" if r["liqs"] else ("C0" if r.get("c0") else "E")

    with open(a.out, "w") as out:
        for r in rounds:
            out.write(json.dumps(r, default=str) + "\n")
        for x in liqs:
            if "round" not in x:
                out.write(json.dumps({"k": "liq_u"} | {k: x.get(k) for k in (
                    "blk", "idx", "borrower", "market", "pair", "repaid_usd", "prem_usd", "atlas", "unknown_tx", "to",
                    "from", "tip_gwei", "tx", "bad_debt", "prev")}, default=str) + "\n")
        out.write(json.dumps({"k": "meta", "head": head, "start": start, "days": a.days, "rounds": len(rounds),
                              "unlocks": len(unlocks), "liqs_perimeter": len(liqs),
                              "liqs_unassigned": sum(1 for x in liqs if "round" not in x),
                              "liqs_unassigned_prem": sum(x["prem_usd"] or 0 for x in liqs if "round" not in x),
                              "atlas_tx": len(atlas_tx), "markets": len(markets),
                              "feeds": {k: v["assets"] for k, v in feeds.items()},
                              "first_unlock": {"+".join(feeds[k]["assets"]): min((u["blk"] for (ag, _), u in unlocks.items()
                                                                                 if ag == k), default=None) for k in feeds},
                              "c0": c0_stats, "rpc_calls": rpc.n, "rpc_failed": rpc.fail,
                              "elapsed_s": round(time.time() - t0), "ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())})
                  + "\n")
    print(f"[BR13] готово: раундов {len(rounds)}, rpc={rpc.n} (сбоев {rpc.fail}), {time.time() - t0:.0f} с", flush=True)


def _ts(blk: int) -> int:
    return int(config.BASE_GENESIS_TS) + int(config.BASE_BLOCK_TIME_SEC) * int(blk)


def _safe(rpc: Rpc, method: str, params: list):
    try:
        return rpc(method, params)
    except Exception:       # noqa: BLE001
        return None


def _c0(rpc, a, rounds, markets, agg_markets, borrows, head, start, feeds, meta_t, px, st) -> None:
    """Раунды без разлока и без ликвидаций: суточный снимок HF кандидатов × сдвиг цены фида → точная проверка на N*."""
    # кандидаты: Borrow за окно + запас назад
    lb_start = start - int(a.borrow_lookback_days * 86400 / BLOCK_SEC)
    mids = sorted(markets)
    b = lb_start
    while b < start and a.borrow_lookback_days > 0:
        e = min(b + WINDOW - 1, start - 1)
        for i in range(0, len(mids), 50):
            for lg in rpc.logs(b, e, [config.MORPHO_BLUE_ADDRESS], [T_BORROW, mids[i:i + 50]]):
                borrows.setdefault(lg["topics"][1], set()).add("0x" + lg["topics"][2][26:])
        b = e + 1
    cand = {m: sorted(borrows.get(m, ())) for m in mids}
    print(f"[BR13] C0: кандидатов {sum(len(v) for v in cand.values())} в {len(mids)} рынках, rpc={rpc.n}", flush=True)
    step = int(a.snap_hours * 3600 / BLOCK_SEC)
    snaps: dict = {}            # (market, k) → (hf dict, price, block)

    def snap(m: str, k: int):
        key = (m, k)
        if key not in snaps:
            blk = start + k * step
            try:
                hf, pr = snapshot(rpc, m, markets[m], cand[m], blk)
                st["snap_calls"] += 1 + len(cand[m]) // 300
            except Exception:       # noqa: BLE001
                hf, pr = {}, {"price": None}
                st["snap_fail"] += 1
            snaps[key] = (hf, pr["price"], blk)
            st["zombie_pos_snap"] = st.get("zombie_pos_snap", 0) + sum(1 for h, _br in hf.values() if h < 1.0)
        return snaps[key]

    # цена фида на снимке = ответ последнего раунда того же агрегатора ≤ блока снимка
    by_agg: dict = {}
    for r in rounds:
        by_agg.setdefault(r["agg"], []).append(r)
    import bisect

    def feed_answer(agg: str, blk: int):
        rs = by_agg.get(agg, [])
        i = bisect.bisect_right([x["ev_blk"] for x in rs], blk) - 1
        return rs[i]["answer"] if i >= 0 else None

    todo = [r for r in rounds if not r["unlocked"] and not r["liqs"] and r["markets"]]
    for n, r in enumerate(todo):
        st["rounds_checked"] += 1
        k = max(0, (r["n_star"] - start) // step)
        hits = []
        for m, sign in agg_markets.get(r["agg"], []):
            hf, _p, blk = snap(m, k)
            a0 = feed_answer(r["agg"], blk)
            if not hf or not a0 or a0 <= 0 or r["answer"] <= 0:
                continue
            ratio = (r["answer"] / a0) ** sign
            # HF < 1 уже на снимке — «зомби» (ликвидировать невыгодно/пыль): не цель раунда (счёт — в snap)
            sus = [bw for bw, (h, _br) in hf.items() if h >= 1.0 and h * ratio < a.hf_prefilter]
            if not sus:
                continue
            st["prefiltered"] += len(sus)
            mk = markets[m]
            mb = bytes.fromhex(m[2:])
            calls = [(config.MORPHO_BLUE_ADDRESS, True, _sel("market(bytes32)") + mb), (mk["oracle"], True, _sel("price()"))]
            calls += [(config.MORPHO_BLUE_ADDRESS, True, _sel("position(bytes32,address)") + mb + bytes(12)
                       + bytes.fromhex(bw[2:])) for bw in sus[:300]]
            try:
                res = rpc.agg3(calls, r["n_star"])
                prev = rpc.agg3(calls, r["n_star"] - 1)       # стала ликвидируемой именно этим раундом?
                st["exact_calls"] += 2
            except Exception:       # noqa: BLE001
                st["exact_fail"] = st.get("exact_fail", 0) + 1
                continue
            if not res or not res[0][0] or not res[1][0]:
                continue
            mkd = decode(["uint128"] * 6, res[0][1])
            dec = meta_t.get(mk["loan"], {}).get("dec", 18)
            p = px.get(mk["loan"])
            for j, (bw, (ok, d)) in enumerate(zip(sus, res[2:])):
                h = hf_from(res[0][1], res[1][1], d, mk["lltv"]) if ok else None
                h_prev = None
                if prev and prev[0][0] and prev[1][0] and j + 2 < len(prev) and prev[j + 2][0]:
                    h_prev = hf_from(prev[0][1], prev[1][1], prev[j + 2][1], mk["lltv"])
                if h is not None and h < 1.0 and h_prev is not None and h_prev < 1.0:
                    st["already_liq"] = st.get("already_liq", 0) + 1
                    continue
                if h is not None and h < 1.0:
                    _ss, bs, _c = decode(["uint256", "uint128", "uint128"], d)
                    debt = bs * int(mkd[2]) // max(1, int(mkd[3])) / 10 ** dec
                    debt_usd = debt * p if p is not None else None
                    hits.append({"borrower": bw, "market": m, "hf": round(h, 5),
                                 "hf_prev": round(h_prev, 5) if h_prev is not None else None,
                                 "debt_usd": debt_usd, "prem_usd": debt_usd * lif(mk["lltv"]) if debt_usd else None,
                                 "pair": f'{meta_t.get(mk["coll"], {}).get("sym")}/{meta_t.get(mk["loan"], {}).get("sym")}'})
        if hits:
            r["c0"] = hits
        if (n + 1) % 500 == 0:
            print(f"[BR13] C0: {n + 1}/{len(todo)} раундов, подозрительных {st['prefiltered']}, "
                  f"снимков {len(snaps)}, rpc={rpc.n}", flush=True)


if __name__ == "__main__":
    main()
