"""TGR-BF (06.11.2026): дозаполнить batch_results посадками пачки V6 до TGR (4af5fa42, 11:53 UTC).

Источник правды — цепь: события BatchLiquidated / BatchSkipped контракта пачки (вызывает только наш движок) →
tx, блок, idx, ликвидаций, профит; квитанция → газ (L2 + l1Fee); tx → tip; ETH/USD — Chainlink на блоке.
Журнал (`[V6] summary` / `[V6] place`, выгрузка journalctl -o short-iso) — только актив/раунд/путь (vt | race):
строки summary есть с 02.11 13:23, раньше — раунд неизвестен, путь по эпохе (до Denim 05.11 18:00 VT6 не было).
Одна строка на раунд, как пишет живой `_tg_result`: tx_hash/блок/idx — первой нашей tx, газ — сумма всех.

Только печатает SQL (INSERT … по одному на строку, note начинается с 'backfill') — применять psql руками.
Повторы режет условие NOT EXISTS по tx_hash. Откат: DELETE FROM batch_results WHERE note LIKE 'backfill%'.

    python scripts/backfill_batch_results.py v6_journal.txt > backfill.sql
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import time

import requests

V6 = "0x27c5fA3137E5225905E9Ab76EcAa912Afd2F0652"
BLUE = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
ETH_USD = "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70"     # Chainlink ETH/USD Base
RPCS = ["https://base.drpc.org", "https://base.gateway.tenderly.co", "https://mainnet.base.org"]
CUTOFF = dt.datetime(2026, 11, 6, 11, 53, 0)                 # TGR LIVE — дальше пишет движок
DENIM_TS = 1793901600                                        # 05.11 18:00 UTC
VT2_LANE = "0x3f41272bb1776dc9dcd10b097321eeea8366cc0b"
# общий фид — только BTC/USD (cbBTC/tBTC/LBTC, config CHAINLINK_FEEDS); у SOL/JitoSOL, WETH/cbETH… фиды разные
FAMILY = {"cbbtc": "btc", "tbtc": "btc", "lbtc": "btc", "wbtc": "btc"}
STABLE = {"USDC", "USDbC", "USDT", "DAI", "USDS", "GHO", "USDe", "sUSDS"}


def k(t: str) -> str:
    from web3 import Web3
    return "0x" + Web3.keccak(text=t).hex().removeprefix("0x")


T_LIQ = k("BatchLiquidated(bytes32,uint256,uint256,uint256,uint256,uint256)")
T_SKIP = k("BatchSkipped(bytes32,uint8,uint256,uint256,uint256)")
SKIPS = {1: "none", 2: "min_gross", 3: "expired", 4: "price_gate"}
_s = requests.Session()


def rpc(method, params, tries=6, urls=None):
    err = None
    urls = urls or RPCS
    for i in range(tries):
        url = urls[i % len(urls)]
        try:
            r = _s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20).json()
            if "error" in r:
                raise RuntimeError(str(r["error"])[:160])
            return r["result"]
        except Exception as e:
            err = e
            time.sleep(0.5 * (i + 1))
    raise RuntimeError(f"{method}: {err}")


def call(to, data, block="latest"):
    return rpc("eth_call", [{"to": to, "data": data}, block])


def deploy_block(addr: str, hi: int) -> int:
    lo = hi - 1_500_000
    while lo < hi:
        mid = (lo + hi) // 2
        if rpc("eth_getCode", [addr, hex(mid)]) not in ("0x", "0x0"):
            hi = mid
        else:
            lo = mid + 1
    return lo


def logs(frm: int, to: int) -> list:
    """drpc (бесплатно — окно ≤ 10 000 блоков) окнами по 5000; запас — Tenderly (≤ 1000)."""
    out, b = [], frm
    while b <= to:
        e = min(to, b + 4_999)
        q = {"address": V6, "fromBlock": hex(b), "toBlock": hex(e), "topics": [[T_LIQ, T_SKIP]]}
        try:
            out += rpc("eth_getLogs", [q], tries=4, urls=["https://base.drpc.org"])
        except Exception:
            for s in range(b, e + 1, 1000):
                q2 = dict(q, fromBlock=hex(s), toBlock=hex(min(e, s + 999)))
                out += rpc("eth_getLogs", [q2], tries=4, urls=["https://base.gateway.tenderly.co"])
        b = e + 1
    return out


_mk: dict = {}


def market(mid: str) -> dict:
    if mid in _mk:
        return _mk[mid]
    r = call(BLUE, "0x2c3c9157" + mid[2:])
    loan, coll = "0x" + r[26:66], "0x" + r[90:130]

    def sym(t):
        d = call(t, "0x95d89b41")
        try:
            n = int(d[66:130], 16)
            return bytes.fromhex(d[130:130 + 2 * n]).decode()
        except Exception:
            return bytes.fromhex(d[2:66]).rstrip(b"\0").decode(errors="ignore")
    dec = call(loan, "0x313ce567")
    if not dec or dec == "0x":
        raise RuntimeError(f"market {mid}: idToMarketParams={r[:140]} loan={loan} decimals={dec!r}")
    _mk[mid] = {"loan": sym(loan), "loan_dec": int(dec, 16), "coll": sym(coll)}
    return _mk[mid]


def eth_usd(block: int) -> float:
    r = call(ETH_USD, "0xfeaf968c", hex(block))
    return int(r[66:130], 16) / 1e8


def fam(sym: str) -> set:
    """Семейство фида: «tBTC+cbBTC» → {btc}; залог cbBTC → {btc} (журнал зовёт раунд по фиду, событие — по залогу)."""
    return {FAMILY.get(a.lower(), a.lower()) for a in sym.split("+") if a}


def places(path: str) -> list:
    out = []
    for ln in open(path, encoding="utf-8"):
        m = re.search(r"\[V6\] place (\S+) round=(\d+) blk=(\d+)", ln)
        if m:
            out.append({"asset": m.group(1), "round": int(m.group(2)), "blk": int(m.group(3))})
    return out


def journal(path: str) -> list:
    """summary-строки: {t, asset, round, nstar, kinds}; place — блок первой нашей tx (для сверки)."""
    out = []
    for ln in open(path, encoding="utf-8"):
        m = re.match(r"(\S+) .*\[V6\] summary (\S+) round=(\d+) N\*=(\d+) sent=\d+ (\{[^}]*\})", ln)
        if m:
            kinds = json.loads(m.group(5).replace("'", '"'))
            out.append({"t": dt.datetime.fromisoformat(m.group(1)).astimezone(dt.timezone.utc).replace(tzinfo=None),
                        "asset": m.group(2), "round": int(m.group(3)), "nstar": int(m.group(4)), "kinds": kinds})
    return out


def main(jpath: str) -> None:
    head = int(rpc("eth_blockNumber", []), 16)
    d0 = deploy_block(V6, head)
    print(f"-- V6 {V6} deploy block {d0}, head {head}", file=sys.stderr)
    by_tx: dict = {}
    import os
    cache = os.environ.get("V6_LOGS_CACHE", "")
    if cache and os.path.exists(cache):
        all_logs = json.load(open(cache))
    else:
        all_logs = logs(d0, head)
        if cache:
            json.dump(all_logs, open(cache, "w"))
    print(f"-- логов V6: {len(all_logs)}", file=sys.stderr)
    for lg in all_logs:
        h = lg["transactionHash"].lower()
        x = by_tx.setdefault(h, {"tx": h, "block": int(lg["blockNumber"], 16), "idx": int(lg["transactionIndex"], 16),
                                 "n": 0, "profit": 0.0, "skips": [], "mids": []})
        data = bytes.fromhex(lg["data"][2:])
        # id рынка — индексированный topics[1] у обоих событий; data BatchLiquidated = (в пачке, ликвидировано,
        # погашено, брутто, профит), BatchSkipped = (причина, …)
        mid = lg["topics"][1] if len(lg["topics"]) > 1 else None
        if lg["topics"][0].lower() == T_LIQ:
            mk = market(mid)
            x["mids"].append(mid)
            x["n"] += int.from_bytes(data[32:64], "big")
            p = int.from_bytes(data[128:160], "big") / 10 ** mk["loan_dec"]
            x["profit"] += p if mk["loan"] in STABLE else 0.0
            if mk["loan"] not in STABLE and p:
                x.setdefault("non_usd", []).append(f"{p:.6g} {mk['loan']}")
        else:
            x["skips"].append(SKIPS.get(int.from_bytes(data[0:32], "big"), "?"))
            if mid:
                x["mids"].append(mid)
    print(f"-- txs с событиями V6: {len(by_tx)}", file=sys.stderr)
    for x in by_tx.values():
        rc = rpc("eth_getTransactionReceipt", [x["tx"]])
        tx = rpc("eth_getTransactionByHash", [x["tx"]])
        b = rpc("eth_getBlockByNumber", [hex(x["block"]), False])
        x["t"] = dt.datetime.fromtimestamp(int(b["timestamp"], 16), dt.timezone.utc).replace(tzinfo=None)
        gas_eth = (int(rc["gasUsed"], 16) * int(rc["effectiveGasPrice"], 16) + int(rc.get("l1Fee") or "0x0", 16)) / 1e18
        x["gas_usd"] = gas_eth * eth_usd(x["block"])
        x["from"] = (rc.get("from") or "").lower()
        x["tip"] = int(tx.get("maxPriorityFeePerGas") or tx.get("gasPrice") or "0x0", 16) / 1e9
        x["coll"] = market(x["mids"][0])["coll"] if x["mids"] else "?"
    # раунды из журнала: сопоставить tx по активу и блоку (N* − 400 … N* + 400)
    rounds = journal(jpath)
    pl = places(jpath)
    groups: dict = {}
    for x in sorted(by_tx.values(), key=lambda v: (v["block"], v["idx"])):
        if x["from"] == VT2_LANE:                  # VT2 — своя полоса, не раунд пачки
            groups[("vt2", x["tx"])] = {"r": None, "txs": [x], "vt2": True}
            continue
        f = fam(x["coll"])
        r = None
        p = [q for q in pl if fam(q["asset"]) & f and 0 <= x["block"] - q["blk"] <= 30]   # place: блок первой нашей tx
        if p:
            q = min(p, key=lambda q: x["block"] - q["blk"])
            r = next((z for z in rounds if z["asset"] == q["asset"] and z["round"] == q["round"]), None)
        if r is None:
            cand = [z for z in rounds if fam(z["asset"]) & f and -50 <= x["block"] - z["nstar"] <= 400]
            r = min(cand, key=lambda z: abs(x["block"] - z["nstar"])) if cand else None
        key = (r["asset"], r["round"]) if r else ("tx", x["tx"])
        g = groups.setdefault(key, {"r": r, "txs": []})
        g["txs"].append(x)
    n_rows = 0
    for (_a, _b), g in sorted(groups.items(), key=lambda kv: kv[1]["txs"][0]["t"]):
        txs, r = g["txs"], g["r"]
        first = txs[0]
        if first["t"] >= CUTOFF:
            continue
        if g.get("vt2"):
            path, asset, rnd = "vt2", first["coll"], None
        elif r:
            kinds = r["kinds"]
            path = "v6_vt" if "vt" in kinds else "v6_standing" if "standing" in kinds and "race" not in kinds else "v6_race"
            asset, rnd = r["asset"], r["round"]
        else:
            path = "v6_race" if int(first["t"].replace(tzinfo=dt.timezone.utc).timestamp()) < DENIM_TS else "v6"
            asset, rnd = first["coll"], None
        n = sum(t["n"] for t in txs)
        profit = sum(t["profit"] for t in txs)
        gas = sum(t["gas_usd"] for t in txs)
        sk = [s for t in txs for s in t["skips"]]
        note = "backfill" + ("" if r or g.get("vt2") else ", раунд по журналу не найден") + (f"; skip {','.join(sorted(set(sk)))}" if sk else "")
        nonusd = [s for t in txs for s in t.get("non_usd", [])]
        if nonusd:
            note += "; профит не в USD: " + ", ".join(nonusd)
        if len(txs) > 1:
            note += f"; tx {len(txs)}"
        q = lambda v: "NULL" if v is None else ("'" + str(v).replace("'", "''") + "'")   # noqa: E731
        print("INSERT INTO batch_results (timestamp, protocol, path, asset, round_id, ok, n_liq, profit_usd, gas_usd, "
              "tx_hash, block, tx_index, tip_gwei, note) SELECT "
              f"{q(first['t'].strftime('%Y-%m-%d %H:%M:%S'))}, 'morpho', {q(path)}, {q(asset)}, "
              f"{'NULL' if rnd is None else rnd}, {1 if n > 0 else 0}, {n}, {profit:.6f}, {gas:.6f}, {q(first['tx'])}, "
              f"{first['block']}, {first['idx']}, {first['tip']:.4f}, {q(note)} "
              f"WHERE NOT EXISTS (SELECT 1 FROM batch_results WHERE tx_hash = {q(first['tx'])});")
        n_rows += 1
    print(f"-- строк: {n_rows}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1])
