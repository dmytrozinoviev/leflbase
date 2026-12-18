"""Пуши бота (17.12): 💰 наша ликвидация (движок), 🌊 доска раунда — все ликвидации рынка (наблюдатель; в тени — с
пометкой 👻 и оценкой нашего плана), 📊 сводка за прошедшие сутки по Турции в DIGEST_HOUR (наблюдатель).

Тревоги (🔴 / 🟡) — `bot.alerts` через журнал ядра; зона 🌡 — `bot.zone`. Пуши идут всем получателям (владелец и
второй пользователь). Сводка не заменяет внешний сторож: умер сервер — пушей нет вообще."""
from __future__ import annotations

import asyncio
import time

from audit.round_auditor import transfers_net
from bot import ledger as L
from bot.fmt import Html, addr, esc, eth, market, short, tr, tr_day, tx, usd

DIGEST_HOUR = 9           # сводка за прошедшие сутки — в 09:00 по Турции (как у арб-движка)
WETH = "0x4200000000000000000000000000000000000006"


# ── движок ─────────────────────────────────────────────────────────────────────────────────────────
def gain(e, p, rc: dict) -> dict:
    """Поступления owner Lite V3 в нашей tx (переводы токенов) → ETH по пулам движка. Для vt_landed."""
    if int(rc.get("status") or "0x0", 16) != 1 or not p.key.startswith(L.M1_KEY):
        return {}
    owner = ((e.pre.owner if e.pre else "") or "").lower()
    if not owner:
        return {"gain_err": "owner не прочитан"}
    toks = transfers_net(rc.get("logs", [])).get(owner, {})
    wei, out, unpriced = 0.0, {}, []
    for tok, v in toks.items():                         # подписанная сумма: отданное owner в той же tx — вычитаем
        w = e.wei_per(tok)
        out[tok] = str(v)
        if w:
            wei += v * w
        elif v:
            unpriced.append(tok)
    return {"gain_eth": round(wei / 1e18, 6), "gain_tokens": out, **({"gain_unpriced": unpriced} if unpriced else {})}


def engine_rec(e, rec: dict) -> None:
    """Слушатель журнала движка: наша ликвидация легла → 💰."""
    if rec.get("k") != "vt_landed" or rec.get("status") != 1 or not str(rec.get("key", "")).startswith(L.M1_KEY):
        return
    m = rec.get("meta") or {}
    mk = e.morpho.markets.get(m.get("market", ""))
    pair = f"{mk.coll_sym}/{mk.loan_sym} {mk.lltv / 1e16:.0f}%" if mk else short(m.get("market"))
    s = L.shot(rec)
    px = e.eth_usd() or 0
    e.tg.send(Html(f"💰 <b>Наша ликвидация</b>: {market(m.get('market', ''), pair)} "
                   f"{addr(m.get('borrower') or '', short(m.get('borrower')))}\n"
                   f"класс {esc(m.get('mode'))}/{esc(m.get('klass'))}, раунд {m.get('round')}, блок {rec.get('block')} "
                   f"idx {rec.get('idx')}, tx {tx(rec.get('hash') or '')}\n"
                   f"пришло {eth(s['gain'], 5)} − газ {eth(s['cost'], 5)} = <b>{eth(s['net'], 5)}</b>"
                   + (f" ({usd(s['net'] * px)})" if px else "") + f" · ставка {rec.get('tip', 0) / 1e9:,.1f} gwei\n"
                   f"🕐 {tr()}"), level="r")


# ── наблюдатель ────────────────────────────────────────────────────────────────────────────────────
class Boards:
    """🌊 Доска раунда: каждая ликвидация рынка (запись аудитора `audit_liq`) — строкой в сообщение своего раунда."""

    def __init__(self, c):
        self.c = c

    def on_rec(self, rec: dict) -> None:
        if rec.get("k") != "audit_liq":
            return
        c, o = self.c, self.c.o
        agg, rid = (rec.get("agg") or ""), rec.get("round_id")
        rr = o.auditor.rounds.get((agg, rid)) if agg else None
        g = "👻 " if c.virtual() else ""
        if rr is not None:
            f = o.feeds.by_agg.get(agg, [None])[0]
            ans = f"{rr.answer / 10 ** f.decimals:,.6g}" if f else str(rr.answer)
            head = (f"🌊 <b>Раунд {esc(rr.feed or short(agg))}</b> → {ans} · блок {rr.block} · целей модели "
                    f"{len(rr.targets)} [{c.mode()}]")
            key = f"r:{agg}:{rid}"
        else:
            head = f"🌊 <b>Ликвидации без раунда</b> (cutoff / не Dual) [{c.mode()}]"
            key = f"b:{(rec.get('block') or 0) // 1500}"
        r = L.match_one(rec, L.plans_by(c.etail.of("m1_plan")), agg.lower() in {a.lower() for a in c.dual_aggs()},
                        c.cfg.m1.max_blocks, c.cfg.m1.adv_max_blocks)
        who = ("✅ мы" if rec.get("taker") == "we" else "Atlas" if rec.get("atlas") else
               addr(rec.get("sender") or "", short(rec.get("sender"))))
        from bot.market import _plan_line
        line = (f"• {tr(rec['t'], '%H:%M:%S')} {c.mlink(rec.get('market'))} <b>{usd(rec.get('bonus_usd'))}</b> — {who}, "
                f"{esc(rec.get('klass'))} +{rec.get('d_unlock') if rec.get('d_unlock') is not None else '?'} бл"
                + (f", tip {rec.get('tip_gwei'):,.1f}" if rec.get("tip_gwei") is not None and not rec.get("atlas") else "")
                + f", tx {tx(rec.get('tx') or '')}\n   {_plan_line(c, r) if r['dual'] else g + 'вне периметра M1'}"
                + ("" if rec.get("in_book") else " · ⚠️ не было в книге"))
        o.tg.board(key, Html(head), Html(line))


def digest_text(c, day: str) -> str:
    """📊 Сводка за сутки `day` (Турция)."""
    o = c.o
    t0 = L.day_bounds(day)
    rows = L.days(c.etail).get(day, {})
    px = c.rates.get(day) or c.px() or 0
    liqs = [x for x in c.otail.of("audit_liq", since=t0[0]) if x["t"] < t0[1]]
    sh = L.shadow_days(liqs, c.etail.of("m1_plan"), c.dual_aggs(), c.cfg.m1.max_blocks,
                       c.cfg.m1.adv_max_blocks).get(day)
    atl = sum(x.get("bonus_usd") or 0 for x in liqs if x.get("atlas"))
    tot = sum(x.get("bonus_usd") or 0 for x in liqs)
    big = max(liqs, key=lambda x: x.get("bonus_usd") or 0, default=None)
    ev = [r for r in c.etail.of(*L.LONG, *L.SHORT, since=t0[0]) if r["t"] < t0[1]]
    ov = [r for r in c.otail.of(*L.LONG, *L.SHORT, since=t0[0]) if r["t"] < t0[1]]
    from collections import Counter
    from bot.alerts import ALERTS
    alerts = Counter(r["k"] for r in ev + ov if r["k"] in ALERTS)
    starts = sum(r["k"] == "start" for r in ev + ov)
    lag = max((r.get("ms") or 0 for r in ev + ov if r["k"] == "loop_lag"), default=0)
    s = c.st() or {}
    m1 = [r for r in ev if r["k"] == "m1_plan"]
    fails = [r for r in ev if r["k"] == "m1_sim_fail"]
    lines = [f"📊 <b>Сутки {day[8:]}.{day[5:7]}</b> (по Турции) [{c.mode()}]",
             f"💰 деньги: {eth(rows.get('tot', 0.0), 5)}" + (f" ({usd(rows.get('tot', 0.0) * px)})" if px else "")
             + f" · выстрелов M1 {rows.get('n', 0)}, откатов {rows.get('rv', 0)} — /profit",
             (f"👻 тень: ликвидаций на Dual {sh['liq']} ({usd(sh['usd'])}), план стоял у {sh['plan']} ({usd(sh['plan_usd'])}),"
              f" ставка впереди у {sh['ahead']}, маржа модели {sh['edge_eth']:.3f} ETH" if sh else
              "👻 тень: ликвидаций на фидах Dual не было"),
             f"🤖 M1: планов {len(m1)}, симуляция ❌ {len(fails)}"
             + (" (" + ", ".join(f"{esc(w)} {n}" for w, n in L.reasons(fails, 2)) + ")" if fails else ""),
             f"🧾 рынок: ликвидаций {len(liqs)} на {usd(tot)}, у Atlas {usd(atl)}, вне Atlas {usd(tot - atl)}"
             + (f"; крупнейшая {usd(big.get('bonus_usd'))} {esc(big.get('pair'))}" if big else ""),
             f"🩺 стартов процессов {starts}, стоп цикла max {lag:.0f} мс, тревог: "
             + (", ".join(f"{k} {n}" for k, n in alerts.most_common(5)) or "нет"),
             f"📡 RPC: ключевые {'вкл' if c.cfg.rpc_keyed else 'выкл'} — /rpc",
             "👛 " + (", ".join(f"{esc(w['name'])} {w['eth']:.3f}" for w in s.get("fleet", [])) or "кошельков нет")
             + (f" · 👻 полосы {'/'.join(f'{x:g}' for x in s.get('shadow_lanes_eth') or [])} ETH" if c.virtual() else "")]
    return "\n".join(lines)


async def digest_loop(c) -> None:
    """Раз в минуту: курс ETH/USD на сегодня (для $ по дням); в DIGEST_HOUR — сводка за вчера (один раз в сутки)."""
    t_rate = 0.0
    await c.etail.prime()                               # журналы целиком — в потоке, до первых экранов и досок
    await c.otail.prime()
    from chain import rpc
    day_file = c.cfg.data_dir / "rpc_day.json"
    rpc.day_load(day_file)
    t_ckpt = time.time()
    while True:
        await asyncio.sleep(60)
        try:
            rpc.day_save(day_file)
            if time.time() - t_ckpt >= L.PRUNE_S:      # выжимки журналов бота — в потоке, не в цикле (ревью 18.12)
                t_ckpt = time.time()
                ms = await c.etail.save() + await c.otail.save()
                if ms > 200:
                    c.o.j("bot_ckpt_slow", ms=round(ms))
            if time.time() - t_rate > 3600:
                c.rates.put(c.px())
                t_rate = time.time()
            now_tr = time.gmtime(time.time() + 3 * 3600)
            yday = tr_day(time.time() - 86400)
            st = c.settings()
            if now_tr.tm_hour >= DIGEST_HOUR and st.get("digest") != yday:
                st["digest"] = yday
                c.save_settings(st)
                c.o.tg.send(Html(digest_text(c, yday)), level="g")
        except Exception as e:                          # noqa: BLE001 — сводка не роняет наблюдателя
            c.o.j("bot_digest_error", err=f"{type(e).__name__}: {e}"[:200])

