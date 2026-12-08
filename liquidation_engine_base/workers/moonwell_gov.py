"""MW-GOV (17.10.2026): сторож очереди governance Moonwell — без выстрелов.

Пропуск 17.10 18:20 (блок 52735935): бот исполнил TemporalGovernor.executeProposal (5× _setCollateralFactor) и в той же
tx ликвидировал. Пробник истории (scripts/mw_gov_probe.py, 349 сут): такой класс ≈ $8/мес, а смена фидов 15.02
(setFeed×14) — ≈ $185k ликвидаций на +1…+28 блоков. Предложение видно в очереди за proposalDelay (24 ч) — это и пушим.

  • QueuedTransaction (TemporalGovernor) — из того же курсора логов Moonwell (адрес + 2 topic0 в фильтре, без новых
    getLogs): вызовы, новые CF, новые фиды → копия рынков с новыми CF/ценами → позиции, которые уйдут в shortfall,
    премия (и сколько закрывается флешем — кэш рынка залога). Пуш при постановке и напоминание за REMIND_SEC до ETA.
  • ExecutedTransaction — помечает tx/блок исполнения: ликвидация в той же tx / том же блоке получает честную причину
    «разлок governance» вместо «не кандидат» (moonwell_tg._why); после setFeed — пометка «+k бл. после setFeed».
    Через FOLLOW_BLOCKS — итог: сколько ликвидаций и кем.
RPC: только чтение новых фидов (latestRoundData/decimals) и proposalDelay — единицы вызовов на предложение.
Очередь переживает рестарт (JSON рядом со снимком курсора).
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter, deque
from dataclasses import replace

from eth_abi import decode
from eth_utils import keccak

import config
from analysis.moonwell_hf import EXP, liquidation_quote, liquidity, usd
from services.moonwell_book import COMPTROLLER, ORACLE

GOVERNOR = "0x8b621804a7637b781e2bbd58e256a591f2df7d51"       # TemporalGovernor (admin Comptroller)
EV_QUEUE = "0x" + keccak(text="QueuedTransaction(address,address[],uint256[],bytes[])").hex()
EV_EXEC = "0x" + keccak(text="ExecutedTransaction(address,uint256,bytes)").hex()
_SIGS = ("_setCollateralFactor(address,uint256)", "setFeed(string,address)", "_setReserveFactor(uint256)",
         "_setInterestRateModel(address)", "_setMarketBorrowCaps(address[],uint256[])",
         "_setMarketSupplyCaps(address[],uint256[])", "_setLiquidationIncentive(uint256)", "_setCloseFactor(uint256)",
         "_supportMarket(address)", "_setPriceOracle(address)", "_setBorrowPaused(address,bool)",
         "_setMintPaused(address,bool)", "_setSeizePaused(bool)", "_setProtocolSeizeShare(uint256)",
         "setUnderlyingPrice(address,uint256)", "_setRewardDistributor(address)",
         "upgradeAndCall(address,address,bytes)", "whitelistMarket(address,bool)", "setLiquidatorFeeBps(uint16)")
FN = {keccak(text=s)[:4].hex(): s.split("(")[0] for s in _SIGS}
S_LATEST = keccak(text="latestRoundData()")[:4]
S_DEC = keccak(text="decimals()")[:4]
S_DELAY = keccak(text="proposalDelay()")[:4]
_DEFAULT_DELAY = 86400
_PRICE_ALERT_PCT = 5.0

_lock = threading.Lock()
_pending: dict = {}            # key → предложение в очереди (до исполнения)
_exec_tx: dict = {}            # tx → {"block", "idx", "fns"} — исполнения последних блоков
_exec_follow: deque = deque(maxlen=32)   # исполнения, ждущие итога через FOLLOW_BLOCKS
_delay = [0]
_loaded = [False]
_armed: set = set()            # MW-GOV-SHADOW: ключи с таймером «would fire» (в памяти; после рестарта — заново)
_fire_armed: set = set()       # MW-GOV-FIRE: ключи с таймером подготовки боевого выстрела


def on() -> bool:
    return bool(getattr(config, "MOONWELL_GOV_WATCH", True))


def extend_filter(flt: dict) -> dict:
    """Фильтр курсора + TemporalGovernor и его 2 события (адреса и topic0 — ИЛИ; чужих совпадений нет)."""
    if not on():
        return flt
    addrs = list(flt.get("address") or [])
    topics = [list((flt.get("topics") or [[]])[0])] + list((flt.get("topics") or [[]])[1:])
    return {**flt, "address": addrs + [GOVERNOR], "topics": [topics[0] + [EV_QUEUE, EV_EXEC]] + topics[1:]}


def _t0(log: dict) -> str:
    t = (log.get("topics") or [""])[0]
    return (t if isinstance(t, str) else "0x" + bytes(t).hex()).lower()


def _hex(x) -> str:
    return x if isinstance(x, str) else "0x" + bytes(x).hex()


def _int(x) -> int:
    return int(x, 16) if isinstance(x, str) else int(x or 0)


def _data(log: dict) -> bytes:
    d = log.get("data") or "0x"
    return bytes.fromhex(d[2:]) if isinstance(d, str) else bytes(d)


def is_gov_log(log: dict) -> bool:
    return str(log.get("address") or "").lower() == GOVERNOR and _t0(log) in (EV_QUEUE, EV_EXEC)


# ── декод ────────────────────────────────────────────────────────────────────

def decode_calls(targets, datas) -> list[dict]:
    out = []
    for t, d in zip(targets, datas):
        d = bytes(d)
        c = {"target": str(t).lower(), "fn": FN.get(d[:4].hex(), "0x" + d[:4].hex())}
        try:
            if c["fn"] == "_setCollateralFactor":
                m, cf = decode(["address", "uint256"], d[4:])
                c.update(m=m.lower(), cf=int(cf))
            elif c["fn"] == "setFeed":
                sym, feed = decode(["string", "address"], d[4:])
                c.update(symbol=sym, feed=feed.lower())
        except Exception:                             # noqa: BLE001 — неразобранный вызов остаётся в списке по имени
            pass
        out.append(c)
    return out


def fn_summary(calls: list[dict]) -> str:
    return ", ".join(f"{fn}×{n}" if n > 1 else fn for fn, n in Counter(c["fn"] for c in calls).most_common())


# ── оценка ───────────────────────────────────────────────────────────────────

def _feed_value(call, feed: str):
    """answer·10^(18−dec) (как ChainlinkOracle.getChainlinkPrice) или None."""
    try:
        r = call(feed, S_LATEST, "latest")
        dec = int.from_bytes(call(feed, S_DEC, "latest")[-32:], "big")
        ans = int.from_bytes(r[32:64], "big", signed=True)
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV] feed {feed[:10]}: {type(exc).__name__}: {str(exc)[:80]}")
        return None
    return ans * 10 ** (18 - dec) if ans > 0 and dec <= 18 else None


def new_prices(book, calls: list[dict], call) -> tuple[dict, list[str]]:
    """setFeed → цена рынка по новому фиду. Отношение к текущему фиду рынка (book.feeds) — масштаб оракула
    (decimals underlying) тот же; без текущего фида — формула ChainlinkOracle. Возвращает (m → price, строки)."""
    markets = getattr(book, "markets", {}) or {}
    feeds = getattr(book, "feeds", {}) or {}
    out, lines, moved, same = {}, [], [], 0
    for c in calls:
        if c["fn"] != "setFeed" or "feed" not in c:
            continue
        ms = [m for m, mk in markets.items() if (mk.symbol or "") == c["symbol"]]
        if not ms:
            lines.append(f"{c['symbol']}: рынка нет")
            continue
        new = _feed_value(call, c["feed"])
        for m in ms:
            mk = markets[m]
            old_feed = (feeds.get(m) or "").lower()
            if new is None:
                lines.append(f"{c['symbol']}: новый фид не прочитан")
                continue
            if old_feed == c["feed"]:
                continue                               # тот же фид — цена не меняется
            old = _feed_value(call, old_feed) if old_feed else None
            p = mk.price * new // old if old else new * 10 ** (18 - mk.decimals)
            out[m] = p
            d = (p / mk.price - 1) * 100 if mk.price else 0.0
            moved.append((abs(d), f"{'⚠️ ' if abs(d) >= _PRICE_ALERT_PCT else ''}{c['symbol']}: цена {d:+.2f}%"))
            same += abs(d) < 0.05
    # 15.02.2026: из 14 setFeed один (cbETH) дал −99.95% — он и есть событие; нулевые сворачиваем
    lines += [t for d, t in sorted(moved, reverse=True) if d >= 0.05]
    if same:
        lines.append(f"фид сменён без изменения цены: {same}")
    return out, lines


def assess(book, calls: list[dict], prices: dict) -> dict:
    """Книга с новыми CF и ценами: кто перейдёт shortfall 0 → > 0 и сколько стоит. Премия — liquidation_quote по
    крупнейшей паре (как контракт V1); «флешем» — с учётом кэша рынка залога, «всего» — без лимита кэша."""
    with book._lock:
        markets = dict(book.markets)
        accounts = dict(book.accounts)
        cf_close, li = int(book.close_factor or 0), int(book.liquidation_incentive or 0)
    new_mk = dict(markets)
    cf_lines = []
    for c in calls:
        if c["fn"] == "_setCollateralFactor" and c.get("target") == COMPTROLLER and c.get("m") in markets:
            mk = markets[c["m"]]
            new_mk[c["m"]] = replace(new_mk[c["m"]], cf=c["cf"])
            cf_lines.append(f"CF {mk.symbol or c['m'][:10]} {mk.cf / EXP:.2f}→{c['cf'] / EXP:.2f}")
    victims = []
    for a, acc in accounts.items():
        if not acc.borrow or not any(m in new_mk and new_mk[m] is not markets.get(m) or m in prices
                                     for m in acc.assets_in):
            continue
        try:
            if liquidity(acc, markets)[1] > 0:
                continue                               # уже в shortfall — не разлок governance
            sf = liquidity(acc, new_mk, prices=prices)[1]
        except (KeyError, ValueError):
            continue
        if sf <= 0:
            continue
        px = {m: prices.get(m, new_mk[m].price) for m in acc.assets_in if m in new_mk}
        ml = max(acc.borrow, key=lambda m: acc.borrow[m] * px.get(m, 0), default=None)
        mc = max(acc.m_balance, key=lambda m: acc.m_balance[m] * new_mk[m].exchange_rate * px.get(m, 0)
                 if m in new_mk else 0, default=None)
        if ml not in new_mk or mc not in new_mk:
            continue
        lo, co = new_mk[ml], new_mk[mc]
        kw = dict(close_factor=cf_close, liquidation_incentive=li, prices=px)
        q = liquidation_quote(acc, lo, co, **kw)
        q_all = liquidation_quote(acc, lo, replace(co, cash=10 ** 40), **kw)
        prem = lambda x: max(0.0, usd(x["redeem"], px[mc]) - usd(x["repay"], px[ml]))  # noqa: E731
        victims.append({"a": a, "sf_usd": sf / 1e18, "pair": f"{co.symbol}/{lo.symbol}", "ml": ml, "mc": mc,
                        "px_l": px[ml], "px_c": px[mc],
                        "debt_usd": sum(usd(b, px.get(m, 0)) for m, b in acc.borrow.items()),
                        "prem": prem(q_all), "prem_flash": prem(q)})
    victims.sort(key=lambda v: -v["prem"])
    return {"cf_lines": cf_lines, "victims": victims, "prem": sum(v["prem"] for v in victims),
            "prem_flash": sum(v["prem_flash"] for v in victims)}


# ── очередь ──────────────────────────────────────────────────────────────────

def _path() -> str:
    p = getattr(config, "MOONWELL_GOV_PENDING_PATH", "") or ""
    if p:
        return p
    base = getattr(config, "MOONWELL_STATE_PATH", "") or ""
    return os.path.join(os.path.dirname(base), "mw_gov_pending.json") if base else ""


def _save() -> None:
    path = _path()
    if not path:
        return
    try:
        with _lock:
            d = json.dumps(list(_pending.values()))
        with open(path + ".tmp", "w") as f:
            f.write(d)
        os.replace(path + ".tmp", path)
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV] save: {type(exc).__name__}: {str(exc)[:80]}")


def _load() -> None:
    if _loaded[0]:
        return
    _loaded[0] = True
    path = _path()
    if not path or not os.path.exists(path):
        return
    try:
        with open(path) as f:
            rows = json.load(f)
        with _lock:
            for p in rows:
                _pending.setdefault(p["key"], p)
        print(f"[MW_GOV] pending loaded: {len(rows)}")
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV] load: {type(exc).__name__}: {str(exc)[:80]}")


def _proposal_delay(call) -> int:
    if not _delay[0]:
        try:
            _delay[0] = int.from_bytes(call(GOVERNOR, S_DELAY, "latest")[-32:], "big") or _DEFAULT_DELAY
        except Exception:                             # noqa: BLE001
            return _DEFAULT_DELAY                     # не кэшируем — прочитаем в следующий раз
    return _delay[0]


def _call_key(target: str, data_hex: str) -> str:
    return target.lower() + ":" + data_hex.lower()


def _text(p: dict, a: dict, price_lines: list[str], *, head: str) -> str:
    eta = time.strftime("%d.%m %H:%M UTC", time.gmtime(p["eta"]))
    left = p["eta"] - time.time()
    lines = [f"{head}: {p['summary']}",
             f"ETA {eta} ({'через ' + f'{left / 3600:.1f} ч' if left > 0 else 'уже можно исполнить'}), "
             f"поставлено в блоке {p['block']}"]
    ch = price_lines + a["cf_lines"]
    if ch:
        lines.append("; ".join(ch[:8]) + (f" (+{len(ch) - 8})" if len(ch) > 8 else ""))
    v = a["victims"]
    if v:
        lines.append(f"Позиций под угрозой: {len(v)}, премия ≈ ${a['prem']:,.0f} (флешем ≈ ${a['prem_flash']:,.0f})")
        lines += [f"• <code>{x['a'][:6]}…{x['a'][-4:]}</code> {x['pair']} долг ${x['debt_usd']:,.0f}, "
                  f"премия ≈ ${x['prem']:,.0f}" + ("" if x["prem_flash"] >= x["prem"] * 0.99 else
                                                   f" (флешем ${x['prem_flash']:,.0f})") for x in v[:5]]
    else:
        lines.append("Позиций под угрозой по книге: 0")
    return "\n".join(lines)


def _shadow(p: dict, victims: list[dict]):
    """MW-GOV-SHADOW: вердикт V2 через eth_call; сбой — строка в журнал, не мешает пушу."""
    from workers import moonwell_gov_shadow as shadow
    had = bool(p.get("vaa"))
    try:
        r = shadow.run(p, victims)
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV_SHADOW] {p['key'][:12]}: {type(exc).__name__}: {str(exc)[:160]}")
        return None
    if p.get("vaa") and not had:
        _save()
    return r


def _evaluate_and_push(book, p: dict, head: str) -> None:
    calls = p["calls"]
    prices, price_lines = new_prices(book, calls, book._call)
    a = assess(book, calls, prices)
    text = _text(p, a, price_lines, head=head)
    from workers import moonwell_gov_shadow as shadow
    if shadow.enabled():
        sl = shadow.line(_shadow(p, a["victims"]))
        text += ("\n" + sl) if sl else ""
    if a["victims"]:                                  # GBL: какая полоса возьмётся (без займа)
        try:
            from workers import moonwell_gov_fire as gfire
            rl = gfire.readiness_line()
        except Exception as exc:                      # noqa: BLE001 — пуш важнее строки
            rl = f"Полоса: проверка не удалась ({type(exc).__name__})"
        text += ("\n" + rl) if rl else ""
    print(f"[MW_GOV] {head}: {text.replace(chr(10), ' | ')}")
    if bool(getattr(config, "MOONWELL_TG", False)):
        from tg import notifier
        notifier.notify_mw_gov(text)


def _shadow_fire(book, p: dict) -> None:
    """MW-GOV-SHADOW «выстрел» в ETA − LEAD: книга сейчас → жертвы → вердикт V2 на блоке ETA. Без tx."""
    t0 = time.time()
    prices, _ = new_prices(book, p["calls"], book._call)
    a = assess(book, p["calls"], prices)
    r = _shadow(p, a["victims"])
    if r is None:
        return
    r["t_send"] = round(t0 - r["ts"], 1)
    r["sim_ms"] = int((time.time() - t0) * 1000)
    with _lock:
        p["shadow"] = r
    _save()
    print(f"[MW_GOV_SHADOW] would fire N_eta={r['n']} executed={r['executed']} ok={len(r['ok'])}/{r['total']} "
          f"prem≈${r['prem']:,.0f} t_send={r['t_send']:+.1f}s sim={r['sim_ms']}ms why={r['why']} "
          f"tx={p['key'][:12]}")


def _tg(text: str) -> None:
    if bool(getattr(config, "MOONWELL_TG", False)):
        from tg import notifier
        notifier.notify_mw_gov(text)


def _borrow_prep(book, p: dict) -> None:
    """GBL (20.11): за BORROW_LEAD_SEC до ETA — занять свободную полосу под выстрел (только если есть жертвы);
    возврат — таймером после ETA + хвост + HOLD (и сразу, если выстрела не будет)."""
    from workers import moonwell_gov_fire as gfire
    prices, _ = new_prices(book, p["calls"], book._call)
    a = assess(book, p["calls"], prices)
    tag = f"tx={p['key'][:12]}"
    if not a["victims"]:
        print(f"[MW_GOV_FIRE] borrow skip {tag}: позиций под угрозой 0 — полосу не занимаем")
        return
    ts_eta = int(p["eta"])
    acct, notes = gfire.borrow_lane(p, ts_eta)
    if acct is None:
        _tg(f"🔴 Governance {tag}: свободной полосы нет за {int(p['eta'] - time.time())} с до ETA — "
            f"повтор в PREP\n" + "\n".join(notes[:6]))
        return
    _save()
    hold = gfire._hold_until(ts_eta) - time.time()
    t = threading.Timer(max(1.0, hold), _safe, args=(gfire.release_lane, p, "после ETA"))
    t.daemon = True
    t.name = "mw_gov_release"
    t.start()
    _tg(f"🏛 Governance {tag}: полоса <code>{acct.address[:10]}</code> занята под выстрел "
        f"(жертв {len(a['victims'])}), вернётся через {hold:.0f} с")


def _fire_prep(book, p: dict) -> None:
    """MW-GOV-FIRE: книга сейчас → жертвы → подпись executeAndLiquidate к блоку ETA (workers/moonwell_gov_fire)."""
    from workers import moonwell_gov_fire as gfire
    prices, _ = new_prices(book, p["calls"], book._call)
    a = assess(book, p["calls"], prices)
    e = gfire.fire(book, p, a["victims"], prices)
    if e is None:
        gfire.release_lane(p, "выстрела нет")
    if e is not None:
        with _lock:
            p["fire"] = {"tx": e["tx_hash"], "shots": len(e["shots"]), "est": e["plan"]["est_usd"],
                         "tip_gwei": e["tip_wei"] / 1e9, "op": e["operator"].address}
            t = e.get("tail")
            if t:
                p["fire"]["tail"] = {"tx": t["tx_hash"], "shots": len(t["shots"]), "est": t["plan"]["est_usd"],
                                     "tip_gwei": t["tip_wei"] / 1e9}
        _save()


def _arm_fire(book, now: float) -> None:
    """Таймер подготовки боевого выстрела на ETA − PREP (подпись держит nonce полосы — не раньше)."""
    from workers import moonwell_gov_fire as gfire
    if not gfire.enabled():
        return
    prep = float(getattr(config, "MOONWELL_GOV_FIRE_PREP_SEC", 10.0))
    remind = float(getattr(config, "MOONWELL_GOV_REMIND_SEC", 1800))
    with _lock:
        due = [p for k, p in _pending.items() if k not in _fire_armed and not p.get("fire")
               and 0 < p["eta"] - now <= remind]
        _fire_armed.update(p["key"] for p in due)
    lead = float(getattr(config, "MOONWELL_GOV_BORROW_LEAD_SEC", 45))
    for p in due:
        if gfire.borrow_enabled() and p["eta"] - now > prep + 1:             # GBL: займ полосы до PREP
            tb = threading.Timer(max(0.0, p["eta"] - lead - now), _safe, args=(_borrow_prep, book, p))
            tb.daemon = True
            tb.name = "mw_gov_borrow"
            tb.start()
        t = threading.Timer(max(0.0, p["eta"] - prep - now), _safe, args=(_fire_prep, book, p))
        t.daemon = True
        t.name = "mw_gov_fire"
        t.start()
        print(f"[MW_GOV_FIRE] armed tx={p['key'][:12]} prep in {p['eta'] - prep - now:.0f}s"
              + (f" borrow in {max(0.0, p['eta'] - lead - now):.0f}s" if gfire.borrow_enabled() else ""))


def _arm(book, now: float) -> None:
    """Таймер «would fire» на ETA − LEAD для предложений в пределах REMIND (тик сторожа — 15 с, мало для точности)."""
    from workers import moonwell_gov_shadow as shadow
    _arm_fire(book, now)
    if not shadow.enabled():
        return
    remind = float(getattr(config, "MOONWELL_GOV_REMIND_SEC", 1800))
    lead = float(getattr(config, "MOONWELL_GOV_SHADOW_LEAD_SEC", 2.0))
    with _lock:
        due = [p for k, p in _pending.items() if k not in _armed and not p.get("shadow")
               and -60 < p["eta"] - now <= remind]
        _armed.update(p["key"] for p in due)
    for p in due:
        t = threading.Timer(max(0.0, p["eta"] - lead - now), _safe, args=(_shadow_fire, book, p))
        t.daemon = True
        t.name = "mw_gov_shadow"
        t.start()
        print(f"[MW_GOV_SHADOW] armed tx={p['key'][:12]} in {p['eta'] - lead - now:.0f}s")


def _safe(fn, *a) -> None:
    try:
        fn(*a)
    except Exception as exc:                          # noqa: BLE001
        print(f"[MW_GOV] {getattr(fn, '__name__', fn)} error: {type(exc).__name__}: {str(exc)[:160]}")


def _blocks_span_sec(block: int, head: int) -> int:
    """Секунды между block.timestamp блока `block` и головы `head` (до Denim 2·Δn, после — по 200 мс)."""
    from services import base_time as _bt
    if head <= block:
        return 0
    return int(_bt.ts(head) - _bt.ts(block))


def on_log(book, log: dict, *, head: int, head_ts: int) -> None:
    """Лог TemporalGovernor из курсора. Порядок логов в tx сохраняется: ExecutedTransaction приходит раньше
    LiquidateBorrow той же tx — к моменту moonwell_tg._why причина уже известна."""
    _load()
    block = _int(log.get("blockNumber"))
    tx = _hex(log.get("transactionHash") or "").lower()
    if _t0(log) == EV_QUEUE:
        _r, targets, _values, datas = decode(["address", "address[]", "uint256[]", "bytes[]"], _data(log))
        calls = decode_calls(targets, datas)
        # DN (04.11): время блока очереди — разница по base_time (после Denim шаг 200 мс; было 2·Δn —
        # ETA на 1.8 с раньше за каждый блок отставания курсора → выстрел пути 8 до исполнения)
        ts = head_ts - _blocks_span_sec(block, head) if head_ts else int(time.time())
        p = {"key": tx, "block": block, "ts": ts, "eta": ts + _proposal_delay(book._call), "calls": calls,
             "call_keys": [_call_key(str(t), "0x" + bytes(d).hex()) for t, d in zip(targets, datas)],
             "summary": fn_summary(calls), "reminded": False}
        with _lock:
            new = tx not in _pending
            _pending[tx] = p
        print(f"[MW_GOV] queued block={block} tx={tx[:12]} {p['summary']} eta={p['eta']}")
        if new:
            _save()
            if p["eta"] > time.time() - 3600:          # догон старого исполненного предложения — без пуша
                threading.Thread(target=_safe, args=(_evaluate_and_push, book, p, "🏛 В очереди governance"),
                                 daemon=True, name="mw_gov_eval").start()
        return
    target, _v, data = decode(["address", "uint256", "bytes"], _data(log))
    data = bytes(data)
    fn = FN.get(data[:4].hex(), "0x" + data[:4].hex())
    k = _call_key(str(target), "0x" + data.hex())
    with _lock:
        e = _exec_tx.get(tx)
        if e is None:
            e = _exec_tx[tx] = {"tx": tx, "block": block, "idx": _int(log.get("transactionIndex")), "fns": [],
                                "head": head, "summarized": False}
            _exec_follow.append(e)
            if len(_exec_tx) > 64:
                for old in sorted(_exec_tx.values(), key=lambda x: x["block"])[:len(_exec_tx) - 64]:
                    _exec_tx.pop(old["tx"], None)
        e["fns"].append(fn)
        done = [key for key, p in _pending.items() if k in p.get("call_keys", ())]
        for key in done:
            q = _pending.pop(key, {})
            if q.get("shadow"):
                e["shadow"] = q["shadow"]
            if q.get("fire"):
                e["fire"] = q["fire"]
    if done:
        _save()
    print(f"[MW_GOV] executed block={block}#{e['idx']} tx={tx[:12]} {fn}")


def reason(x: dict) -> tuple[str, str] | None:
    """Ликвидация (parse_liquidate_borrow) рядом с исполнением governance → (вид, текст). Вид: «tx» / «block» —
    причина вместо «не кандидат»; «after» — пометка к любой причине (setFeed на прошлых блоках)."""
    tx = str(x.get("tx") or x.get("tx_hash") or "").lower()
    with _lock:
        rows = list(_exec_tx.values())
    for e in rows:
        s = fn_summary([{"fn": f} for f in e["fns"]])
        if tx and e["tx"] == tx:
            return "tx", f"разлок governance: исполнение в той же tx ({s})"
        if e["block"] == x["block"] and x.get("tx_index", 0) > e["idx"]:
            return "block", f"разлок governance: исполнение в tx #{e['idx']} этого блока ({s})"
    from services import base_time as _bt
    follow = _bt.scale_blocks(int(getattr(config, "MOONWELL_GOV_FOLLOW_BLOCKS", 30)), x["block"])  # DN: 60 с и после Denim
    after = [e for e in rows if "setFeed" in e["fns"] and 0 < x["block"] - e["block"] <= follow]
    if after:
        e = max(after, key=lambda r: r["block"])
        return "after", f"+{x['block'] - e['block']} бл. после governance setFeed"
    return None


def tick(book, last_log_block: int, liquidations) -> None:
    """Из сторожа MW-TG: напоминание за REMIND_SEC до ETA; итог исполнения через FOLLOW_BLOCKS."""
    if not on():
        return
    _load()
    now = time.time()
    remind = float(getattr(config, "MOONWELL_GOV_REMIND_SEC", 1800))
    with _lock:
        due = [p for p in _pending.values() if not p.get("reminded") and 0 < p["eta"] - now <= remind]
        for p in due:
            p["reminded"] = True
    for p in due:
        _save()
        _evaluate_and_push(book, p, "⏰ Скоро исполнение governance")
    _arm(book, now)
    from services import base_time as _bt
    _follow = int(getattr(config, "MOONWELL_GOV_FOLLOW_BLOCKS", 30))                 # DN: в 2-с блоках
    with _lock:
        ready = [e for e in _exec_follow
                 if not e["summarized"] and last_log_block >= e["block"] + _bt.scale_blocks(_follow, e["block"])]
        for e in ready:
            e["summarized"] = True
    for e in ready:
        follow = _bt.scale_blocks(_follow, e["block"])
        if e["head"] - e["block"] > _bt.scale_blocks(int(getattr(config, "MOONWELL_TG_MISSED_MAX_AGE_BLOCKS", 150)),
                                                     e["block"]):
            continue                                   # догон логов после рестарта — без итога
        liqs = [x for x in liquidations(6.0) if e["block"] <= x["block"] <= e["block"] + follow]
        same = [x for x in liqs if str(x.get("tx") or "").lower() == e["tx"]]
        ours = [x for x in liqs if x.get("ours")]
        by = Counter(x["liquidator"] for x in liqs if not x.get("ours"))
        text = (f"✅ Исполнено governance: {fn_summary([{'fn': f} for f in e['fns']])}\n"
                f"Блок {e['block']} (#{e['idx']}), tx <code>{e['tx'][:12]}…</code>\n"
                f"Ликвидаций за +{follow} бл.: {len(liqs)} (премия ≈ ${sum(x['premium_usd'] for x in liqs):,.0f}), "
                f"в той же tx: {len(same)}, наших: {len(ours)}"
                + ("\nВзяли: " + ", ".join(f"{a[:6]}…{a[-4:]}×{n}" for a, n in by.most_common(4)) if by else ""))
        if e.get("shadow"):
            from workers import moonwell_gov_shadow as shadow
            text += "\n" + shadow.verdict(e["shadow"], e, liqs)
        if e.get("fire"):
            f = e["fire"]
            text += (f"\nБ: наш tx <code>{f['tx'][:12]}…</code> пачка {f['shots']} (оценка ${f['est']:,.0f}, "
                     f"tip {f['tip_gwei']:.3f} gwei)"
                     + (f" + хвост <code>{f['tail']['tx'][:12]}…</code> пачка {f['tail']['shots']} "
                        f"(${f['tail']['est']:,.0f}, tip {f['tail']['tip_gwei']:.3f} gwei)" if f.get("tail") else "")
                     + f" — взяли наших: {len(ours)}")
        print(f"[MW_GOV] executed summary: {text.replace(chr(10), ' | ')}")
        if bool(getattr(config, "MOONWELL_TG", False)):
            from tg import notifier
            notifier.notify_mw_gov(text)


def pending() -> list[dict]:
    with _lock:
        return sorted(_pending.values(), key=lambda p: p["eta"])
