"""BR5 (2026-10-04) — ончейн-скан рынка ликвидаций Base: «новые рынки с ликвидациями вне периметра».

Зачем. cbZEC/USDC (рынок сентября, SVR-фид без Atlas) дал $6.0k открытой премии за 3.5 недели, пока
основной рынок молчал, — а движок видел его только как `collateral_not_whitelisted`. Периметр нужно
пересматривать по данным, а не раз в месяц руками (BR0 §3.5, F5). Вывод «рынок = $X» должен иметь
срок годности — поэтому скан в репо и по расписанию, а не в неотслеженных скриптах ревью.

Что делает (только чтение RPC; БД и движок не трогает):
  1. события ликвидаций всех протоколов Base за N суток (Aave `LiquidationCall`, Moonwell/Compound v2
     `LiquidateBorrow`, Comet `AbsorbDebt`, Morpho/Euler `Liquidate`) — окна по 8 000 блоков, узел с
     историей (RPC_INFURA: бесплатные режут getLogs до 1–2k блоков);
  2. tx → роутер/селектор/ставка; сегменты: atlas (EntryPoint/`metacall`, то же правило, что движок),
     ours (наш контракт), open;
  3. Morpho: `idToMarketParams` → пара, LLTV, оракул; периметр = залог в `COLLATERAL_WHITELIST`
     (как `morpho_discovery`); для рынков вне периметра — тип фида оракула (`BASE_FEED_1` →
     `aggregator()` → `typeAndVersion`: DualAggregator = SVR);
  4. цены — DefiLlama по адресу токена (текущие; неоценённые считаются отдельно);
  5. «новизна» — файл состояния: рынок вне периметра, которого не было в прошлых отчётах, помечается 🆕.
jsonl: строки `ev` (событие), `mkt` (рынок Morpho), `meta`. Разбор — base_market_watch_report.py.

Запуск — на сервере через раннер (правило 12), еженедельно cron:
  bash ~/probes/bin/prod_probe_run.sh market_watch ~/probes/bin/base_market_watch.py \
       ~/probes/bin/base_market_watch_report.py --days 7
Разово 30 суток: тот же вызов с `--days 30`.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, ".")
import requests  # noqa: E402
from eth_utils import keccak  # noqa: E402

import config  # noqa: E402


def _t(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


TOPICS = {
    _t("LiquidationCall(address,address,address,uint256,uint256,address,bool)"): "aave",
    _t("LiquidateBorrow(address,address,uint256,address,uint256)"): "moonwell",
    _t("AbsorbDebt(address,address,uint256,uint256)"): "comet",
    _t("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)"): "morpho",
    _t("Liquidate(address,address,address,uint256,uint256)"): "euler",
}
BLOCK_SEC_PRE, BLOCK_SEC_DENIM = 2.0, 0.2   # до/после Base Denim (05.11.2026 18:00 UTC)
WINDOW = 8_000
# Бонус ликвидатора, грубо (как скан 27.09): Morpho — LIF от LLTV, прочие — типовые.
BONUS = {"aave": 0.06, "moonwell": 0.08, "comet": 0.05, "euler": 0.05}


def lif(lltv: float) -> float:
    return min(1.15, 1 / (0.3 * lltv + 0.7)) - 1


def archive_urls(env: str) -> list:
    """Узлы с историческим getLogs. BR5-разбор 05.10: первый прогон 30 сут упал на 429 Infura
    (-32005), бэкфилл потерял 57 строк на том же — один узел без ротации. publicnode архив без
    токена не отдаёт (403), поэтому его здесь нет."""
    if os.environ.get(env):
        return [u.strip() for u in os.environ[env].split(",") if u.strip()]
    return [u for u in (getattr(config, n, "") for n in
                        # 07.11: blastapi — 10 блоков, drpc free — отказ, tenderly — 1000 → только Infura;
                        # #1 первым выжигал квоту (429) — порядок 3→2→1, ротация по отказу.
                        ("RPC_INFURA_3", "RPC_INFURA_2", "RPC_INFURA")) if u]


# MW-DN (07.11): всё, кроме getLogs (tx по хэшу, eth_call @latest, блоки бинпоиска), — на бесплатные
# бесключевые узлы; архивный ключ (Infura) только под getLogs. 07.11 Infura #1 отдал 429 по квоте —
# прогон ~4k вызовов на ключах движка их выжигает (правило: холодные — бесключевые первыми).
LIGHT_URLS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org", "https://base.drpc.org"]


class Rpc:
    def __init__(self, urls: list):
        self.urls, self.i, self.n, self.fail = list(urls), 0, 0, 0

    def __call__(self, method: str, params: list, tries: int = 8):
        err = None
        for i in range(tries):
            url = self.urls[self.i % len(self.urls)]
            try:
                self.n += 1
                r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method,
                                             "params": params}, timeout=30).json()
                if "result" in r:
                    return r["result"]
                if "revert" in str(r.get("error", "")).lower():
                    return None
                err = r.get("error") or str(r)[:160]
            except Exception as e:      # noqa: BLE001
                err = e
            self.i += 1                 # следующий узел, а не тот же лимит ещё раз
            time.sleep(min(8.0, 0.7 * (i + 1)))
        self.fail += 1
        if method == "eth_getLogs":
            raise RuntimeError(f"getLogs: {str(err)[:120]}")
        return None

    def many(self, calls: list) -> list:
        with ThreadPoolExecutor(4) as ex:       # Infura душит батчи — одиночные параллельно; 8 ловили 429
            return list(ex.map(lambda c: self(*c), calls))

    def logs(self, b: int, e: int, topics: list) -> list:
        """getLogs окна; отказ — пополам (у запасных узлов диапазон меньше, чем у Infura)."""
        try:
            return self("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "topics": topics}], tries=4)
        except RuntimeError:
            if e - b < 250:
                raise
            m = (b + e) // 2
            return self.logs(b, m, topics) + self.logs(m + 1, e, topics)


def block_ts(rpc: Rpc, bn: int) -> int:
    return int(rpc("eth_getBlockByNumber", [hex(bn), False])["timestamp"], 16)


def block_at(rpc: Rpc, ts: int, lo: int, hi: int) -> int:
    """Первый блок с timestamp ≥ ts (бинарный поиск, ~22 вызова). MW-DN 07.11: после Denim блок 0.2 с —
    «сутки × 86400 / 2» давал 1/10 окна (--days 7 = ~17 ч), поэтому окно — по времени цепи."""
    while lo < hi:
        m = (lo + hi) // 2
        if block_ts(rpc, m) < ts:
            lo = m + 1
        else:
            hi = m
    return lo


def bn_to_ts(bn: int, fork_bn: int, fork_ts: int) -> float:
    """Время блока по опорной точке Denim: до — 2 с, после — 0.2 с (без вызова на каждое событие)."""
    return fork_ts + (bn - fork_bn) * (BLOCK_SEC_DENIM if bn >= fork_bn else BLOCK_SEC_PRE)


def call(to: str, data: str) -> tuple:
    return ("eth_call", [{"to": to, "data": data}, "latest"])


def word_addr(r: str | None, i: int = 0) -> str | None:
    if not r or len(r) < 2 + 64 * (i + 1):
        return None
    return "0x" + r[2 + 64 * i + 24: 2 + 64 * (i + 1)]


def dsym(r: str | None) -> str:
    try:
        b = bytes.fromhex(r[2:])
        if len(b) >= 96:
            n = int.from_bytes(b[32:64], "big")
            return b[64:64 + n].decode(errors="ignore")
        return b.rstrip(b"\0").decode(errors="ignore") or "?"
    except Exception:       # noqa: BLE001
        return "?"


def llama_prices(addrs: list) -> dict:
    out = {}
    for i in range(0, len(addrs), 60):
        chunk = addrs[i:i + 60]
        try:
            r = requests.get("https://coins.llama.fi/prices/current/"
                             + ",".join(f"base:{a}" for a in chunk), timeout=30).json()
            for k, v in (r.get("coins") or {}).items():
                out[k.split(":", 1)[1].lower()] = float(v["price"])
        except Exception as e:      # noqa: BLE001
            print(f"[MARKET_WATCH] DefiLlama: {e}", flush=True)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=7.0)
    ap.add_argument("--state", default=os.path.expanduser("~/probes/market_watch_state.json"),
                    help="известные рынки вне периметра (для пометки 🆕)")
    a = ap.parse_args()
    urls = archive_urls("MARKET_WATCH_RPC")
    if not urls:
        sys.exit("нет RPC_INFURA / MARKET_WATCH_RPC — нужен узел с историческим getLogs")
    logs_rpc = Rpc(urls)
    rpc = Rpc((os.environ.get("MARKET_WATCH_LIGHT_RPC", "").split(",") if os.environ.get("MARKET_WATCH_LIGHT_RPC")
               else LIGHT_URLS) + urls)

    head = int(rpc("eth_blockNumber", []), 16)
    head_ts = block_ts(rpc, head)
    lo = max(0, head - int(a.days * 86400 / BLOCK_SEC_DENIM))
    start = block_at(rpc, head_ts - int(a.days * 86400), lo, head)
    denim_ts = int(getattr(config, "DENIM_ACTIVATION_TS", 1793901600))
    if head_ts < denim_ts:
        fork_bn, fork_ts = head, head_ts           # Denim ещё не наступил — всё по 2 с от головы
    else:
        fork_bn = block_at(rpc, denim_ts, max(0, head - int((head_ts - denim_ts) / BLOCK_SEC_DENIM) - 10), head)
        fork_ts = block_ts(rpc, fork_bn)
    logs = []
    b = start
    while b <= head:
        e = min(b + WINDOW - 1, head)
        logs += logs_rpc.logs(b, e, [list(TOPICS)])
        b = e + 1
    print(f"[MARKET_WATCH] блоки {start}–{head} ({a.days:g} сут): событий {len(logs)}, rpc={rpc.n} logs_rpc={logs_rpc.n}", flush=True)

    txs = sorted({lg["transactionHash"] for lg in logs})
    txinfo = dict(zip(txs, rpc.many([("eth_getTransactionByHash", [h]) for h in txs])))

    morpho = config.MORPHO_BLUE_ADDRESS
    mids = sorted({lg["topics"][1] for lg in logs if TOPICS[lg["topics"][0]] == "morpho"
                   and lg["address"].lower() == morpho.lower()})
    market = {}
    for m, r in zip(mids, rpc.many([call(morpho, "0x2c3c9157" + m[2:]) for m in mids])):
        if r and len(r) >= 2 + 64 * 5:
            market[m] = {"loan": word_addr(r, 0), "coll": word_addr(r, 1), "oracle": word_addr(r, 2),
                         "lltv": int(r[2 + 64 * 4: 2 + 64 * 5], 16) / 1e18}
    mw = [lg for lg in logs if TOPICS[lg["topics"][0]] == "moonwell"]
    # LiquidateBorrow(liquidator, borrower, repayAmount, cTokenCollateral, seizeTokens) — 4-е слово = mToken залога
    mtoks = sorted({lg["address"].lower() for lg in mw}
                   | {"0x" + lg["data"][2 + 64 * 3 + 24: 2 + 64 * 4] for lg in mw if len(lg["data"]) >= 2 + 64 * 4})
    und = dict(zip(mtoks, (word_addr(r) for r in rpc.many([call(t, "0x6f307dc3") for t in mtoks]))))

    addrs = set()
    for mk in market.values():
        addrs |= {mk["loan"], mk["coll"]}
    for lg in logs:
        if TOPICS[lg["topics"][0]] == "aave":
            addrs |= {"0x" + lg["topics"][1][26:], "0x" + lg["topics"][2][26:]}
    addrs |= {u for u in und.values() if u}
    addrs = sorted(x.lower() for x in addrs if x)
    syms = rpc.many([call(x, "0x95d89b41") for x in addrs])
    decs = rpc.many([call(x, "0x313ce567") for x in addrs])
    meta = {x: {"sym": dsym(s), "dec": int(d, 16) if d and d != "0x" else 18}
            for x, s, d in zip(addrs, syms, decs)}
    px = llama_prices(addrs)

    wl = {x.lower() for x in getattr(config, "COLLATERAL_WHITELIST", [])}
    ours = {str(x).lower() for x in (
        getattr(config, "CONTRACT_ADDRESS", ""), getattr(config, "MORPHO_V5_CONTRACT_ADDRESS", ""),
        getattr(config, "MORPHO_V6_CONTRACT_ADDRESS", ""),      # пачка V6 (07.11: считалась «open»)
        os.getenv("MORPHO_CONTRACT_ADDRESS", ""), os.getenv("PROTOCOL_CONTRACT_ADDRESS", "")) if x}
    eps = config.ATLAS_ENTRYPOINTS

    try:
        state = json.load(open(a.state))
    except Exception:       # noqa: BLE001
        state = {"known_outside": {}}
    known = state.setdefault("known_outside", {})

    out = open(a.out, "w")
    unpriced = {}
    for lg in logs:
        p = TOPICS[lg["topics"][0]]
        tx = txinfo.get(lg["transactionHash"]) or {}
        to = (tx.get("to") or "").lower()
        sel = (tx.get("input") or "")[:10].lower()
        data = lg["data"][2:]
        w = [int(data[i:i + 64], 16) for i in range(0, len(data), 64)]
        bn = int(lg["blockNumber"], 16)
        ev = {"k": "ev", "p": p, "bn": bn, "ts": int(bn_to_ts(bn, fork_bn, fork_ts)), "tx": lg["transactionHash"],
              "to": to, "tip_gwei": int(tx.get("maxPriorityFeePerGas") or tx.get("gasPrice") or "0x0", 16) / 1e9,
              # tx не прочитана → unknown, а не open (F6: сбой узла не должен становиться «открытым промахом»)
              "seg": ("unknown" if not tx else "atlas" if (to in eps or sel == config.ATLAS_METACALL_SELECTOR)
                      else "ours" if to in ours else "open"),
              "pair": "?", "debt_usd": None, "prem_usd": None}
        debt_tok = amount = None
        bonus = BONUS.get(p)
        if p == "morpho":
            mk = market.get(lg["topics"][1])
            ev["market"] = lg["topics"][1]
            if mk:
                debt_tok, amount, bonus = mk["loan"], w[0] if w else 0, lif(mk["lltv"])
                ev["pair"] = f'{meta.get(mk["coll"], {}).get("sym")}/{meta.get(mk["loan"], {}).get("sym")}'
                ev["in_perimeter"] = mk["coll"].lower() in wl
                if "0x" + lg["topics"][2][26:] in ours:
                    ev["seg"] = "ours"
        elif p == "aave":
            debt_tok, amount = "0x" + lg["topics"][2][26:], w[0] if w else 0
            ev["pair"] = f'{meta.get("0x" + lg["topics"][1][26:], {}).get("sym")}/{meta.get(debt_tok, {}).get("sym")}'
        elif p == "moonwell":
            debt_tok, amount = und.get(lg["address"].lower()), w[2] if len(w) > 2 else 0
            ct = "0x" + data[64 * 3 + 24: 64 * 4] if len(data) >= 64 * 4 else ""
            cu = und.get(ct) or ("0x4200000000000000000000000000000000000006" if ct else "")
            ev["pair"] = (f'{meta.get(cu, {}).get("sym", "ETH") if ct else "?"}'
                          f'/{meta.get(debt_tok or "", {}).get("sym", "ETH")}')
            if debt_tok is None:            # mWETH/native — underlying() нет
                debt_tok = "0x4200000000000000000000000000000000000006"
        elif p == "comet":
            ev["pair"], ev["debt_usd"] = "comet", (w[1] / 1e8 if len(w) > 1 else 0)
        if debt_tok and amount is not None:
            dt = debt_tok.lower()
            price = px.get(dt)
            dec = meta.get(dt, {}).get("dec", 18)
            if price is not None:
                ev["debt_usd"] = amount / 10 ** dec * price
            else:
                unpriced[meta.get(dt, {}).get("sym", dt)] = unpriced.get(meta.get(dt, {}).get("sym", dt), 0) + 1
        if ev["debt_usd"] is not None and bonus is not None:
            ev["prem_usd"] = ev["debt_usd"] * bonus
        out.write(json.dumps(ev) + "\n")

    # рынки Morpho вне периметра: тип фида оракула + новизна
    outside = [m for m, mk in market.items() if mk["coll"].lower() not in wl]
    new_markets = []
    for m in outside:
        mk = market[m]
        feed = word_addr(rpc(*call(mk["oracle"], "0xf50a4718")))   # BASE_FEED_1()
        agg = word_addr(rpc(*call(feed, "0x245a7bfc"))) if feed and int(feed, 16) else None   # aggregator()
        tv = dsym(rpc(*call(agg or feed, "0x181f5a77"))) if (agg or feed) and int(agg or feed, 16) else None
        is_new = m not in known
        if is_new:
            known[m] = time.strftime("%Y-%m-%d")
            new_markets.append(m)
        out.write(json.dumps({"k": "mkt", "id": m, "pair":
                              f'{meta.get(mk["coll"], {}).get("sym")}/{meta.get(mk["loan"], {}).get("sym")}',
                              "coll": mk["coll"], "loan": mk["loan"], "oracle": mk["oracle"],
                              "lltv": mk["lltv"], "bonus": lif(mk["lltv"]), "feed": feed, "aggregator": agg,
                              "feed_type": tv, "new": is_new, "first_seen": known[m]}) + "\n")
    out.write(json.dumps({"k": "meta", "head": head, "start": start, "days": a.days, "events": len(logs),
                          "head_ts": head_ts, "fork_bn": fork_bn, "fork_ts": fork_ts,
                          "txs": len(txs), "rpc_calls": rpc.n + logs_rpc.n, "rpc_failed": rpc.fail + logs_rpc.fail,
                          "rpc_logs_calls": logs_rpc.n,
                          "unpriced": unpriced, "new_markets": new_markets,
                          "ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}) + "\n")
    out.close()
    try:
        os.makedirs(os.path.dirname(os.path.abspath(a.state)), exist_ok=True)
        json.dump(state, open(a.state, "w"), indent=1)
    except Exception as e:      # noqa: BLE001
        print(f"[MARKET_WATCH] состояние не записано: {e}")
    print(f"[MARKET_WATCH] готово: событий {len(logs)}, рынков Morpho {len(market)} "
          f"(вне периметра {len(outside)}, новых {len(new_markets)}), rpc={rpc.n}")


if __name__ == "__main__":
    main()
