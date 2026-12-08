#!/usr/bin/env python3
"""BR20-1 (13.10.2026): где деньги не-Atlas — разбор промахов le-base за 30 дней по ТРИГГЕРУ и ОТСТАВАНИЮ победителя.

Вопрос: после BR19 сигнал (разлок Atlas во флешблоке, transmit не-SVR фида) у нас вовремя, но путь до отправки
~1.7 с (BR17). Сколько не-Atlas премии берётся ПОЗЖЕ первого флешблока после триггера (её достаёт заранее
подписанный выстрел, ~0.1–0.3 с) и сколько позже ~1.5 с (её достаёт и нынешний путь)?

Вход: br20_missed.json — выгрузка missed_liquidations (is_atlas=0, 30 дн) с le-base. Для каждой ADDRESSABLE-строки:
  • Liquidate в блоке ликвидации (Tenderly getLogs) → индекс tx, рынок, ликвидатор;
  • оракул рынка → фиды (BASE/QUOTE_FEED_1/2) → агрегаторы; price() оракула на блоках B-3..B → блок смены цены Tb;
  • триггер в Tb по агрегаторам рынка: SecondaryRoundIdUpdated (разлок Atlas) → `atlas_unlock`;
    AnswerUpdated (transmit, цена в том же блоке — не-SVR или cutoff≈0) → `transmit`; смены без события → `svr_cutoff`
    (цена применена по таймеру в N*); смены цены в B-2..B нет → `no_price_change` (проценты / поздний подбор);
  • отставание: tx-индексы (в том же блоке), оценка мс = доля блока × 2000; где есть запись флешблоков
    (mw_fb.jsonl, 12–13.10) — точный флешблок и мс по времени прихода кадров.
Только чтение, бесплатные узлы (mw_common). Запуск: Hetzner ~/research/ms/mw, через run_probe.sh.
    python br20_nonatlas_triggers.py br20_missed.json mw_fb.jsonl @DIR@
"""
import collections
import json
import os
import sys

from mw_common import S, T, call, chain, get_logs, mc, LOG_NODES  # noqa: E402

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
EV_LIQ = T("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
EV_ANS = T("AnswerUpdated(int256,uint256,uint256)")
EV_UNL = T("SecondaryRoundIdUpdated(uint32)")
ZERO = "0x" + "0" * 40
FEED_FNS = ["BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()"]

IN, FB, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
c = chain()


def addr_of(bs):
    return ("0x" + bs[-20:].hex()) if bs is not None and len(bs) >= 32 else None


def u256(bs):
    return int.from_bytes(bs[:32], "big") if bs is not None and len(bs) >= 32 else None


# ── запись флешблоков (12–13.10) ─────────────────────────────────────────────
fbrec = {}
if os.path.exists(FB):
    for line in open(FB):
        try:
            r = json.loads(line)
            fbrec[r["b"]] = r["fb"]
        except Exception:                                  # noqa: BLE001
            pass


# Медианный профиль флешблоков: доля tx блока, накопленная к концу флешблока k (по записи). Номер флешблока
# по истории не восстановить, а доля блока по tx врёт (fb1 несёт ~270–300 tx бэклога; 13.10 cbXRP: 3 tx = 349 мс).
_prof = collections.defaultdict(list)
for _fbs in fbrec.values():
    _tot = _fbs[-1][1] if _fbs else 0
    if _tot > 50:
        for _k, _cum, _t, _h in _fbs:
            _prof[_k].append(_cum / _tot)
PROFILE = [(k, sorted(v)[len(v) // 2]) for k, v in sorted(_prof.items())]


def fb_est(idx, total):
    """Оценка номера флешблока tx по медианному профилю (без записи)."""
    f = idx / max(1, total)
    for k, frac in PROFILE:
        if f < frac:
            return k
    return PROFILE[-1][0] if PROFILE else 0


def fb_of(b, idx):
    """(номер флешблока, время прихода кадра мс) для tx с индексом idx в блоке b, или None."""
    fbs = fbrec.get(b)
    if not fbs:
        return None
    for k, cum, t_ms, _h in fbs:
        if idx < cum:
            return k, t_ms
    return None


# ── входные строки ───────────────────────────────────────────────────────────
rows = [r for r in json.load(open(IN)) if r["fr"] == "ADDRESSABLE"]
blocks = sorted({int(r["b"]) for r in rows})
print(f"строк ADDRESSABLE {len(rows)}, блоков {len(blocks)}, премия ${sum(r['prem'] or 0 for r in rows):,.0f}",
      file=sys.stderr, flush=True)

market_cache = {}      # (market_id) → {"oracle":…, "aggs": set(lower)}
txcount_cache = {}


def txcount(b):
    if b not in txcount_cache:
        txcount_cache[b] = int(c.rpc("eth_getBlockTransactionCountByNumber", [hex(b)], tries=6, timeout=20), 16)
    return txcount_cache[b]


def market_info(mid, b):
    if mid in market_cache:
        return market_cache[mid]
    r = call(c, MORPHO, S("idToMarketParams(bytes32)") + mid[2:], b)
    oracle = "0x" + r[2 + 64 * 2 + 24: 2 + 64 * 3]
    feeds = mc(c, [(oracle, S(f)) for f in FEED_FNS], b)
    feeds = [a for a in (addr_of(x) for x in feeds) if a and a != ZERO]
    aggs = set(f.lower() for f in feeds)
    if feeds:
        for f, a in zip(feeds, mc(c, [(f, S("aggregator()")) for f in feeds], b)):
            a = addr_of(a)
            if a and a != ZERO:
                aggs.add(a.lower())
    market_cache[mid] = {"oracle": oracle, "aggs": aggs, "feeds": feeds}
    return market_cache[mid]


out_rows = []
for n, B in enumerate(blocks):
    logs = get_logs({"fromBlock": hex(B - 3), "toBlock": hex(B), "topics": [[EV_LIQ, EV_ANS, EV_UNL]]},
                    LOG_NODES[n % len(LOG_NODES)])
    liqs = [l for l in logs if int(l["blockNumber"], 16) == B and l["topics"][0] == EV_LIQ
            and l["address"].lower() == MORPHO.lower()]
    by_borrower = {}
    for l in liqs:
        by_borrower.setdefault("0x" + l["topics"][3][-40:], l)
    feed_ev = [l for l in logs if l["topics"][0] in (EV_ANS, EV_UNL)]
    mrows = [r for r in rows if int(r["b"]) == B]
    # смена цены по оракулам рынков этого блока
    mids = {}
    for r in mrows:
        l = by_borrower.get(r["borrower"].lower())
        if l:
            mids[l["topics"][1]] = None
    price_at = {}
    for mid in mids:
        mi = market_info(mid, B)
        for bb in range(B - 3, B + 1):
            price_at[(mid, bb)] = u256(mc(c, [(mi["oracle"], S("price()"))], bb)[0])
    for r in mrows:
        l = by_borrower.get(r["borrower"].lower())
        rec = dict(r, idx=None, mid=None, cls="no_log", trig_blk=None, trig_idx=None, gap_tx=None,
                   est_ms=None, fb_trig=None, fb_win=None, fb_ms=None, rank=None)
        if not l:
            out_rows.append(rec)
            continue
        mid, idx = l["topics"][1], int(l["transactionIndex"], 16)
        mi = market_cache[mid]
        rec.update(idx=idx, mid=mid[:12], caller="0x" + l["topics"][2][-40:])
        tb = None
        for bb in range(B, B - 3, -1):                    # последний блок смены цены в [B-2, B]
            p1, p0 = price_at.get((mid, bb)), price_at.get((mid, bb - 1))
            if p1 is not None and p0 is not None and p1 != p0:
                tb = bb
                break
        if tb is None:
            rec["cls"] = "no_price_change"
            out_rows.append(rec)
            continue
        evs = [e for e in feed_ev if int(e["blockNumber"], 16) == tb and e["address"].lower() in mi["aggs"]
               and (tb < B or int(e["transactionIndex"], 16) < idx)]
        unl = [e for e in evs if e["topics"][0] == EV_UNL]
        ans = [e for e in evs if e["topics"][0] == EV_ANS]
        if unl:
            cls, tidx = "atlas_unlock", int(unl[-1]["transactionIndex"], 16)
        elif ans:
            cls, tidx = "transmit", int(ans[-1]["transactionIndex"], 16)
        else:
            cls, tidx = "svr_cutoff", 0
        gap_tx = (idx - tidx) if tb == B else (txcount(tb) - tidx + idx)
        # флешблоков между триггером и победителем: точно (запись) или по профилю; ~200 мс на флешблок
        ft, fw = fb_of(tb, tidx), fb_of(B, idx)
        if ft and fw:
            rec.update(fb_trig=ft[0], fb_win=fw[0], fb_ms=fw[1] - ft[1])
            dfb = (B - tb) * 10 + fw[0] - ft[0]
        else:
            dfb = (B - tb) * 10 + fb_est(idx, txcount(B)) - fb_est(tidx, txcount(tb))
        rec.update(cls=cls, trig_blk=tb, trig_idx=tidx, gap_tx=gap_tx, dfb=dfb, est_ms=dfb * 200,
                   exact=bool(ft and fw))
        out_rows.append(rec)
    if n % 10 == 0:
        print(f"[{n + 1}/{len(blocks)}] блок {B}", file=sys.stderr, flush=True)

# ранг транзакции победителя внутри события (блок триггера, рынок): 1 = первая не-Atlas tx после триггера
ev = collections.defaultdict(set)
for r in out_rows:
    if r["trig_blk"] is not None:
        ev[(r["trig_blk"], r["mid"], int(r["b"]))].add(r["idx"])
for r in out_rows:
    if r["trig_blk"] is not None:
        txs = sorted({i for (tb, m, b), s in ev.items() if tb == r["trig_blk"] and m == r["mid"] for i in s})
        r["rank"] = txs.index(r["idx"]) + 1 if r["idx"] in txs else None

with open(os.path.join(OUT, "rows.jsonl"), "w") as fh:
    for r in out_rows:
        fh.write(json.dumps(r) + "\n")


# ── отчёт ────────────────────────────────────────────────────────────────────
def prem(rs):
    return sum(r["prem"] or 0 for r in rs)


print(f"BR20-1 — не-Atlas ADDRESSABLE за 30 дн: {len(out_rows)} ликвидаций, ${prem(out_rows):,.0f} (оценка движка)\n")
print("1. По триггеру:")
for cls in ("atlas_unlock", "transmit", "svr_cutoff", "no_price_change", "no_log"):
    rs = [r for r in out_rows if r["cls"] == cls]
    if rs:
        days = collections.Counter(r["ts"][:10] for r in rs).most_common(4)
        print(f"   {cls:16s} n={len(rs):4d}  ${prem(rs):>9,.0f}  дни {days}")

BUCKETS = [(-99, 1, "0 — тот же флешблок (только предсказание)"),
           (1, 2, "1 флешблок (~0.2–0.4 с: заранее подписанный выстрел)"),
           (2, 8, "2–7 флешблоков (0.4–1.5 с)"),
           (8, 10 ** 6, "≥ 8 флешблоков (> 1.5 с: достаёт и нынешний путь)")]
print(f"\n2. Отставание победителя от триггера во флешблоках (точно по записи или по медианному профилю "
      f"{len(fbrec)} блоков):")
for cls in ("atlas_unlock", "transmit", "svr_cutoff"):
    rs = [r for r in out_rows if r["cls"] == cls and r.get("dfb") is not None]
    if not rs:
        continue
    print(f"   {cls}:")
    for lo, hi, name in BUCKETS:
        b = [r for r in rs if lo <= r["dfb"] < hi]
        if b:
            print(f"      {name:52s} n={len(b):4d}  ${prem(b):>9,.0f}  (точно: {sum(r['exact'] for r in b)})")

print("\n3. Ранг tx победителя в событии (1 = первая не-Atlas tx после триггера):")
for cls in ("atlas_unlock", "transmit", "svr_cutoff"):
    rs = [r for r in out_rows if r["cls"] == cls and r["rank"]]
    if rs:
        cnt = collections.defaultdict(list)
        for r in rs:
            cnt[min(r["rank"], 4)].append(r)
        print(f"   {cls}: " + ", ".join(f"{'≥4' if k == 4 else k}: n={len(v)} ${prem(v):,.0f}"
                                         for k, v in sorted(cnt.items())))

fbr = [r for r in out_rows if r["fb_ms"] is not None]
print(f"\n4. Точные флешблоки (запись 12–13.10): {len(fbr)} строк")
for r in fbr:
    print(f"   {r['ts'][:16]} {r['c']}/{r['d']} {r['cls']} fb {r['fb_trig']}→{r['fb_win']} "
          f"{r['fb_ms']} мс, gap {r['gap_tx']} tx, ${r['prem'] or 0:,.0f} by {r['comp'][:10]}")

print("\n5. Крупнейшие (по премии):")
for r in sorted(out_rows, key=lambda r: -(r["prem"] or 0))[:15]:
    print(f"   {r['ts'][:16]} {r['c']}/{r['d']} ${r['prem'] or 0:>8,.0f} {r['cls']:15s} gap {r['gap_tx']} tx "
          f"Δfb {r.get('dfb')} rank {r['rank']} by {r['comp'][:10]}")
