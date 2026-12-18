"""Экраны рынка (17.12): уровни ликвидаций, стресс, ближайшие позиции, фиды, рынки, ликвидации за сутки, соперники,
тренд, проливы, раунд.

Уровни и стресс считает полная книга Morpho наблюдателя той же математикой, что и движок (`MorphoBook.round_targets`:
фиду подставляем новый ответ → все позиции, ставшие ликвидируемыми, с точной премией, с процентами по займу и
оракулами из нескольких фидов). «Наш периметр» — рынки книги движка (с фидом Dual). Премия — по оракулу, до продажи
залога и газа. Ликвидации рынка — аудитор раундов (`audit.sqlite`); время блока — по ритму Base (200 мс)."""
from __future__ import annotations

import asyncio
import time
from bisect import bisect_left
from collections import Counter

from bot import ledger as L
from bot.fmt import Screen, addr, block, esc, go, pct, short, table, tr, tr_day, tx, usd
from protocols.morpho import math as M

STEPS = [0.0025 * i for i in range(1, 21)]          # 0.25% … 5%
ETH_FAM = {"ETH", "WETH", "CBETH", "WSTETH", "WEETH", "RETH", "EZETH", "WRSETH", "RSETH", "SUPEROETHB", "OETH"}
BTC_FAM = {"BTC", "CBBTC", "WBTC", "LBTC", "TBTC", "SOLVBTC", "UNIBTC"}
LST = ETH_FAM - {"ETH", "WETH"}
SCEN = [("ETH −0.5%", [("eth", -0.005)]), ("ETH −1%", [("eth", -0.01)]), ("ETH −2%", [("eth", -0.02)]),
        ("ETH −3%", [("eth", -0.03)]), ("BTC −0.5%", [("btc", -0.005)]), ("BTC −1%", [("btc", -0.01)]),
        ("BTC −2%", [("btc", -0.02)]), ("BTC −3%", [("btc", -0.03)]), ("ETH+BTC −1%", [("eth", -0.01), ("btc", -0.01)]),
        ("ETH+BTC −2%", [("eth", -0.02), ("btc", -0.02)]), ("LST/ETH −0.25%", [("lst", -0.0025)]),
        ("LST/ETH −0.5%", [("lst", -0.005)]), ("LST/ETH −1%", [("lst", -0.01)])]


def _pair(desc: str) -> tuple[str, str]:
    b, _, q = (desc or "").upper().replace(" ", "").partition("/")
    return b, q


def group_feeds(c, grp: str) -> list[str]:
    """Прокси фидов книги в группе: eth / btc — к доллару; lst — к ETH; иначе — по базовому символу."""
    out = []
    for p in c.o.morpho.by_proxy:
        f = c.o.feeds.by_proxy.get(p)
        if f is None or not f.answer:
            continue
        b, q = _pair(f.desc)
        if (grp == "eth" and b in ETH_FAM and q == "USD") or (grp == "btc" and b in BTC_FAM and q == "USD") \
                or (grp == "lst" and b in LST and q in ("ETH", "WETH")) or (grp.upper() == b):
            out.append(p)
    return out


def shift(c, moves: list[tuple[list[str], float]], ts: int | None = None, cache: dict | None = None) -> list[dict]:
    """Цели при сдвиге фидов: [(прокси, доля)] → новые ликвидируемые (без уже ликвидируемых сейчас), с $ и периметром.
    cache — «ликвидируемые сейчас» по набору фидов на один экран (иначе считаются на каждом шаге заново)."""
    o, ts = c.o, ts or int(time.time())
    ans = {p: int(o.feeds.by_proxy[p].answer * (1 + d)) for ps, d in moves for p in ps}
    key = frozenset(ans)
    base = cache.get(key) if cache is not None else None
    if base is None:
        base = {(t["market"], t["borrower"])
                for t in o.morpho.round_targets({p: o.feeds.by_proxy[p].answer for p in ans}, ts)}
        if cache is not None:
            cache[key] = base
    per = c.perimeter()
    out = []
    for t in o.morpho.round_targets(ans, ts):
        if (t["market"], t["borrower"]) in base:
            continue
        m = o.morpho.markets[t["market"]]
        if c.junk(m):
            continue
        u = c.loan_usd(m.loan)
        out.append({**t, "usd": t["bonus"] * u, "debt_usd": t["repaid_assets"] * u, "ours": t["market"] in per})
    return out


def _feed_list(c) -> list[tuple[str, str, float]]:
    """(прокси, описание, долг $ рынков фида) по убыванию долга."""
    o, rows = c.o, []
    for p, mids in o.morpho.by_proxy.items():
        f = o.feeds.by_proxy.get(p)
        if f is None or not f.answer:
            continue
        debt = 0.0
        for mid in mids:
            m = o.morpho.markets.get(mid)
            u = c.loan_usd(m.loan) if m and not c.junk(m) else None
            debt += m.tba * u if m and u else 0.0
        rows.append((p, f.desc or short(p), debt))
    best: dict[str, tuple] = {}
    for p, d, debt in rows:                            # один фид бывает за несколькими прокси — берём крупный
        if d not in best or debt > best[d][2]:
            best[d] = (p, d, debt)
    return sorted(best.values(), key=lambda x: -x[2])


async def levels(c, a: str = "") -> Screen:
    fl = _feed_list(c)
    if not fl:
        return Screen("🗺 книга ещё не готова (нет фидов)")
    w = a.split()
    up = "up" in w or "↑" in w
    key = next((x for x in w if x not in ("up", "↑")), "")
    sel = next((x for x in fl if key and (x[0].startswith(key.lower()) or key.upper() in x[1].upper().replace(" ", ""))),
               fl[0])
    p, desc, _d = sel
    f = c.o.feeds.by_proxy[p]
    rows, prev, cache = [], None, {}
    for d in STEPS:
        await asyncio.sleep(0)                          # шаг ≈ 50 мс на большом фиде — цикл не стоит секунду подряд
        ts = shift(c, [([p], d if up else -d)], cache=cache)
        n, usd_ = len(ts), sum(t["usd"] for t in ts)
        debt = sum(t["debt_usd"] for t in ts)
        ours = sum(t["usd"] for t in ts if t["ours"])
        big = max((t["usd"] for t in ts), default=0.0)
        if prev == n and d != STEPS[-1]:
            continue                                    # шаг ничего не добавил — строку не повторяем
        prev = n
        rows.append([f"{'+' if up else '−'}{d * 100:.2f}%", n, _k(debt), _k(usd_), f"{ours / usd_:.0%}" if usd_ else "–",
                     "🐋" if usd_ and big / usd_ > 0.7 else ""])
    scale = 10 ** f.decimals
    txt = (f"🗺 <b>Уровни: {esc(desc)}</b> {'↑ рост' if up else '↓ падение'}\nответ фида {f.answer / scale:,.6g} "
           f"({esc(f.kind)}), рынков на фиде {len(c.o.morpho.by_proxy.get(p, ()))}\n"
           + table(["сдвиг", "поз", "долг$", "прем$", "наши", ""], rows or [["—", 0, "0", "0", "–", ""]])
           + "\n<i>накопленным итогом от нынешней цены, шаги без новых позиций свёрнуты; наши — доля премии в периметре движка; 🐋 — один заёмщик > 70%</i>"
           + c.footer())
    btn = [go(("• " if x[0] == p else "") + x[1].replace(" ", "")[:14], f"levels {x[0][:10]}{' up' if up else ''}")
           for x in fl[:6]]
    return Screen(txt, btn[:3], btn[3:6], [go("↑ рост" if not up else "↓ падение", f"levels {p[:10]}{'' if up else ' up'}"),
                                           go("⚡ Стресс", "stress"), go("🎯 Ближние", "near")],
                  about="Карта уровней: двигаем ответ одного фида шагом 0.25% до 5% и считаем книгой (как движок), какие "
                        "позиции станут ликвидируемыми, их долг и премию по оракулу ($, до продажи и газа). Уже "
                        "ликвидируемые сейчас не входят. «Наши» — доля премии в рынках движка (фид Dual). Шаги без "
                        "новых позиций свёрнуты. Кнопки — фиды с наибольшим долгом; ↑ — для займов, которые дорожают.")


def _k(x: float) -> str:
    if abs(x) < 0.5:
        return "0"
    if x < 0:
        return "−" + _k(-x)
    return f"{x / 1e6:.1f}M" if x >= 1e6 else (f"{x / 1e3:.1f}k" if x >= 1e3 else f"{x:.0f}")


async def stress(c, a: str = "") -> Screen:
    w = a.replace("−", "-").split()
    scen = SCEN
    if len(w) == 2:
        try:
            d = float(w[1]) / 100
            if not -0.5 < d < 0.5:
                raise ValueError
        except ValueError:
            return Screen("Формат: /stress ETH -1.5 (символ фида и процент; группы eth, btc, lst)")
        scen = [(f"{w[0].upper()} {d * 100:+g}%", [(w[0].lower(), d)])]
    s = c.st() or {}
    lanes = len(c.wallets_m1()) or len(s.get("shadow_lanes_eth") or [])
    rows, cache = [], {}
    for name, mv in scen:
        await asyncio.sleep(0)
        moves = [(group_feeds(c, g), d) for g, d in mv]
        if not any(ps for ps, _d in moves):
            rows.append([name, "нет фида", "", "", ""])
            continue
        ts = shift(c, moves, cache=cache)
        ours = sorted((t["usd"] for t in ts if t["ours"]), reverse=True)
        rows.append([name, len(ts), _k(sum(t["usd"] for t in ts)), _k(sum(ours)), _k(sum(ours[:lanes]))])
    txt = ("⚡ <b>Что будет при сдвиге цены</b>\nновые ликвидируемые позиции и премия, $\n"
           + table(["сценарий", "поз", "прем", "наши", f"{lanes}пол"], rows)
           + f"\n<i>{lanes}пол — верхние {lanes} цели периметра по премии: столько возьмут наши полосы разом</i>" + c.footer())
    return Screen(txt, [go("🔄 все сценарии", "stress"), go("🗺 Уровни", "levels"), go("🎯 Ближние", "near")],
                  about="Сценарии мелким шагом (большие дельты — редкость): сдвигаем фиды группы — ETH и LST к доллару, "
                        "BTC-токены к доллару, LST к ETH — и считаем книгой новые ликвидируемые позиции и премию по "
                        "оракулу. «Наши» — в периметре движка; последняя колонка — ёмкость: сколько премии возьмут наши "
                        "полосы, если каждая возьмёт одну крупнейшую цель. Свой сценарий: /stress cbBTC -1.5.")


def _near_rows(c, max_dist: float = 0.05) -> tuple[list[dict], dict]:
    o, now = c.o, int(time.time())
    per = c.perimeter()
    rows, stuck = [], {"n": 0, "usd": 0.0, "unpriced": 0}
    for m in o.morpho.markets.values():
        if not m.price or not m.order:
            continue
        if c.junk(m):
            stuck["unpriced"] += 1                      # спам или «зомби» (ставка ≥ 100%) — не показываем
            continue
        u = c.loan_usd(m.loan)
        lo = bisect_left(m.order, (int(m.price * (1 - max_dist)), ""))
        for thr, who in m.order[lo:]:
            p = o.morpho.pos.get((m.id, who))
            if p is None or not p.shares:
                continue
            debt = M.borrowed(p.shares, m.tba, m.tbs) * u
            if debt < 1:
                continue
            dist = 1 - thr / m.price
            if dist <= 0:
                stuck["n"] += 1
                stuck["usd"] += debt
                continue
            rows.append({"m": m, "who": who, "dist": dist, "debt": debt, "ours": m.id in per,
                         "acc": (o.morpho.hf(m.id, who, ts=now + 86400) or 2) < 1})
    rows.sort(key=lambda r: r["dist"])
    return rows, stuck


def near(c, a: str = "") -> Screen:
    rows, stuck = _near_rows(c)
    n = int(a) if a.isdigit() else 15
    lines = [f"🎯 <b>Ближе всех к ликвидации</b> (в окне 5% цены оракула: {len(rows)} поз.)"]
    for r in rows[:n]:
        m = r["m"]
        fd = ", ".join(esc(c.o.feeds.by_proxy[p].desc) for p, _e in m.feeds if p in c.o.feeds.by_proxy)[:40]
        lines.append(f"{pct(-r['dist'])} {c.mlink(m.id)} {addr(r['who'], short(r['who']))} долг {usd(r['debt'])}"
                     f" · {'M1' if r['ours'] else 'вне'}" + (f" · {fd}" if fd else "") + (" · ⏳ проценты 24 ч" if r["acc"] else ""))
    acc = [r for r in rows if r["acc"]]
    lines.append(f"\nперейдут границу на одних процентах за 24 ч: {len(acc)} ({usd(sum(r['debt'] for r in acc))} долга)")
    lines.append(f"уже ликвидируемы и висят (мелочь, плохой долг): {stuck['n']} ({usd(stuck['usd'])} долга)")
    lines.append(f"рынков без денег (токен займа без прямой цены или ставка ≥ 100% годовых) — не показаны: {stuck['unpriced']}")
    return Screen("\n".join(lines) + c.footer(), [go("🔄 обновить", "near"), go("30 строк", "near 30"),
                                                  go("🗺 Уровни", "levels")],
                  about="Позиции Morpho, которым до ликвидации осталось меньше 5% цены оракула рынка, по возрастанию "
                        "расстояния: рынок, заёмщик, долг, M1 — рынок в периметре движка (фид Dual), вне — нет; какие "
                        "фиды двигают цену рынка. ⏳ — перейдёт границу на процентах займа за сутки без движения цены "
                        "(такие M1 не берёт: нет раунда). Внизу — уже ликвидируемые, но не взятые. $ — только по "
                        "токенам займа с прямой ценой (оракул Moonwell) и без «зомби»-рынков (ставка ≥ 100% годовых: "
                        "100% загрузка, долг растёт процентами без денег — сотни миллионов на бумаге).")


async def feeds(c, _a: str = "") -> Screen:
    o, now, rows = c.o, time.time(), []
    for p, desc, debt in _feed_list(c)[:14]:
        await asyncio.sleep(0)
        f = o.feeds.by_proxy[p]
        last = (o.auditor.last.get(f.agg) or [None])[-1]
        age = ("—" if last is None else _ago_s(now - o.clock.ts(last.block)))
        cache: dict = {}
        u1 = sum(t["usd"] for t in shift(c, [([p], -0.01)], cache=cache))
        await asyncio.sleep(0)
        u3 = sum(t["usd"] for t in shift(c, [([p], -0.03)], cache=cache))
        rows.append([desc.replace(" ", "")[:12], ("D" if f.kind == "dual" else "o")
                     + ("⏳" if f.pending else ""), age, _k(u1), _k(u3), _k(debt)])
    txt = ("📡 <b>Фиды книги</b>\n" + table(["фид", "вид", "раунд", "−1%$", "−3%$", "долг$"], rows)
           + "\n<i>D — Dual (Atlas, разлок; периметр M1), o — прочие; ⏳ — раунд ждёт разлока; раунд — сколько "
             "назад был последний (с запуска наблюдателя); −1% / −3% — премия, которую откроет такой сдвиг</i>" + c.footer())
    return Screen(txt, [go("🗺 Уровни", "levels"), go("⚡ Стресс", "stress")],
                  about="Фиды Chainlink, на которых стоят рынки книги, по долгу рынков: вид агрегатора, висит ли раунд в "
                        "ожидании разлока Atlas, давность последнего раунда и сколько премии откроет сдвиг на 1% и 3%. "
                        "Близость к следующему раунду (цена пулов против ответа фида) — пуш 🌡 «зона».")


def _ago_s(s: float) -> str:
    s = int(max(0, s))
    return f"{s // 3600}ч{s % 3600 // 60:02d}" if s >= 3600 else f"{s // 60}м"


def markets(c, _a: str = "") -> Screen:
    rows, st = _near_rows(c)
    by: dict[str, dict] = {}
    for r in rows:
        d = by.setdefault(r["m"].id, {"n": 0, "debt": 0.0, "m": r["m"], "ours": r["ours"]})
        d["n"] += 1
        d["debt"] += r["debt"]
    q = set(((c.st() or {}).get("quar") or {}).get("markets", []))
    lines = ["🏪 <b>Рынки Morpho у границы</b> (долг в окне 5%)"]
    for mid, d in sorted(by.items(), key=lambda kv: -kv[1]["debt"])[:15]:
        m, u = d["m"], c.loan_usd(d["m"].loan)
        tot = m.tba * u if u else 0.0
        why = "M1 ✅" if d["ours"] else "вне: нет фида Dual"
        if mid in q:
            why = "🧯 карантин"
        lines.append(f"• {c.mlink(mid)}: {d['n']} поз., {usd(d['debt'])} у границы из {usd(tot)} · {why}")
    per = c.perimeter()
    lines.append(f"\nв книге рынков {len(c.o.morpho.markets)}, в периметре движка {len(per)}; без денег (спам, «зомби» со ставкой "
                 f"≥ 100%) — не показаны: {st['unpriced']}")
    return Screen("\n".join(lines) + c.footer(), [go("🎯 Ближние", "near"), go("📡 Фиды", "feeds")],
                  about="Рынки Morpho по долгу позиций, которым до ликвидации меньше 5% цены: сколько у границы из всего "
                        "займа рынка и почему мы его возьмём или нет — периметр движка M1 (фид Dual), карантин.")


async def _liqs(c, since_s: float) -> list[dict]:
    blk = max(0, c.head() - c.o.clock.blocks(since_s))
    return await c.o.store.query("SELECT * FROM liqs WHERE block >= ? ORDER BY block DESC, tx_idx DESC", (blk,))


def _t(c, b: int) -> float:
    try:
        return c.o.clock.ts(b)
    except ValueError:
        return 0.0


async def market_(c, a: str = "") -> Screen:
    hours = int(a) if a.isdigit() else 24
    xs = await _liqs(c, hours * 3600)
    plans = L.plans_by(c.etail.of("m1_plan"))
    duals = {x.lower() for x in c.dual_aggs()}
    by = Counter(x.get("taker") or "?" for x in xs)
    bonus = sum(x.get("bonus_usd") or 0 for x in xs)
    atl = sum(x.get("bonus_usd") or 0 for x in xs if x.get("atlas"))
    kl = Counter(x.get("klass") or "без класса" for x in xs)
    lines = [f"🧾 <b>Ликвидации рынка за {hours} ч</b> [{c.mode()}]",
             f"всего {len(xs)} на {usd(bonus)} премии: Atlas {by.get('atlas', 0)} ({usd(atl)}), "
             f"другие {by.get('rival', 0)}, мы {by.get('we', 0)}",
             "классы: " + (", ".join(f"{k} {n}" for k, n in kl.most_common()) or "—"),
             f"в книге до ликвидации: {sum(x.get('in_book') or 0 for x in xs)} из {len(xs)}", ""]
    for x in sorted(xs, key=lambda x: -(x.get("bonus_usd") or 0))[:8]:
        r = L.match_one(x, plans, (x.get("agg") or "").lower() in duals, c.cfg.m1.max_blocks, c.cfg.m1.adv_max_blocks)
        lines.append(f"• {tr(_t(c, x['block']), '%d.%m %H:%M')} {c.mlink(x.get('market'))} {usd(x.get('bonus_usd'))} — "
                     f"{_who(x)} {x.get('klass') or ''}{'' if x.get('d_unlock') is None else ' +' + str(x['d_unlock']) + 'бл'} "
                     f"tx {tx(x['tx'])}\n   {_plan_line(c, r)}")
    return Screen("\n".join(lines), [go("24 ч", "market 24"), go("7 дн", "market 168"), go("🏁 Соперники", "rivals")],
                  [go("🌊 Проливы", "pours"), go("📈 Тренд", "trend")],
                  about="Ликвидации Morpho на цепи (аудитор раундов): кто взял (Atlas / другие / мы), классы разбора "
                        "пролива (b0 — в tx разлока, tail — +1..10 блоков, dust — +11..150, cutoff, no_atlas), была ли "
                        "цель в книге. По крупнейшим — наш план M1: стоял ли и была ли ставка выше победителя "
                        "(вне Atlas; в тени — 👻 оценка).")


def _who(x: dict) -> str:
    t = x.get("taker")
    return "✅ мы" if t == "we" else ("Atlas" if t == "atlas" or x.get("atlas") else
                                     addr(x.get("sender") or "", short(x.get("sender"))))


def _plan_line(c, r: dict) -> str:
    g = "👻 " if c.virtual() else ""
    if not r["dual"]:
        return "вне периметра M1 (не фид Dual)"
    pl = r["plan"]
    if pl is None:
        return f"{g}нашего плана не было"
    s = f"{g}план {pl.get('mode')}/{pl.get('klass')} стоял, ставка {pl.get('tip_gwei')} gwei"
    if r["atlas"]:
        return s + " — взял Atlas (аукцион)"
    if r["win_tip"] is None:                            # ревью 18.12: ставки победителя нет в данных — не сравниваем
        return s + ", ставка победителя неизвестна"
    return s + f" против {r['win_tip']:g} у победителя — {'✅ впереди' if r['ahead'] else 'позади'}"


async def rivals(c, a: str = "") -> Screen:
    days = int(a) if a.isdigit() else 7
    xs = await _liqs(c, days * 86400)
    by: dict[str, dict] = {}
    for x in xs:
        k = "Atlas" if x.get("atlas") else (x.get("sender") or "?")
        d = by.setdefault(k, {"n": 0, "usd": 0.0, "tips": [], "d": []})
        d["n"] += 1
        d["usd"] += x.get("bonus_usd") or 0
        if x.get("tip_gwei") is not None and not x.get("atlas"):
            d["tips"].append(x["tip_gwei"])
        if x.get("d_unlock") is not None:
            d["d"].append(x["d_unlock"])
    tot = sum(d["usd"] for d in by.values()) or 1
    lines = [f"🏁 <b>Кто берёт рынок за {days} дн</b>: {len(xs)} ликвидаций, {usd(tot)}"]
    for k, d in sorted(by.items(), key=lambda kv: -kv[1]["usd"])[:10]:
        who = "Atlas (аукцион)" if k == "Atlas" else addr(k, short(k))
        lines.append(f"• {who}: {d['n']} лкв, {usd(d['usd'])} ({d['usd'] / tot:.0%})"
                     + (f", ставка p50 {L.pctl(d['tips'], .5):.0f} gwei" if d["tips"] else "")
                     + (f", от разлока p50 +{L.pctl(d['d'], .5):.0f} бл" if d["d"] else ""))
    return Screen("\n".join(lines), [go("7 дн", "rivals 7"), go("30 дн", "rivals 30"), go("🧾 Рынок", "market")],
                  about="Ликвидаторы по сумме премии за период (аудитор): Atlas платит аукционом в tx разлока, остальные — "
                        "ставкой tx (медиана чаевых), «от разлока» — на каком блоке после разлока Dual они берут. Это "
                        "наша конкуренция вне Atlas: ставка и скорость, которые надо перебить.")


async def trend(c, a: str = "") -> Screen:
    days = int(a) if a.isdigit() else 14
    xs = await _liqs(c, days * 86400)
    duals = {x.lower() for x in c.dual_aggs()}
    by: dict[str, dict] = {}
    for x in xs:
        d = by.setdefault(tr_day(_t(c, x["block"])), {"n": 0, "usd": 0.0, "atl": 0.0, "dual": 0.0, "we": 0})
        b = x.get("bonus_usd") or 0
        d["n"] += 1
        d["usd"] += b
        d["atl"] += b if x.get("atlas") else 0
        d["dual"] += b if (x.get("agg") or "").lower() in duals and not x.get("atlas") else 0
        d["we"] += x.get("taker") == "we"
    rows = [[k[8:] + "." + k[5:7], v["n"], _k(v["usd"]), _k(v["atl"]), _k(v["dual"]), v["we"]]
            for k, v in sorted(by.items(), reverse=True)]
    txt = (f"📈 <b>Рынок ликвидаций по дням</b> ({days} дн, сутки по Турции)\n"
           + table(["дата", "лкв", "прем$", "Atlas", "Dual вне", "мы"], rows or [["—", 0, "0", "0", "0", 0]])
           + "\n<i>Dual вне — премия на фидах Dual, взятая не Atlas: деньги класса M1 (хвост)</i>")
    return Screen(txt, [go("14 дн", "trend 14"), go("30 дн", "trend 30"), go("🌊 Проливы", "pours")],
                  about="Сколько денег в ликвидациях Morpho по суткам: всего, у Atlas, на фидах Dual вне Atlas (это и "
                        "есть рынок M1 за разлоком) и сколько взяли мы. Отвечает на вопрос, стоит ли рынок свеч. "
                        "Данные — аудитор с начала его базы.")


async def pours(c, a: str = "") -> Screen:
    i = int(a) if a.isdigit() else 0
    xs = sorted(await _liqs(c, 30 * 86400), key=lambda x: x["block"])
    groups: list[list[dict]] = []
    for x in xs:
        if groups and _t(c, x["block"]) - _t(c, groups[-1][-1]["block"]) <= 1800:
            groups[-1].append(x)
        else:
            groups.append([x])
    groups = [g for g in groups if sum(x.get("bonus_usd") or 0 for x in g) >= 50 or len(g) >= 3]
    if not groups:
        return Screen("🌊 Проливов за 30 дней не было (порог: от 3 ликвидаций или $50 премии)")
    i = min(i, len(groups) - 1)
    g = groups[-1 - i]
    t0, t1 = _t(c, g[0]["block"]), _t(c, g[-1]["block"])
    bonus = sum(x.get("bonus_usd") or 0 for x in g)
    atl = sum(x.get("bonus_usd") or 0 for x in g if x.get("atlas"))
    lines = [f"🌊 <b>Пролив {tr(t0, '%d.%m %H:%M')}–{tr(t1, '%H:%M')}</b> ({len(groups) - i} из {len(groups)} за 30 дн)",
             f"ликвидаций {len(g)} на {usd(bonus)}: Atlas {usd(atl)}, другие {usd(bonus - atl)}, "
             f"мы {sum(1 for x in g if x.get('taker') == 'we')}",
             f"раундов {len({(x.get('agg'), x.get('round_id')) for x in g})}, блоки {block(g[0]['block'])}…{block(g[-1]['block'])}",
             "", "<b>Крупнейшие</b>"]
    for x in sorted(g, key=lambda x: -(x.get("bonus_usd") or 0))[:6]:
        lines.append(f"• {c.mlink(x.get('market'))} {usd(x.get('bonus_usd'))} — {_who(x)} {x.get('klass') or ''} tx {tx(x['tx'])}")
    nav = [b for b in (i + 1 < len(groups) and go("◀ раньше", f"pours {i + 1}"), i and go("позже ▶", f"pours {i - 1}")) if b]
    return Screen("\n".join(lines), nav, [go("🧾 Рынок", "market"), go("📈 Тренд", "trend")],
                  about="Проливы за 30 дней: ликвидации, между которыми меньше 30 мин, — один пролив (от 3 ликвидаций "
                        "или $50). Сколько было денег, у кого, сколько раундов, крупнейшие ликвидации. ◀ ▶ — листать.")


async def round_(c, a: str = "") -> Screen:
    st = c.o.store
    a = a.strip()
    if not a or a == "last":
        r = await st.query("SELECT r.* FROM rounds r JOIN liqs l ON l.agg = r.agg AND l.round_id = r.round_id "
                           "ORDER BY l.block DESC LIMIT 1")
    else:
        agg, _, rid = a.partition(":")
        r = await st.query("SELECT * FROM rounds WHERE agg LIKE ? AND round_id = ? ORDER BY block DESC LIMIT 1",
                           (agg.lower() + "%", int(rid or 0)))
    if not r:
        return Screen("🔎 раунд не найден: /round last или /round 0xагрегатор:номер")
    r = r[0]
    xs = await st.query("SELECT * FROM liqs WHERE agg = ? AND round_id = ? ORDER BY block, tx_idx", (r["agg"], r["round_id"]))
    lines = [f"🔎 <b>Раунд {esc(r['feed'] or short(r['agg']))} R{r['round_id']}</b> ({esc(r['kind'])})",
             f"transmit: блок {block(r['block'])} tx {tx(r['tx'])}"
             + (f"\nразлок: блок {block(r['unlock_block'])} (+{r['unlock_block'] - r['block']}) tx {tx(r['unlock_tx'])}"
                if r["unlock_block"] else "\nразлока не было (или не увидели)"),
             f"модель: целей {r['n_targets']}, премия {usd(r['prize_usd'])}", f"на цепи: ликвидаций {len(xs)}"]
    for x in xs[:12]:
        lines.append(f"• {c.mlink(x.get('market'))} {usd(x.get('bonus_usd'))} — {_who(x)} +{x.get('d_blocks') or 0} бл, "
                     f"idx {x.get('tx_idx')}, tip {'?' if x.get('tip_gwei') is None else format(x['tip_gwei'], '.1f')} gwei, tx {tx(x['tx'])}"
                     + ("" if x.get("in_book") else " ⚠️ нет в книге"))
    return Screen("\n".join(lines), [go("🌊 Проливы", "pours"), go("🧾 Рынок", "market")],
                  about="Один раунд фида: transmit (новый ответ), разлок Dual (Atlas), сколько целей видела наша модель и "
                        "что было на цепи — кто взял, через сколько блоков, на каком месте блока и с какой ставкой.")

