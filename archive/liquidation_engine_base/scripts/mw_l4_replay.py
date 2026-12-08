#!/usr/bin/env python3
"""L4 MW-L (13.10.2026) — реплей событий двух классов ядра через код L2–L3 (MW0 §5.0, строка L4).

Вход — события R3 (`mw_r3_race.json.gz`, Δ0: ликвидация в блоке перехода), классы:
  • «цена сменилась: OCR2 в обёртке» — путь раунда OCR2 (`moonwell_worker._arm_round`);
  • «цена не менялась (проценты / действия заёмщика)» — реактивный путь (`moonwell_worker._reactive`).

На каждое событие (блок N победителя, заёмщик — из LiquidateBorrow квитанции):
  OCR2:   transmit T агрегатора рынка заёмщика (AnswerUpdated в [N−20, N]); книга и фиды на T−1 (последний запечатанный
          блок, когда transmit приходит во флешблоке T) → N* по формуле воркера, ожидающая цена → `_candidates` с
          рынками раунда → выбран ли заёмщик, пара и размер против победителя, совпал ли N* с N.
  реакт.: книга на N−2 и N−1; shortfall как в воркере (`shot.shortfall_at`, ts = ts головы) и с проекцией на ts(N):
          «код успевает» — переход виден на тике N−1 (tx ляжет в N); «нужна проекция» — переход только при ts(N);
          «не предсказуем» — shortfall появляется только от действий внутри N.
Маршрут свопа (`plan`) не проверяется — состояние пулов на архивном блоке; пара против MOONWELL_EXCLUDED_LOAN — да.

    python scripts/mw_l4_replay.py <mw_r3_race.json.gz> [@DIR@] [--only OCR2|REACT] [--limit N]

Только чтение; узлы бесплатные (архив eth_call: mainnet.base.org / drpc / blastapi; логи — Tenderly).
"""
import gzip
import json
import os
import sys
import threading
import time
import types
import urllib.request
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# moonwell_worker импортирует core.kill_switch → db; стенду нужен только KILL_EVENT.
_ks = types.ModuleType("core.kill_switch")
_ks.KILL_EVENT = threading.Event()
sys.modules.setdefault("core.kill_switch", _ks)

import config  # noqa: E402
from analysis.moonwell_hf import usd  # noqa: E402
from services.moonwell_book import MoonwellBook  # noqa: E402
from services.moonwell_feeds import ANSWER_UPDATED_TOPIC, MoonwellFeeds, decode_answer_updated, n_star  # noqa: E402
from workers import moonwell_shot as shot  # noqa: E402
from workers import moonwell_worker as mw  # noqa: E402

CALL_NODES = ["https://mainnet.base.org", "https://base.drpc.org", "https://base-mainnet.public.blastapi.io"]
LOG_NODES = ["https://gateway.tenderly.co/public/base", "https://base.gateway.tenderly.co"]
CLS_OCR2 = "цена сменилась: OCR2 в обёртке"
CLS_REACT = "цена не менялась (проценты / действия заёмщика)"


def _rpc(urls, method, params, tries=9):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last = None
    for k in range(tries):
        url = urls[k % len(urls)]
        try:
            req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
            d = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if d.get("result") is not None:
                return d["result"]
            last = str(d.get("error"))[:160]
        except Exception as e:  # noqa: BLE001
            last = str(e)[:160]
        time.sleep(min(10, 0.7 * (k + 1)))
    raise RuntimeError(f"{method}: {last}")


def fast_caller(urls, gap=0.03):
    """eth_call на архивном блоке; реверт контракта (композит без priceFeed() и т. п.) — сразу ошибка, без повторов:
    `rpc_caller` стенда L2 повторяет любую ошибку 9 раз с паузами (≈ 20 с на реверт)."""
    st = {"i": 0, "last": 0.0}
    lock = threading.Lock()

    def call(to, data, block):
        tag = hex(block) if isinstance(block, int) else block
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                           "params": [{"to": to, "data": "0x" + data.hex()}, tag]}).encode()
        last = None
        for k in range(len(urls) * 3):
            url = urls[(st["i"] + k) % len(urls)]
            with lock:
                wait = st["last"] + gap - time.time()
                st["last"] = max(time.time(), st["last"] + gap)
            if wait > 0:
                time.sleep(wait)
            try:
                req = urllib.request.Request(url, body, {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
                d = json.loads(urllib.request.urlopen(req, timeout=20).read())
                if d.get("result") is not None:
                    st["i"] = (st["i"] + k) % len(urls)
                    return bytes.fromhex(d["result"][2:])
                err = d.get("error") or {}
                msg = str(err.get("message", err)).lower()
                if "revert" in msg or "execution" in msg or err.get("code") == 3:
                    raise ValueError(f"revert: {msg[:80]}")
                last = msg[:160]
            except ValueError:
                raise
            except Exception as e:  # noqa: BLE001
                last = str(e)[:160]
            time.sleep(min(8, 0.5 * (k + 1)))
        raise RuntimeError(f"eth_call {to}: {last}")
    return call


def liq_of(ev):
    """LiquidateBorrow события R3 (по logIndex) из квитанции."""
    rc = _rpc(CALL_NODES, "eth_getTransactionReceipt", [ev["tx"]])
    rows = [lg for lg in rc["logs"] if lg["topics"] and lg["topics"][0].lower() == shot.LIQUIDATE_BORROW_TOPIC]
    pick = [lg for lg in rows if int(lg["logIndex"], 16) == ev.get("log_index")] or rows
    if not pick:
        return None
    lb = shot.parse_liquidate_borrow(pick[0])
    lb["tx_index"] = int(rc["transactionIndex"], 16)
    return lb


def book_at(call, block, borrower):
    book = MoonwellBook(call, log=lambda x: None)
    book.load_markets(block)
    book.tick(block)
    book.add([borrower])
    book.refresh([borrower], block)
    return book


def size_vs(pair, lb, markets):
    """Наш repay (квота контракта, close factor) против repay победителя, в USD и долях."""
    if pair is None:
        return {"ours_usd": 0.0, "theirs_usd": 0.0, "ratio": None, "same_pair": False}
    ml = markets.get(lb["m_loan"])
    theirs = usd(lb["repay"], ml.price) if ml else 0.0
    same = pair["m_loan"] == lb["m_loan"] and pair["m_coll"] == lb["m_coll"].lower()
    return {"ours_usd": round(pair["repay_usd"], 2), "theirs_usd": round(theirs, 2),
            "ratio": round(pair["repay_usd"] / theirs, 3) if theirs else None, "same_pair": same,
            "pair": f"{pair['loan_sym']}/{pair['coll_sym']}", "gross_usd": round(pair["gross_usd"], 2)}


def replay_ocr2(call, ev, lb):
    N, borrower = lb["block"], lb["borrower"]
    logs = _rpc(LOG_NODES, "eth_getLogs", [{"fromBlock": hex(N - 20), "toBlock": hex(N),
                                            "topics": [ANSWER_UPDATED_TOPIC]}])
    # фиды на N−1: какие агрегаторы у рынков заёмщика
    b1 = book_at(call, N - 1, borrower)
    acc = b1.accounts.get(borrower)
    if acc is None:
        return {"verdict": "нет снимка заёмщика"}
    feeds = MoonwellFeeds(call, log=lambda x: None)
    feeds.resolve(b1.markets, b1.feeds, block=N - 1)
    mine = set(acc.assets_in)
    trans = []
    for lg in logs:
        e = decode_answer_updated(lg)
        if e is None:
            continue
        fis = [fi for fi in feeds.markets_of(e[0]) if fi.m in mine]
        if fis:
            trans.append((e, fis))
    if not trans:
        return {"verdict": "transmit не найден (рынок не OCR2 ✓ у заёмщика)", "assets": len(mine)}
    out = []
    for (agg, answer, rid, upd, T), fis in trans:
        book = book_at(call, T - 1, borrower)
        fd = MoonwellFeeds(call, log=lambda x: None)
        fd.resolve(book.markets, book.feeds, block=T - 1)
        fis_t = fd.markets_of(agg)
        if not fis_t:
            out.append({"T": T, "verdict": "агрегатор не OCR2 ✓ на T−1"})
            continue
        delay = max(x.delay for x in fis_t)
        head, head_ts = book.markets_block, book.markets_ts
        target = n_star(upd, delay, head_ts - 2 * head)
        prices = fd.pending_prices(agg, answer)
        ts_target = upd + delay
        a = book.accounts[borrower]
        app = shot.shortfall_at(a, book.markets, ts=ts_target)
        pend = shot.shortfall_at(a, book.markets, ts=ts_target, prices=prices)
        cands = mw._candidates(book, ts=ts_target, prices=prices, round_markets={fi.m for fi in fis_t})
        c = next((x for x in cands if x["borrower"] == borrower), None)
        if c is not None:
            v = "✅ кандидат"
        elif app > 0:
            v = "висел до раунда (shortfall на применённой цене)"
        elif pend <= 0:
            v = "ожидающая цена не даёт shortfall"
        else:
            v = "пары нет (исключённый долг / нулевой размер)"
        out.append({"T": T, "agg": agg[:10], "sym": ",".join(fi.symbol for fi in fis_t), "n_star": target,
                    "n_star_ok": target == N, "lead_blocks": N - T, "verdict": v,
                    "size": size_vs(c["pair"] if c else None, lb, book.markets)})
    best = next((o for o in out if o["verdict"].startswith("✅")), out[-1])
    return {**best, "transmits": len(out)}


def replay_react(call, ev, lb):
    N, borrower = lb["block"], lb["borrower"]
    b2 = book_at(call, N - 2, borrower)
    b1 = book_at(call, N - 1, borrower)
    a2, a1 = b2.accounts.get(borrower), b1.accounts.get(borrower)
    if a1 is None or a2 is None:
        return {"verdict": "нет снимка заёмщика"}
    ts1 = b1.markets_ts
    sf_prev = shot.shortfall_at(a2, b2.markets, ts=b2.markets_ts)      # тик N−2 (как воркер)
    sf_head = shot.shortfall_at(a1, b1.markets, ts=ts1)                # тик N−1 (как воркер)
    sf_next = shot.shortfall_at(a1, b1.markets, ts=ts1 + 2)            # проекция на ts(N)
    if sf_prev <= 0 < sf_head:
        v = "✅ код успевает (переход на тике N−1)"
    elif sf_prev > 0 and sf_head > 0:
        v = "висел уже на N−2 (не переход)"
    elif sf_head <= 0 < sf_next:
        v = "нужна проекция на ts(N)"
    else:
        v = "не предсказуем из запечатанных (действие в N)"
    pair = mw._candidates(b1, ts=ts1 + 2, only={borrower})
    c = pair[0] if pair else None
    return {"verdict": v, "sf": [sf_prev > 0, sf_head > 0, sf_next > 0],
            "size": size_vs(c["pair"] if c else None, lb, b1.markets)}


def main():
    path = sys.argv[1]
    out_dir = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else None
    only = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else None
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None
    evs = json.load(gzip.open(path))
    sel = [e for e in evs if (e["cls"] == CLS_OCR2 and only in (None, "OCR2"))
           or (e["cls"] == CLS_REACT and only in (None, "REACT"))]
    sel.sort(key=lambda e: e["block"])
    if limit:
        sel = sel[:limit]
    call = fast_caller(CALL_NODES)
    print(f"L4 реплей MW-L — событий {len(sel)} (OCR2 {sum(e['cls'] == CLS_OCR2 for e in sel)}, "
          f"реактивных {sum(e['cls'] == CLS_REACT for e in sel)}); EXCLUDED_LOAN={sorted(config.MOONWELL_EXCLUDED_LOAN)}",
          flush=True)
    rows, t0 = [], time.time()
    for i, ev in enumerate(sel, 1):
        kind = "OCR2" if ev["cls"] == CLS_OCR2 else "REACT"
        try:
            lb = liq_of(ev)
            if lb is None:
                r = {"verdict": "нет LiquidateBorrow в квитанции"}
            else:
                r = replay_ocr2(call, ev, lb) if kind == "OCR2" else replay_react(call, ev, lb)
                r["tx_index"] = lb["tx_index"]
        except Exception as e:  # noqa: BLE001
            r = {"verdict": f"ошибка: {type(e).__name__}: {str(e)[:100]}"}
        r.update(kind=kind, block=ev["block"], pp=round(ev["pp"], 2), winner=ev["liquidator"][:10],
                 pair_r3=f"{ev['debt']}/{ev['coll']}", tx=ev["tx"])
        rows.append(r)
        s = r.get("size") or {}
        print(f"[{i}/{len(sel)}] {kind:5} N={ev['block']} ${ev['pp']:>8,.0f} {r['pair_r3']:<14} "
              f"{r['verdict']}" + (f" N*ok={r.get('n_star_ok')} T=N−{r.get('lead_blocks')}" if kind == "OCR2" else "")
              + (f" | наш {s.get('pair')} ${s.get('ours_usd')} vs их ${s.get('theirs_usd')} ×{s.get('ratio')}"
                 if s.get("ours_usd") else ""), flush=True)
    print(f"\nвремя {time.time() - t0:.0f} с\n")
    for kind in ("OCR2", "REACT"):
        rs = [r for r in rows if r["kind"] == kind]
        if not rs:
            continue
        print(f"── {kind}: {len(rs)} соб, премия ${sum(r['pp'] for r in rs):,.0f}")
        by = Counter(r["verdict"].split(":")[0] if r["verdict"].startswith("ошибка") else r["verdict"] for r in rs)
        for v, n in by.most_common():
            pp = sum(r["pp"] for r in rs if r["verdict"] == v or (v == "ошибка" and r["verdict"].startswith("ошибка")))
            print(f"   {v:<52} {n:>3}  ${pp:>8,.0f}")
        ok = [r for r in rs if r["verdict"].startswith("✅")]
        if kind == "OCR2" and ok:
            print(f"   N* совпал с блоком победителя: {sum(bool(r.get('n_star_ok')) for r in ok)} из {len(ok)}; "
                  f"transmit T = N − {dict(Counter(r.get('lead_blocks') for r in ok))}")
        sz = [r["size"] for r in ok if r.get("size", {}).get("ours_usd")]
        if sz:
            same = sum(s["same_pair"] for s in sz)
            rat = sorted(s["ratio"] for s in sz if s["ratio"])
            print(f"   размер: та же пара {same} из {len(sz)}; наш repay / их p10/p50/p90 "
                  f"{rat[len(rat) // 10]}/{rat[len(rat) // 2]}/{rat[min(len(rat) - 1, len(rat) * 9 // 10)]}")
        print()
    if out_dir:
        with open(os.path.join(out_dir, "mw_l4_replay.json"), "w") as f:
            json.dump(rows, f, ensure_ascii=False, indent=1)
        print(f"строки → {out_dir}/mw_l4_replay.json")


if __name__ == "__main__":
    main()
