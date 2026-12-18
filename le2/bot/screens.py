"""Экраны бота le2 (17.12): контекст и главные экраны — статус, деньги по дням, кошельки, M1, что стоит, выстрелы,
карантин, готовность к бою, контракт, ссылки, пауза / рестарт / тишина, справка.

Бот живёт в наблюдателе (`engines/observer.py`, единственный читатель getUpdates): свои книги, фиды и аудитор — напрямую,
движок Morpho — по его снимку data/morpho/state.json (`bot.state`) и журналу data/morpho/journal (`bot.ledger.Tail`).
Режим в шапке — по движку: 👻 тень (LE2_MODE=shadow или нет кошельков m1 — планы только в журнал) или 🔴 бой.
Время — Турция. В каждом экране внизу — свёрнутое пояснение: что показывает и откуда цифры."""
from __future__ import annotations

import calendar
import json
import os
import threading
import time
from pathlib import Path

from eth_utils import keccak

from bot import ledger as L
from bot import state as S
from bot.fmt import (Html, Money, Screen, addr, ago, block, esc, eth, go, market, short, table, tr, tr_day, trace,
                     tx, usd)
from chain import rpc
from chain.gas import need_balance

WETH = "0x4200000000000000000000000000000000000006"
ZOMBIE_APR = 1.0          # ставка ≥ 100% годовых — рынок без денег (экраны рынка его не считают)
POUR_QUIET_S = 600.0      # рестарт из TG — только если раундов с целями не было столько секунд
KEYS = [[("📊 Статус", "status"), ("📅 По дням", "profit"), ("👛 Кошельки", "wallets")],
        [("🗺 Уровни", "levels"), ("🎯 Ближние", "near"), ("🧾 Рынок", "market")],
        [("🤖 M1", "m1"), ("📡 RPC", "rpc"), ("☰ Ещё", "help")]]
MENU = ("status", "profit", "money", "wallets", "levels", "stress", "near", "market", "m1", "rpc", "feeds", "now",
        "shots", "pause", "resume", "restart", "help")
ANNOUNCE = frozenset({"pause", "resume", "mute"})


class Ctx:
    """Всё, что нужно экранам: наблюдатель, снимок и журнал движка, свой журнал, курсы."""

    def __init__(self, o):
        self.o, self.cfg = o, o.cfg
        d = o.cfg.data_dir
        self.state_path, self.restart_flag = d / "morpho" / "state.json", d / "morpho" / "RESTART"
        self.etail = L.Tail(d / "morpho" / "journal", ckpt=d / "bot_tail_engine.json")
        self.otail = L.Tail(d / "journal", ckpt=d / "bot_tail_observer.json")
        self.rates = L.Rates(d / "eth_usd.json")
        self.settings_path = d / "bot.json"
        self._st: tuple[float, dict | None] = (0.0, None)
        self._direct: tuple[float, set] = (0.0, set())

    # ── общее ──────────────────────────────────────────────────────────────────────────────────────
    def st(self) -> dict | None:
        if time.time() - self._st[0] > 1.0:
            self._st = (time.time(), S.read(self.state_path))
        return self._st[1]

    def st_age(self) -> float | None:
        s = self.st()
        return time.time() - s["t"] if s else None

    def virtual(self) -> bool:
        s = self.st()
        return True if s is None else (s["mode"] != "live" or s["virtual"])

    def mode(self) -> str:
        s, age = self.st(), self.st_age()
        if s is None:
            return "⚠️ движок: состояния нет"
        tag = "👻 тень" if self.virtual() else "🔴 бой"
        return tag + (f" (⚠️ движок молчит {ago(s['t'])})" if age and age > S.STALE_S else "")

    def px(self) -> float | None:
        """USD за 1 ETH — Chainlink у наблюдателя (оценка аудитора), иначе по пулам движка."""
        p = self.o.auditor.usd(WETH)
        return p * 1e18 if p else (self.st() or {}).get("eth_usd")

    def money(self, unit: str = "eth") -> Money:
        return Money(unit, self.px())

    def head(self) -> int:
        h = self.o.feed.head
        return h.n if h else 0

    def pair(self, mid: str) -> str:
        m = self.o.morpho.markets.get(mid) or next((x for k, x in self.o.morpho.markets.items() if k.startswith(mid)), None)
        if m is None:
            s = (self.st() or {}).get("markets", {}).get(mid)
            return f"{s['pair']} {s['lltv'] * 100:.0f}%" if s else short(mid)
        return f"{m.coll_sym}/{m.loan_sym} {m.lltv / 1e16:.0f}%"

    def mlink(self, mid: str | None) -> str:
        if not mid:
            return "?"
        full = next((k for k in self.o.morpho.markets if k.startswith(mid)), mid)
        return market(full, self.pair(full))

    def junk(self, m) -> bool:
        """Рынок не для оценки денег: токен займа без прямой цены или «зомби» — ставка ≥ ZOMBIE_APR (100% загрузка,
        долг растёт процентами без денег: стенд 17.12 — COPS/USDC, sUSDX/cbBTC по $0.2–2 млрд при 800% годовых)."""
        return self.loan_usd(m.loan) is None or m.rate * 31_536_000 / 1e18 >= ZOMBIE_APR

    def loan_usd(self, token: str) -> float | None:
        """$ за сырую единицу — только для токенов с прямой ценой (оракул Moonwell). Цена, выведенная аудитором из
        оракула чужого рынка Morpho, у спам-рынков (поддельный «USDC», sUSDX) даёт долги в сотни миллионов."""
        if time.time() - self._direct[0] > 1.0:       # множество — раз в секунду, не на каждую цель
            self._direct = (time.time(), {mk.underlying for mk in self.o.moonwell.markets.values()
                                          if mk.underlying and mk.price})
        return self.o.auditor.usd(token) if token in self._direct[1] else None

    def usd_of(self, token: str, raw: int) -> float | None:
        p = self.o.auditor.usd(token)
        return raw * p if p is not None else None

    def dual_aggs(self) -> set[str]:
        return {f.agg for f in self.o.feeds.by_proxy.values() if f.kind == "dual" and f.agg}

    def perimeter(self) -> set[str]:
        return set((self.st() or {}).get("markets", {}))

    def footer(self) -> str:
        b = self.o.book_ok_at
        return f"\n<i>книга: блок {self.o.morpho.block:,}, обновлена {ago(b) + ' назад' if b else '—'} · {tr()}</i>".replace(",", " ")

    def deployed(self) -> str:
        try:
            h, t = (self.cfg.root / ".DEPLOYED_FROM").read_text().split()[:2]
            return f"{h} от {tr(calendar.timegm(time.strptime(t, '%Y-%m-%dT%H:%M:%SZ')), '%d.%m %H:%M')}"
        except (OSError, ValueError):
            return "—"

    def owner(self) -> str:
        """owner Lite V3 — только когда контракт есть (в тени без контракта движок держит виртуального owner)."""
        s = self.st() or {}
        return s.get("owner") or "" if self.cfg.m1.lite else ""

    def settings(self) -> dict:
        try:
            return json.loads(self.settings_path.read_text())
        except (OSError, ValueError):
            return {}

    def save_settings(self, d: dict) -> None:
        tmp = self.settings_path.with_name("bot.json.tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, self.settings_path)

    def pour_now(self) -> str:
        """Идёт ли пролив: раунд с целями за POUR_QUIET_S или (бой) стоящие tx движка. «» — тихо."""
        h = self.head()
        recent = [r for r in self.o.auditor.rounds.values()            # пыльные цели раундов — не пролив
                  if h - r.block < self.o.clock.blocks(POUR_QUIET_S) and self.prize(r) >= self.cfg.tg.zone_min_usd]
        if recent:
            r = max(recent, key=lambda x: x.block)
            return (f"раунд с целями {ago(self.o.clock.ts(r.block))} назад ({r.feed}, целей {len(r.targets)}, "
                    f"премия {usd(self.prize(r))})")
        lane = (self.st() or {}).get("lane") or []
        if lane:
            return f"у движка стоят {len(lane)} tx"
        return ""

    def prize(self, r) -> float:
        """Премия раунда по модели аудитора без спам- и «зомби»-рынков (у них долг на бумаге в сотни миллионов)."""
        mk = self.o.morpho.markets
        return sum(v for (proto, mid, _w), v in r.targets.items()
                   if proto != "morpho" or (mid in mk and not self.junk(mk[mid])))

    def wallets_m1(self) -> list[dict]:
        s = self.st() or {}
        return [w for w in s.get("fleet", []) if w.get("role") == s.get("m1_role", "m1")]

    def problems(self) -> list[str]:
        o, s, age, out = self.o, self.st(), self.st_age(), []
        if s is None:
            out.append("🔴 движок Morpho не пишет состояние — не запущен? (journalctl -u le2-morpho)")
        elif age > S.STALE_S:
            out.append(f"🔴 движок молчит {ago(s['t'])} — завис или стоит на посеве (journalctl -u le2-morpho)")
        if p := o.control.paused():
            out.append(f"⏸ пауза: {esc(p)} — новых постановок нет; снять — /resume")
        h = o.feed.head
        if h is None or time.time() - h.t_recv > 10:
            out.append("🔴 головы не приходят дольше 10 с — /rpc")
        if s and h and s.get("head") and h.n - s["head"] > 25:
            out.append(f"⚠️ движок отстаёт от наблюдателя на {h.n - s['head']} блоков — /rpc")
        if o.book_ok_at and time.time() - o.book_ok_at > self.cfg.books.stale_alarm_s:
            out.append(f"⚠️ книги не обновлялись {ago(o.book_ok_at)} — /book, /rpc")
        if s:
            q = s.get("quar") or {}
            if q.get("pools") or q.get("markets"):
                out.append(f"🧯 карантин M1: пулов {len(q.get('pools', []))}, рынков {len(q.get('markets', []))} — /quarantine")
            for w in s.get("fleet", []):
                if w["name"] in s.get("noop", []):
                    out.append(f"👛 {w['name']}: не оператор Lite V3 — снята (setOperator с owner)")
                elif w.get("paused"):
                    out.append(f"🛑 {w['name']}: снята (чужой nonce?) — вернуть рестартом движка")
            if not self.virtual():
                for w in self.wallets_m1():
                    if 0 <= w["eth"] < 0.1:
                        out.append(f"⛽ {w['name']}: {w['eth']:.3f} ETH — пополнить {w['addr']} (решение владельца)")
            pl = s.get("pools") or {}
            if not pl.get("stream_ok"):
                out.append("⚠️ пулы DEX движка не живые: поток логов отстал — /rpc")
            if not self.cfg.rpc.sim:
                out.append("⚠️ нет узлов симуляции ([rpc] sim) — бой планы не ставит")
            if (s.get("lag_ms") or 0) > 500:
                out.append(f"⚠️ цикл движка стоял до {s['lag_ms']:.0f} мс — /speed")
            if s.get("zone_at") and time.time() - s["zone_at"] > 600 and age <= S.STALE_S:
                out.append(f"🌡 зона не считалась {(time.time() - s['zone_at']) / 60:.0f} мин (отложена раундами / "
                           "стоящими tx) — пуш 🌡 молчит; держится — /errors")
        return out


# ── экраны ─────────────────────────────────────────────────────────────────────────────────────────
def status(c: Ctx, _a: str = "") -> Screen:
    o, s, bad = c.o, c.st() or {}, c.problems()
    v = c.virtual()
    head = (f"⏸ <b>Пауза</b>" if o.control.paused() else "⚠️ <b>Работает, есть замечания</b>" if bad
            else "🟢 <b>Работает, всё в порядке</b>")
    liqs = c.otail.of("audit_liq")
    last = liqs[-1] if liqs else None
    shots = c.etail.of("vt_landed")
    plans = c.etail.of("m1_plan", since=time.time() - 3600)
    sims = c.etail.of("m1_sim", since=time.time() - 3600)
    fails = c.etail.of("m1_sim_fail", since=time.time() - 3600)
    lane = s.get("lane") or []
    vb = s.get("vbusy") or []
    rows = [f"{head}  [{c.mode()}]", *bad, "",
            f"Движок Morpho: {'👻 тень — планы M1 только в журнал, tx не шлёт' if v else '🔴 бой — ставит tx'}"
            + (f"; Lite V3 {addr(s['lite'])}" if s.get('lite') else "; Lite V3 не развёрнут"),
            f"Голова {block(c.head()) if c.head() else '—'} · движок {s.get('head') or '—'} · газ {s.get('base_gwei', 0):.4f} gwei",
            (f"Стоит сейчас: {len(lane)} tx" if not v else f"👻 Занято виртуальных полос: {len(vb)} из "
                                                           f"{len(s.get('shadow_lanes_eth') or [])}") + " — /now",
            f"M1 за час: планов {len(plans)}, симуляция ✅ {len(sims)} / ❌ {len(fails)} — /m1",
            ("Последняя ликвидация рынка: " + f"{tr(last['t'], '%d.%m %H:%M')}, {esc(last.get('pair'))} "
             f"{usd(last.get('bonus_usd'))}, взял {_who(last)}" if last else "Ликвидаций рынка с начала журнала не было"),
            (f"Наш последний выстрел: {tr(shots[-1]['t'], '%d.%m %H:%M')} — /shots" if shots
             else "Наших выстрелов ещё не было" + (" (тень)" if v else "")),
            f"Наблюдатель: {ago(o.t_start)} · движок: {ago(s['started']) if s.get('started') else '—'} · "
            f"выкладка {c.deployed()}",
            f"RPC ключевые: {'вкл' if c.cfg.rpc_keyed else 'выкл (до боя — решение владельца)'}"]
    return Screen("\n".join(rows) + c.footer(),
                  [go("🔄 обновить", "status"), go("📌 Стоит", "now"), go("🧯 Ошибки", "errors")],
                  [go("▶️ Снять паузу", "resume") if o.control.paused() else go("⏸ Пауза 60 мин", "pause 60"),
                   go("♻️ Рестарт", "restart"), go("✅ Готовность", "ready")],
                  about="Общая картина: режим (👻 тень — движок считает планы M1 и пишет их в журнал, tx не шлёт; "
                        "🔴 бой — ставит validity tx), проблемы с тем, что делать, голова цепи у наблюдателя и движка, "
                        "что стоит сейчас, M1 за последний час, последняя ликвидация рынка (аудитор) и наш выстрел. "
                        "Состояние движка — его снимок раз в 5 с; старше 30 с — движок молчит.")


def _who(x: dict) -> str:
    t = x.get("taker")
    return "✅ мы" if t == "we" else ("Atlas" if t == "atlas" or x.get("atlas") else addr(x.get("sender") or "", short(x.get("sender"))))


def profit(c: Ctx, a: str = "") -> Screen:
    view, unit = "7", "eth"
    for w in a.split():
        if w in ("7", "30", "m"):
            view = w
        elif w in ("eth", "usd"):
            unit = w
    mo = c.money(unit)
    rows = L.days(c.etail)
    today = tr_day(time.time())
    first = min(rows) if rows else today
    n = 7 if view == "7" else 30

    def val(d: dict, k: str, day: str) -> str:
        return mo.num(d.get(k, 0.0), c.rates.get(day)) if d else "–"

    if view == "m":
        by: dict[str, dict] = {}
        for day, d in rows.items():
            k = 1.0 if unit == "eth" else (c.rates.get(day) or c.px() or 0.0)
            m = by.setdefault(day[:7], {"m1": 0.0, "revert": 0.0, "other": 0.0, "tot": 0.0})
            for x in m:
                m[x] += d[x] * k
        fmt = (lambda v: mo.num(v)) if unit == "eth" else (lambda v: f"{v:+,.0f}".replace(",", " "))
        tab = [[k[5:] + "." + k[2:4]] + [fmt(m[x]) for x in ("tot", "m1", "revert", "other")]
               for k, m in sorted(by.items(), reverse=True)] or [["—", "0", "0", "0", "0"]]
        body = table(["месяц", "ИТОГ", "M1", "откат", "проч"], tab)
        title = f"🗓 <b>По месяцам</b>, {mo.label}"
    else:
        days_list = [tr_day(time.time() - i * 86400) for i in range(n)]
        tab = []
        for day in days_list:
            if day < first and not rows.get(day):
                continue
            d = rows.get(day, {})
            tab.append([day[8:] + "." + day[5:7] + ("*" if day == today else "")] +
                       [val(d, k, day) if d else "0" for k in ("tot", "m1", "revert", "other")])
        body = table(["дата", "ИТОГ", "M1", "откат", "проч"], tab or [[today[8:] + "." + today[5:7] + "*", "0", "0", "0", "0"]])
        title = f"📅 <b>По дням</b>, {mo.label} (сутки по Турции)"
    tot = sum(d["tot"] for d in rows.values())
    tot_usd = sum(d["tot"] * (c.rates.get(k) or c.px() or 0) for k, d in rows.items())
    month = today[:7]
    mrows = {k: d for k, d in rows.items() if k.startswith(month)}
    m_tot = sum(d["tot"] for d in mrows.values())
    full = [k for k in mrows if k != today]
    fc = ""
    if full:
        dim = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
        fc = f" · прогноз на месяц {mo(m_tot / (len(full) + 1) * dim)}"
    shots_n = sum(d["n"] for d in rows.values())
    rv = sum(d["rv"] for d in rows.values())
    sh = _shadow_table(c, min(n, 14) if view != "m" else 14)
    txt = (f"{title}\n{body}\n"
           f"💰 <b>Всего заработано: {mo(tot, signed=True)}</b>" + (f" ({usd(tot_usd)})" if unit == "eth" and tot_usd else "")
           + f" · с {first[8:]}.{first[5:7]}\n"
           f"этот месяц: {mo(m_tot, signed=True)}{fc}\nвыстрелов M1 {shots_n}, откатов {rv}"
           + (f"\n\n{sh}" if sh else ""))
    b = [go(("• " if view == v else "") + t, f"profit {v} {unit}") for v, t in (("7", "7 дн"), ("30", "30 дн"), ("m", "мес"))]
    return Screen(txt, b + [go("в $" if unit == "eth" else "в ETH", f"profit {view} {mo.toggle()}")],
                  [go("💰 Коротко", f"money {unit}"), go("🔫 Выстрелы", "shots"), go("🧾 Рынок", "market")],
                  about="Прибыль по суткам Турции (* — сегодня, сутки не кончились). Считается по квитанциям наших tx "
                        "(журнал движка): M1 — что пришло owner Lite V3 в tx (по ценам пулов движка) минус газ L2 и L1; "
                        "откат — заплаченный газ; проч — газ остальных наших tx (проба порога, отмены). В $ — по курсу "
                        "ETH/USD Chainlink на тот день. Ниже 👻 — тень: модель, не деньги — ликвидации рынка на фидах "
                        "Dual, у скольких стоял наш план и у скольких наша ставка была выше победителя (вне Atlas).")


def _shadow_table(c: Ctx, n: int) -> str:
    liqs = c.otail.of("audit_liq", since=time.time() - n * 86400)
    if not liqs:
        return ""
    plans = c.etail.of("m1_plan")
    d = L.shadow_days(liqs, plans, c.dual_aggs(), c.cfg.m1.max_blocks, c.cfg.m1.adv_max_blocks)
    if not d:
        return ""
    tab = [[k[8:] + "." + k[5:7], v["liq"], f"{v['usd']:,.0f}".replace(",", " "), v["plan"], v["ahead"],
            f"{v['edge_eth']:.3f}"] for k, v in sorted(d.items(), reverse=True)[:n]]
    return ("👻 <b>Тень (модель)</b>: ликвидации на фидах Dual\n"
            + table(["дата", "лкв", "прем$", "план", "впер", "маржа"], tab)
            + "\n<i>план — стоял наш план M1; впер — ставка выше победителя (вне Atlas); маржа — модель, ETH</i>")


def money(c: Ctx, a: str = "") -> Screen:
    unit = "usd" if "usd" in a else "eth"
    mo = c.money(unit)
    rows = L.days(c.etail)
    today, yest = tr_day(time.time()), tr_day(time.time() - 86400)

    def sm(ds: list[str] | None) -> dict:
        out = {"m1": 0.0, "revert": 0.0, "other": 0.0, "tot": 0.0, "n": 0, "rv": 0}
        for k, d in rows.items():
            if ds is None or k in ds:
                for x in out:
                    out[x] += d[x]
        return out
    cols = [sm([today]), sm([yest]), sm(None)]
    tab = [[nm] + [mo.num(col[k]) for col in cols] for nm, k in (("M1", "m1"), ("откаты", "revert"), ("прочее", "other"))]
    tab.append(["ИТОГ"] + [mo.num(col["tot"]) for col in cols])
    sh = L.shadow_days(c.otail.of("audit_liq", since=time.time() - 86400), c.etail.of("m1_plan"), c.dual_aggs(),
                       c.cfg.m1.max_blocks, c.cfg.m1.adv_max_blocks)
    s24 = {k: sum(v[k] for v in sh.values()) for k in ("liq", "usd", "plan", "ahead")} if sh else None
    txt = (f"💰 <b>Заработано всего: {mo(cols[2]['tot'], signed=True)}</b>\n"
           + table(["", "сегодня", "вчера", "всего"], tab)
           + f"\nвыстрелов M1: сегодня {cols[0]['n']}, всего {cols[2]['n']} · откатов {cols[2]['rv']}"
           + (f"\n👻 тень за 24 ч: ликвидаций на Dual {s24['liq']} ({usd(s24['usd'])}), план стоял у {s24['plan']}, "
              f"ставка впереди у {s24['ahead']}" if s24 else ""))
    return Screen(txt, [go("📅 По дням", f"profit 7 {unit}"), go("в $" if unit == "eth" else "в ETH", f"money {mo.toggle()}")],
                  about="Коротко о деньгах: сегодня, вчера (сутки по Турции) и за всё время, по квитанциям наших tx "
                        "(как в «По дням»). Тень — модель, не деньги.")


def wallets(c: Ctx, _a: str = "") -> Screen:
    s, mo = c.st() or {}, c.money("eth")
    px = c.px()
    v = c.virtual()
    lines = [f"👛 <b>Кошельки</b> [{c.mode()}]"]
    for w in s.get("fleet", []):
        st = ("снята: не оператор Lite V3" if w["name"] in s.get("noop", []) else "снята (чужой nonce?)"
              if w.get("paused") else f"занята: {esc(w['leased'][:30])}" if w.get("leased") else "свободна")
        lines.append(f"• <b>{esc(w['name'])}</b> ({esc(w['role'])}) {addr(w['addr'], w['addr'])}\n"
                     f"   {w['eth']:.4f} ETH{' (' + usd(w['eth'] * px) + ')' if px else ''}, nonce {w['nonce']}, {st}")
    if v:
        lanes = s.get("shadow_lanes_eth") or c.cfg.m1.shadow_lanes_eth
        lines.append("\n👻 <b>Полосы M1 в тени</b> — виртуальные, балансы из [m1] shadow_lanes_eth: "
                     + ", ".join(f"{x:g}" for x in lanes) + f" ETH (всего {sum(lanes):g})")
    if c.cfg.bid.b0_cap_gwei:
        gas = int(c.cfg.m1.gas_base * c.cfg.m1.limit_mult * 2)
        nb = need_balance(gas, int(c.cfg.bid.b0_cap_gwei * 1e9), int((s.get("base_gwei") or 0.005) * 1e9),
                          c.cfg.vt.basefee_mult, int((s.get("l1_eth") or 0) * 1e18), c.cfg.vt.reserve_pct,
                          c.cfg.vt.replace_bump) / 1e18
        lines.append(f"\nСтавка b0 по потолку {c.cfg.bid.b0_cap_gwei:g} gwei при газе {gas // 1000}k требует ≈ {mo(nb)} на полосе")
    if s.get("lite"):
        lines.append(f"Lite V3: {addr(s['lite'], s['lite'])}")
    if c.owner():
        lines.append(f"owner: {addr(c.owner(), c.owner())} ⚠️ EIP-7702 — ETH на него с газом 21000 откатывается")
    lines.append("Пополнение полос — только по решению владельца, с отдельного кошелька (не с ключей флота).")
    return Screen("\n".join(lines), [go("🔄 обновить", "wallets"), go("📜 Контракт", "contract"), go("🔗 Ссылки", "links")],
                  about="Кошельки движка (полосы): адрес, баланс (движок читает раз в минуту), nonce, состояние — "
                        "свободна, занята целью, снята (не оператор Lite V3 / чужой nonce). В тени полос M1 нет — "
                        "движок считает планы под виртуальные балансы. Строка «ставка b0» — сколько ETH нужно на полосе "
                        "под верхнюю ставку класса b0 (потолок [bid]).")


def m1(c: Ctx, _a: str = "") -> Screen:
    s = c.st() or {}
    day = time.time() - 86400
    plans, sims, fails = c.etail.of("m1_plan", since=day), c.etail.of("m1_sim", since=day), c.etail.of("m1_sim_fail", since=day)
    ev, vskip = c.etail.of("m1_eval", since=day), c.etail.of("m1_vskip", since=day)
    from collections import Counter
    kl = Counter(f"{p.get('mode')}/{p.get('klass')}" for p in plans)
    ratio = [r["gas"] / r["gas_exp"] for r in sims if r.get("gas") and r.get("gas_exp")]
    ms = [r.get("ms") or 0 for r in ev]
    sms = [r.get("ms") or 0 for r in sims + fails if r.get("ms")]
    m = s.get("m1") or {}
    why = sorted((m.get("why") or {}).items(), key=lambda kv: -kv[1])[:5]
    q = s.get("quar") or {}
    lines = [f"🤖 <b>M1 «Morpho за разлоком»</b> [{c.mode()}] — за 24 ч",
             f"планов {len(plans)}: " + (", ".join(f"{k} {n}" for k, n in kl.most_common()) or "—")
             + f"; маржа по модели {sum(p.get('edge_eth') or 0 for p in plans):.3f} ETH",
             f"симуляция в худшей точке: ✅ {len(sims)} · ❌ {len(fails)}"
             + (f" · газ симуляции / модели p50 {L.pctl(ratio, .5):.2f}, max {max(ratio):.2f}" if ratio else "")
             + (f" · {L.pctl(sms, .5):.0f} мс p50" if sms else ""),
             *(f"   ❌ {esc(w)} — {n}" for w, n in L.reasons(fails)),
             f"расчёт плана: {len(ev)} записей, p50 {L.pctl(ms, .5):.0f} мс, max {max(ms, default=0):.0f} мс, "
             f"обрезок бюджета {sum(1 for r in ev if r.get('cut'))}",
             f"нет виртуальной полосы под баланс: {len(vskip)}" if c.virtual() else "",
             "пропуски целей с запуска: " + (", ".join(f"{esc(w)} {n}" for w, n in why) or "—"),
             f"очереди: перестановка {m.get('again', 0)}, ждут полосу {m.get('wait', 0)}",
             f"карантин: пулов {len(q.get('pools', []))}, рынков {len(q.get('markets', []))}, откатов за сутки "
             f"{len([t for t in q.get('reverts', []) if time.time() - t < 86400])}"]
    return Screen("\n".join(x for x in lines if x),
                  [go("📌 Стоит", "now"), go("🔫 Выстрелы", "shots"), go("🧯 Карантин", "quarantine")],
                  [go("⏱ Скорость", "speed"), go("🔄 обновить", "m1")],
                  about="Стратегия M1: на transmit фида Dual — план на разлок (b0 и хвост), на разлок — план заранее на "
                        "следующий раунд. Каждый план проходит симуляцию в худшей точке (слой 1); не прошла — не ставим, "
                        "причина в ❌. Газ симуляции / модели > 1 — модель газа занижена. Цифры — журнал движка за 24 ч; "
                        "пропуски целей и очереди — с запуска движка.")


def now(c: Ctx, _a: str = "") -> Screen:
    s = c.st() or {}
    h = s.get("head") or c.head()
    lines = [f"📌 <b>Стоит сейчас</b> [{c.mode()}]"]
    for x in s.get("lane") or []:
        lines.append(f"• {c.mlink(x.get('market'))} {addr(x.get('borrower') or '', short(x.get('borrower')))} "
                     f"{x.get('mode')}/{x.get('klass')} R{x.get('round')}\n   полоса {esc(x['wallet'])} nonce {x['nonce']}, "
                     f"tip {x['tip_gwei']:g} gwei, до блока {x['ub']} (ещё {max(0, x['ub'] - h)}), перекатов {x['rolls']}, "
                     f"маржа {x['edge_eth']:.4f} ETH" + (f", tx {tx(x['hashes'][-1])}" if x.get("hashes") else ""))
    if c.virtual():
        last = {p["key"]: p for p in c.etail.of("m1_plan", since=time.time() - 3600)}
        for vb in s.get("vbusy") or []:
            p = last.get(vb["key"], {})
            lines.append(f"• 👻 полоса {vb['lane'] + 1}: {c.mlink(p.get('market'))} "
                         f"{addr(p.get('borrower') or '', short(p.get('borrower')))} {p.get('mode')}/{p.get('klass')} "
                         f"tip {p.get('tip_gwei')} gwei, занята до блока {vb['until']} (ещё {max(0, vb['until'] - h)})")
    if len(lines) == 1:
        lines.append("ничего не стоит")
    return Screen("\n".join(lines), [go("🔄 обновить", "now"), go("🤖 M1", "m1")],
                  about="Что стоит прямо сейчас: validity tx движка (бой) или виртуальные полосы (👻 тень) — цель, класс "
                        "и режим плана, раунд, полоса, ставка, до какого блока tx действует. Источник — снимок движка.")


def shots(c: Ctx, _a: str = "") -> Screen:
    recs = c.etail.of("vt_landed", "vt_cancel", "vt_preempt", "vt_foreign_nonce")[-12:]
    lines = [f"🔫 <b>Наши tx</b> [{c.mode()}]"]
    for r in reversed(recs):
        k, m = r["k"], r.get("meta") or {}
        t = tr(r["t"], "%d.%m %H:%M:%S")
        if k == "vt_landed":
            s = L.shot(r)
            icon = "✅" if s["kind"] == "m1" else ("🔴 откат" if s["kind"] == "revert" else "⚙️")
            h = r.get("hash") or ""
            lines.append(f"{icon} {t} {c.mlink(m.get('market'))} {m.get('mode', '')}/{m.get('klass', '')} "
                         f"tx {tx(h)}{' · ' + trace(h) if s['kind'] == 'revert' else ''}\n   "
                         f"блок {r.get('block')} idx {r.get('idx')}, газ {r.get('gas_used') or '—'}, "
                         f"чистые {eth(s['net'], 5)}" + (f" (пришло {eth(s['gain'], 5)})" if s["gain"] else ""))
        elif k == "vt_cancel":
            lines.append(f"✖ {t} отмена {esc(r.get('key', ''))[:40]}: {esc(r.get('why') or r.get('res') or '')}")
        elif k == "vt_preempt":
            lines.append(f"↪ {t} вытеснение: {esc(r.get('old', ''))[:30]} → {esc(r.get('key', ''))[:30]}")
        else:
            lines.append(f"🛑 {t} чужой nonce на {esc(r.get('wallet'))}")
    if len(lines) == 1:
        plans = c.etail.of("m1_plan")[-8:]
        if plans:
            lines.append("наших tx не было; 👻 последние планы тени:")
            for p in reversed(plans):
                lines.append(f"👻 {tr(p['t'], '%d.%m %H:%M:%S')} {c.mlink(p.get('market'))} {p.get('mode')}/{p.get('klass')} "
                             f"tip {p.get('tip_gwei')} gwei, маржа {p.get('edge_eth')} ETH")
        else:
            lines.append("наших tx и планов ещё не было")
    return Screen("\n".join(lines), [go("🔄 обновить", "shots"), go("📅 По дням", "profit")],
                  about="Последние наши tx из журнала движка: ✅ легла и взяла, 🔴 откат (ссылка на трассу), ✖ отмена "
                        "заменой (план перестал проходить симуляцию), ↪ вытеснение, ⚙️ служебные (проба порога). "
                        "В тени tx нет — показаны последние планы M1.")


def quarantine(c: Ctx, _a: str = "") -> Screen:
    q = (c.st() or {}).get("quar") or {}
    lines = ["🧯 <b>Карантин M1</b>"]
    lines += [f"пул {addr(p)}" for p in q.get("pools", [])]
    lines += [f"рынок {c.mlink(m)}" for m in q.get("markets", [])]
    rv = [t for t in q.get("reverts", []) if time.time() - t < 86400]
    lines.append(f"откатов за сутки: {len(rv)}" + (" — второй ставит паузу" if len(rv) == 1 else ""))
    if not q.get("pools") and not q.get("markets"):
        lines.append("пусто")
    return Screen("\n".join(lines), [go("🧹 снять карантин", "quar_clear"), go("🔫 Выстрелы", "shots")],
                  about="После отката M1 причина (пулы маршрута или рынок) уходит в карантин до разбора владельцем; "
                        "второй откат за сутки ставит паузу. «Снять» удаляет data/morpho/QUARANTINE.json — движок "
                        "перечитает за минуту. Снимать — после разбора отката (/shots → трасса).")


def quar_clear(c: Ctx, _a: str = "") -> str:
    f = c.cfg.data_dir / "morpho" / "QUARANTINE.json"
    if not f.exists():
        return "карантин и так пуст"
    try:
        reverts = json.loads(f.read_text()).get("reverts") or []
    except (OSError, ValueError):
        reverts = []                                    # битый файл: движок на паузе до /resume, счёт откатов — заново
    # ревью 18.12: снимаем пулы и рынки, счётчик откатов за сутки оставляем — иначе «второй откат — пауза» обходится
    tmp = f.with_name("QUARANTINE.tmp")
    tmp.write_text(json.dumps({"pools": [], "markets": [], "reverts": reverts}, ensure_ascii=False, indent=1))
    os.replace(tmp, f)
    c.o.j("quarantine_clear", by="tg", reverts_24h=len(reverts))
    return (f"🧹 карантин снят: движок перечитает за минуту; откатов за сутки в счёте — {len(reverts)} "
            f"(второй — снова пауза). Пауза, если стоит, — отдельно, /resume")


async def ready(c: Ctx, _a: str = "") -> Screen:
    s, cfg = c.st() or {}, c.cfg
    w = c.wallets_m1()
    want = sum(cfg.m1.shadow_lanes_eth)
    have = sum(max(0, x["eth"]) for x in w)
    chk = [(bool(cfg.m1.lite), "Lite V3 развёрнут ([m1] lite)"),
           (bool(w) and not s.get("noop"), f"кошельки m1 в [fleet], все — операторы Lite V3 ({len(w)})"),
           (have >= want * 0.95, f"полосы пополнены: {have:.3f} из {want:g} ETH"),
           (bool(s.get("probe_gwei")), f"пол чаевых замерен (vpool_probe): {s.get('probe_gwei') or '—'} gwei, "
                                       f"сейчас пол {s.get('tip_floor_gwei', cfg.vt.tip_floor_gwei):g}"),
           (bool(cfg.rpc.sim), "узлы симуляции ([rpc] sim)"),
           (bool(cfg.rpc_keyed), "ключевые RPC (LE2_RPC_KEYED) — в самом конце, по слову владельца"),
           (s.get("mode") == "live", "LE2_MODE=live"),
           (not (s.get("quar") or {}).get("pools") and not (s.get("quar") or {}).get("markets"), "карантин пуст")]
    if cfg.m1.lite and w:
        ok = await _operators(c, w)
        chk.insert(2, (ok is True, "setOperator у каждой полосы (с цепи)" + ("" if ok is not None else ": не прочитано")))
    lines = ["✅ <b>Готовность к бою M1</b>"] + [("✅ " if ok else "❌ ") + esc(t) for ok, t in chk]
    return Screen("\n".join(lines), [go("👛 Кошельки", "wallets"), go("📜 Контракт", "contract")],
                  about="Что нужно до первого боевого M1 (план сессий, сессия 6 ч.2): контракт, полосы и их операторы, "
                        "деньги на полосах, пол чаевых, узлы симуляции, ключевые RPC, режим. Каждый пункт — по решению "
                        "владельца; tx (деплой, setOperator, approve, пополнение) бот не шлёт.")


async def _operators(c: Ctx, ws: list[dict]) -> bool | None:
    from chain.multicall import aggregate
    sel = keccak(b"operators(address)")[:4]
    try:
        res = await aggregate(c.o.read, c.cfg.chain.multicall3,
                              [(c.cfg.m1.lite, sel + bytes.fromhex(w["addr"][2:].rjust(64, "0"))) for w in ws], c.head())
    except Exception:                                   # noqa: BLE001 — сбой узла не вердикт
        return None
    return all(r and int.from_bytes(r[:32], "big") == 1 for r in res)


async def contract(c: Ctx, _a: str = "") -> Screen:
    s, cfg = c.st() or {}, c.cfg
    lite = cfg.m1.lite
    if not lite:
        return Screen("📜 <b>Lite V3</b> не развёрнут ([m1] lite пуст) — деплой по решению владельца.\n"
                      f"Morpho Blue: {addr(cfg.morpho.address, cfg.morpho.address)}",
                      [go("✅ Готовность", "ready")],
                      about="Контракт исполнителя M1: адрес, owner (кому уходит прибыль), операторы-полосы, разрешения "
                            "Morpho на токены займа рынков движка. Читается с цепи при открытии экрана.")
    from chain.multicall import aggregate
    loans = sorted({m.loan for mid, m in c.o.morpho.markets.items() if mid in c.perimeter()})
    sel = keccak(b"allowance(address,address)")[:4]
    calls = [(t, sel + bytes.fromhex(lite[2:].rjust(64, "0")) + bytes.fromhex(cfg.morpho.address[2:].lower().rjust(64, "0")))
             for t in loans]
    try:
        res = await aggregate(c.o.read, cfg.chain.multicall3, calls, c.head()) if calls else []
    except Exception as e:                              # noqa: BLE001
        res, err = [], f"{type(e).__name__}"
    else:
        err = ""
    sym = {m.loan: m.loan_sym for m in c.o.morpho.markets.values()}
    ok = [sym.get(t, short(t)) for t, r in zip(loans, res) if r and int.from_bytes(r[:32], "big") > 2 ** 200]
    no = [sym.get(t, short(t)) for t, r in zip(loans, res) if not (r and int.from_bytes(r[:32], "big") > 2 ** 200)]
    op = await _operators(c, c.wallets_m1()) if c.wallets_m1() else None
    lines = [f"📜 <b>Lite V3</b> {addr(lite, lite)}",
             f"owner: {addr(c.owner(), c.owner()) if c.owner() else '—'} (прибыль уходит ему; EIP-7702)",
             f"операторы-полосы: {'все ✅' if op else '❌ не все' if op is False else '—'}",
             f"approveMorpho: ✅ {', '.join(ok) or '—'}" + (f"\n❌ нет: {', '.join(no)}" if no else "")
             + (f"\n⚠️ не прочитано: {err}" if err else "")]
    return Screen("\n".join(lines), [go("🔄 обновить", "contract"), go("👛 Кошельки", "wallets")],
                  about="Контракт исполнителя M1 с цепи: owner, операторы-полосы, разрешения Morpho на токены займа "
                        "рынков движка (approveMorpho). ❌ у токена — ликвидация в этом рынке откатится.")


def links(c: Ctx, _a: str = "") -> Screen:
    s, cfg = c.st() or {}, c.cfg
    rows = [f"Morpho Blue: {addr(cfg.morpho.address, cfg.morpho.address)}",
            f"Atlas: {addr(cfg.audit.atlas, cfg.audit.atlas)}",
            f"Lite V3: {addr(cfg.m1.lite, cfg.m1.lite) if cfg.m1.lite else 'не развёрнут'}"]
    if c.owner():
        rows.append(f"owner: {addr(c.owner(), c.owner())}")
    rows += [f"{esc(w['name'])} ({esc(w['role'])}): {addr(w['addr'], w['addr'])}" for w in s.get("fleet", [])]
    duals = sorted({(f.desc, f.agg) for f in c.o.feeds.by_proxy.values() if f.kind == "dual" and f.agg})[:12]
    rows += ["", "Агрегаторы Dual:"] + [f"{esc(d)}: {addr(a)}" for d, a in duals]
    return Screen("🔗 <b>Адреса</b>\n" + "\n".join(rows), [go("📜 Контракт", "contract")],
                  about="Все адреса со ссылками на Basescan: протокол, Atlas, наш контракт, owner, полосы, агрегаторы "
                        "фидов Dual, по которым работает M1.")


def pause(c: Ctx, a: str = "") -> str:
    mins = float(a) if a.replace(".", "", 1).isdigit() else 60.0
    if mins <= 0:
        return "⏸ пауза — минуты > 0 (/pause 30); снять паузу — /resume (с подтверждением)"
    if not c.o.control.pause(mins, "пауза из TG", extend_only=True):
        return Html(f"⏸ уже стоит пауза дольше {mins:g} мин: {esc(c.o.control.paused())} — не укорачиваю. "
                    f"Снять — /resume (с подтверждением)")
    c.o.j("pause", minutes=mins)
    return Html(f"⏸ пауза {mins:g} мин для всех процессов: новых постановок нет, стоящие tx истекут сами за ≤ 15 с. "
                f"Снять — /resume")


def resume(c: Ctx, _a: str = "") -> str:
    c.o.control.resume()
    c.o.j("resume")
    return Html("▶️ пауза снята" + (f" (но лежит {esc(p)})" if (p := c.o.control.paused()) else ""))


def mute(c: Ctx, a: str = "") -> str:
    a = a.strip().lower()
    f = c.cfg.data_dir / "MUTE"
    if a in ("off", "выкл", "0"):
        f.unlink(missing_ok=True)
        return "🔔 тишина снята: 🟡 снова приходят"
    sec = 3600.0
    if a.endswith(("m", "м")) and a[:-1].isdigit():
        sec = int(a[:-1]) * 60
    elif a.endswith(("h", "ч")) and a[:-1].isdigit():
        sec = int(a[:-1]) * 3600
    f.write_text(str(time.time() + sec))
    return f"🔕 🟡-пуши заглушены до {tr(time.time() + sec, '%d.%m %H:%M')}; 🔴 и деньги приходят всегда. Снять — /mute off"


def restart(c: Ctx, _a: str = "") -> Screen:
    p = c.pour_now()
    return Screen("♻️ <b>Рестарт</b>\n" + (f"⛔ сейчас нельзя: {esc(p)} — в пролив никаких рестартов" if p else
                                           "Пролива нет. Что перезапустить? (подтверждение кнопкой)\n"
                                           "движок — ≈ 1–5 мин без планов (посев книги); наблюдатель — бот и аудитор ≈ 1 мин"),
                  *([] if p else [[go("♻️ движок", "restart_engine"), go("♻️ наблюдатель", "restart_obs")]]),
                  about="Перезапуск процесса через systemd. Запрещён, пока идёт пролив (раунд с целями за 10 мин) или "
                        "у движка стоят tx (раунд — с премией модели ≥ [tg] zone_min_usd). Движок: флаг data/morpho/RESTART — выходит в течение 5 с. Наблюдатель: "
                        "выход через 4 с (бот вернётся сам). Движок со стоящими tx сам откладывает выход до их исхода.")


def restart_engine(c: Ctx, _a: str = "") -> str:
    if p := c.pour_now():
        return Html(f"⛔ не перезапускаю: {esc(p)}")
    c.restart_flag.parent.mkdir(parents=True, exist_ok=True)
    c.restart_flag.write_text(f"TG {tr()}")
    c.o.j("restart_request", proc="le2-morpho")
    return "♻️ движок выйдет в течение 5 с; systemd поднимет через 10 с, дальше посев книги (1–5 мин) — /status"


def restart_obs(c: Ctx, _a: str = "") -> str:
    if p := c.pour_now():
        return Html(f"⛔ не перезапускаю: {esc(p)}")
    c.o.j("restart", by="tg")
    threading.Timer(4.0, lambda: os._exit(0)).start()
    return "♻️ наблюдатель выходит через 4 с; systemd поднимет через 10 с — бот вернётся сам"


def help_(c: Ctx, _a: str = "") -> Screen:
    return Screen(f"☰ <b>Ещё</b> [{c.mode()}]\n\n"
                  "💰 /money — коротко о деньгах · ⚡ /stress — сценарии сдвига цены\n"
                  "📡 /feeds — фиды и раунды · 🏪 /markets — рынки и периметр\n"
                  "🏁 /rivals — кто берёт рынок · 📈 /trend — рынок по дням · 🌊 /pours — проливы · /round — раунд\n"
                  "📌 /now — что стоит · 🔫 /shots — наши tx · 🧯 /quarantine · ⏱ /speed · ✅ /ready\n"
                  "📒 /book · 🧯 /errors · 📜 /contract · 🔗 /links\n"
                  "⏸ /pause [мин] · ▶️ /resume · ♻️ /restart · 🔕 /mute 1h|30m|off",
                  [go("⚡ Стресс", "stress"), go("📡 Фиды", "feeds"), go("🏪 Рынки", "markets")],
                  [go("🏁 Соперники", "rivals"), go("📈 Тренд", "trend"), go("🌊 Проливы", "pours")],
                  [go("📌 Стоит", "now"), go("🔫 Выстрелы", "shots"), go("⏱ Скорость", "speed")],
                  [go("📒 Книга", "book"), go("🧯 Ошибки", "errors"), go("✅ Готовность", "ready")],
                  [go("📜 Контракт", "contract"), go("🔗 Ссылки", "links"), go("🔕 Тишина 1 ч", "mute 1h")],
                  about="Пуши: 💰 наша ликвидация, 🌊 доска раунда (все ликвидации рынка; в тени — с пометкой 👻 и "
                        "оценкой нашего плана), 🔴 тревоги с деньгами — всегда, 🟡 — глушатся /mute, 🌡 зона — пулы ушли "
                        "от оракула, следующий раунд откроет премию, 📊 сводка за сутки в 09:00 по Турции.")


def commands(c: Ctx) -> dict:
    from bot import market as MK
    from bot import tech as T
    w = lambda f: (lambda a, f=f: f(c, a))     # noqa: E731
    return {
        "status": ("📊 Работаем ли, что не так, режим", w(status), False),
        "profit": ("📅 Деньги по дням / месяцам: /profit 7|30|m usd", w(profit), False),
        "money": ("💰 Деньги коротко: сегодня, вчера, всего", w(money), False),
        "wallets": ("👛 Кошельки: балансы, состояние, адреса", w(wallets), False),
        "levels": ("🗺 Уровни ликвидаций по фиду: /levels ETH", w(MK.levels), False),
        "stress": ("⚡ Сценарии сдвига цены: /stress ETH -1.5", w(MK.stress), False),
        "near": ("🎯 Ближайшие к ликвидации позиции", w(MK.near), False),
        "market": ("🧾 Ликвидации рынка за сутки: кто взял, наш план", w(MK.market_), False),
        "m1": ("🤖 M1: планы, симуляции, отказы", w(m1), False),
        "rpc": ("📡 Узлы RPC, WS, квоты ключей", w(T.rpc_), False),
        "feeds": ("📡 Фиды: раунды, разлоки, премия на сдвиге", w(MK.feeds), False),
        "markets": ("🏪 Рынки Morpho: долг у границы, периметр", w(MK.markets), False),
        "rivals": ("🏁 Кто берёт рынок: /rivals 7", w(MK.rivals), False),
        "trend": ("📈 Рынок ликвидаций по дням: /trend 14", w(MK.trend), False),
        "pours": ("🌊 Проливы: /pours 0", w(MK.pours), False),
        "round": ("🔎 Раунд: /round last | агрегатор:раунд", w(MK.round_), False),
        "now": ("📌 Что стоит сейчас", w(now), False),
        "shots": ("🔫 Наши tx и исходы", w(shots), False),
        "quarantine": ("🧯 Карантин M1", w(quarantine), False),
        "quar_clear": ("🧹 Снять карантин M1", w(quar_clear), True),
        "speed": ("⏱ Скорость цепочки M1", w(T.speed), False),
        "ready": ("✅ Готовность к бою", w(ready), False),
        "book": ("📒 Книги, фиды, пулы", w(T.book), False),
        "errors": ("🧯 Последние тревоги и ошибки", w(T.errors), False),
        "contract": ("📜 Контракт Lite V3", w(contract), False),
        "links": ("🔗 Адреса", w(links), False),
        "pause": ("⏸ Пауза сразу: /pause 30 (минут)", w(pause), False),
        "resume": ("▶️ Снять паузу", w(resume), True),
        "restart": ("♻️ Рестарт движка или наблюдателя", w(restart), False),
        "restart_engine": ("♻️ Перезапустить движок Morpho", w(restart_engine), True),
        "restart_obs": ("♻️ Перезапустить наблюдателя", w(restart_obs), True),
        "mute": ("🔕 Заглушить 🟡: /mute 1h | 30m | off", w(mute), False),
        "help": ("☰ Остальное", w(help_), False),
    }

