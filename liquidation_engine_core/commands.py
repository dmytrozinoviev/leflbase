"""TG-команды ядра (S7, 16.10.2026): тексты по образцу le-base /moonwell, /moonwell_shots, /moonwell_missed и v3 /pause.

Всё — из памяти процесса (БД нет): с рестарта; журнал `data/journal.jsonl` — полная история. Без RPC в командах,
кроме /status (баланс и nonce оператора — один запрос).
"""
from __future__ import annotations

import os
import threading
import time
from collections import Counter

from adapters.aave_v3 import hf as H
from triggers.chainlink_ocr.live import q

GWEI = 10 ** 9


def short(a: str | None) -> str:
    return f"{a[:6]}…{a[-4:]}" if a else "—"


def ago(t: float) -> str:
    s = max(0, int(time.time() - t))
    return f"{s // 3600}ч {s % 3600 // 60}м" if s >= 3600 else (f"{s // 60}м {s % 60}с" if s >= 60 else f"{s}с")


def utc(t: float) -> str:
    return time.strftime("%d.%m %H:%M:%S", time.gmtime(t))


def commands(e) -> dict:
    """{команда: (описание, функция(args) → текст, опасная)} — порядок = меню TG."""
    def status(_):
        n, b = e.net, e.book
        head = e.watch.heads and max(e.watch.heads) or 0
        cands = b.candidates()
        if e.op is not None:
            r = e.read.balance(e.op.address)
            if r.ok:
                e.balance = r.value / 1e18
        st, ss = e.det.stats, e.shooter.stats
        tr = e.tracker
        p = e.paused()
        cp = tr.canary
        return (f"⚙️ lec-{n.name}  [{'LIVE' if e.live else 'SIM'}]{'  ⏸ ПАУЗА ' + p if p else ''}\n"
                f"аптайм {ago(e.t_start)}; контракт {n.liquidator or '— (виртуальный)'}\n"
                + (f"почему не LIVE: {e.live_block}\n" if not e.live and e.live_block else "")
                + (f"🔻 полнота: {'; '.join(h.values())}\n" if (h := e.health()) else
                   f"полнота за {e.alert_win_h:g} ч в норме; TG-отчёт раз в {e.hb_tg_h:g} ч\n")
                + f"оператор {e.op.address if e.op else '—'}: {e.balance if e.balance is not None else '?'} xDAI, "
                f"nonce {e.op.peek_nonce() if e.op else '—'}, газ 24ч {tr.spent_24h():.5f} xDAI, в полёте {tr.outstanding()}\n"
                f"книга: блок {b.block:,} (голова {head:,}, отставание {max(0, head - b.block)}), пропущено {b.skipped()}; "
                f"позиций {len(b.positions)}, кандидатов {len(cands)}, HF_min "
                f"{cands[0].hf_f if cands else float('nan'):.4f}\n"
                f"фидов {len(e.feeds)} (смен {e.feed_changes}); pending опросов {e.watch.stats['polls']:,}, "
                f"transmit наших {e.watch.stats['transmits']}\n"
                f"с рестарта: обнаружений {st['detections']} (сбоев {st['errors']}, HF<1 {st['hits']}); выстрелов "
                f"{ss['shots']} (отправлено {ss['sent']}, вслепую {ss['blind']}, нет пути {ss['no_route']}, "
                f"нет профита {ss['no_profit']})\n"
                f"канарейка: {sum(cp.values())} добыто — за transmit в его блоке {cp.get('b0_after', 0)}, до "
                f"{cp.get('b0_before', 0) + cp.get('before_block', 0)}, позже {sum(v for k, v in cp.items() if k.startswith('late'))}, "
                f"застряла {cp.get('stuck', 0)}\n"
                + (f"⚠️ нет цены оракула: {', '.join(b.reserves[a].symbol for a in b.unpriced if a in b.reserves)}; "
                   f"заёмщиков без пересчёта {len(b.stale_users)}\n" if b.unpriced or b.stale_users else "")
                + f"рынок с рестарта: ликвидаций {len(e.liqs)}, наших {sum(x['ours'] for x in e.liqs)} — /missed\n"
                f"ошибок {e.n_err} — /errors")

    def book(args):
        lim = float(args) if args.replace(".", "", 1).isdigit() else 1.10
        b = e.book
        rows = b.candidates(int(lim * H.WAD))
        lines = []
        for p in rows[:15]:
            coll = "+".join(b.reserves[a].symbol for a in p.coll if a in b.reserves) or "?"
            debt = "+".join(b.reserves[a].symbol for a in p.debt if a in b.reserves) or "?"
            lines.append(f"{short(p.user)} HF {p.hf_f:.4f}  долг ${b.usd(p.debt_base):,.0f}  {coll} → {debt}")
        return (f"📒 книга @ {b.block:,}: HF < {lim:g} — {len(rows)} (из {len(b.positions)} позиций ≥ $20)\n"
                + ("\n".join(lines) or "(нет)") + ("\n…" if len(rows) > 15 else ""))

    STRESS = [("ETH −10%", [("ETH/USD", -.10)]), ("ETH −20%", [("ETH/USD", -.20)]), ("ETH −30%", [("ETH/USD", -.30)]),
              ("GNO −20%", [("GNO/USD", -.20)]), ("GNO −30%", [("GNO/USD", -.30)]), ("GNO +20%", [("GNO/USD", .20)]),
              ("EUR +5%", [("EUR/USD", .05)]), ("EUR +10%", [("EUR/USD", .10)]),
              ("ETH и GNO −20%", [("ETH/USD", -.20), ("GNO/USD", -.20)]),
              ("ETH и GNO −30%", [("ETH/USD", -.30), ("GNO/USD", -.30)])]

    def stress(args):
        a = args.split()
        if a:                                                     # /stress ETH -25  → один сценарий
            try:
                feed = a[0].upper() + ("" if "/" in a[0] else "/USD")
                rows = [(f"{a[0].upper()} {float(a[1]):+g}%", [(feed, float(a[1]) / 100)])]
            except (IndexError, ValueError):
                return "Формат: /stress [ETH|GNO|EUR|USDC|DAI проценты], напр. /stress ETH -25"
        else:
            rows = STRESS
        b, out = e.book, []
        for name, mv in rows:
            try:
                r = e.det.stress(mv)
            except Exception as ex:                               # noqa: BLE001
                return f"🛑 /stress: {type(ex).__name__}: {str(ex)[:200]}"
            out.append(f"{name:<15} позиций {r['n']:>3}  долг ${r['debt']:>10,.0f}  премия ≈ ${r['prem']:>8,.0f}")
        cands = b.candidates()
        tot = sum(p.debt_base for p in b.positions.values()) / b.base_unit
        return (f"⚡ заряд книги @ {r['ref_block']:,}: позиций {len(b.positions)}, долг ${tot:,.0f}; HF < 1.05 — "
                f"{sum(p.hf < 105 * 10 ** 16 for p in cands)}, < 1.10 — {sum(p.hf < 110 * 10 ** 16 for p in cands)}\n"
                "мгновенный сдвиг цены → ликвидируемо (локальный HF ядра, премия ≈ 5% долга к покрытию):\n"
                + "\n".join(out)
                + (f"\n⚠️ без цены оракула: {r['unpriced']} позиций не посчитаны" if r["unpriced"] else ""))

    def shots(_):
        lines = []
        for s in reversed(e.shots):
            res = s.get("place") or ""
            if "profit_usd" in s:
                res += f" профит ${s['profit_usd']:,.2f}"
            elif s.get("skipped"):
                res += f" {s['skipped']}"
            elif "status" in s and s["status"] == 0:
                res += " реверт"
            lines.append(f"{utc(s['t'])} блок {s['pn']:,} {short(s['user'])} {s['verdict']} {s['pair']} "
                         f"сим ${s['usd']:,.2f} {'LIVE' if s['live'] else 'sim'}"
                         + (f" tx {s['tx'][:12]}" if s['tx'] else "") + (f" → {res}" if res else ""))
        return "🔫 выстрелы с рестарта (UTC)\n" + ("\n".join(lines[:15]) or "Выстрелов ещё не было.")

    def missed(_):
        L = list(e.liqs)
        foreign = [x for x in L if not x["ours"]]
        lines = []
        for x in reversed(L[-15:]):
            who = "🏆 мы" if x["ours"] else f"{short(x['sender'])} @ {x['gwei']:g} gwei"
            lines.append(f"{utc(x['t'])} блок {x['blk']:,} #{x['idx']} {short(x['user'])} {x['coll']}→{x['debt']} "
                         f"${x['debt_usd']:,.0f} (≈${x['premium']:,.0f}) {who}{' [b0]' if x['b0'] else ''}"
                         + ("" if x["ours"] else f"\n   у нас: {x['why']}"))
        return (f"🕳 ликвидации Aave {e.net.name} с рестарта ({ago(e.t_start)}): всего {len(L)}, чужих {len(foreign)} "
                f"(премия ≈ ${sum(x['premium'] for x in foreign):,.0f})\n" + ("\n".join(lines) or "Ликвидаций не было."))

    def canary(_):
        C = list(e.canaries)
        cp = Counter(c.get("place", "в полёте") for c in C)
        ph = [c["phase"] for c in C]
        ack = [c["ack_ms"] for c in C if c.get("ack_ms") is not None]
        lines = [f"{utc(c['t'])} блок {c['pn']:,} {c['feeds']} {c['price'] / GWEI:.3f} gwei фаза {c['phase']:.2f} с → "
                 f"{c.get('place', 'в полёте')}" + (f" #{c['idx']} (transmit #{c['tr_idx']})" if 'tr_idx' in c else "")
                 for c in reversed(C[-10:])]
        return (f"🐤 канарейка: {'каждый ' + str(e.canary_every) + '-й transmit без кандидатов' if e.canary_every else 'выкл'}"
                f"{'' if e.live else ' (SIM — не шлём)'}; позиция {short(e.canary_user)}; бюджет "
                f"{e.canary_budget} xDAI/сут, потрачено 24ч {e.tracker.spent_24h():.5f}\n"
                f"с рестарта {len(C)}: {dict(cp)}; фаза отправки от начала слота p50 {q(ph, .5):.2f} с; "
                f"первый ack p50 {q(ack, .5):.0f} мс\n" + ("\n".join(lines) or "(ещё не было)"))

    def latency(_):
        D = e.all_dets[-500:]
        ms = [d.ms_total for d in D]
        mc = [d.ms_call for d in D if d.n_cands]
        S = [s for s in e.shots if s.get("ms")]
        C = list(e.canaries)
        return (f"⏱ последние {len(D)} обнаружений: увидели → список p50 {q(ms, .5):.0f} мс p90 {q(ms, .9):.0f}; "
                f"eth_call p50 {q(mc, .5):.0f} p90 {q(mc, .9):.0f}\n"
                f"увидели → решение по выстрелу p50 {q([s['ms'] for s in S], .5):.0f} мс (n {len(S)})\n"
                f"канарейка: увидели → отправили p50 {q([c['ms'] for c in C], .5):.0f} мс, первый ack p50 "
                f"{q([c['ack_ms'] for c in C if c.get('ack_ms') is not None], .5):.0f} мс (n {len(C)})")

    def feeds(_):
        s1, s24 = e.hour_stats(1), e.hour_stats(24)
        by = Counter()
        for a in e.answers:
            if a["ours"]:
                by[(a["feed"], a["found"])] += 1
        fl = sorted({f for f, _ in by})
        return (f"📡 фидов с цепи {len(e.feeds)} (смен с рестарта {e.feed_changes})\n"
                + "\n".join(f"{f}: в pending заранее {by[(f, True)]}/{by[(f, True)] + by[(f, False)]}" for f in fl)
                + f"\nчас: наши {s1['ours_found']}/{s1['ours']}, все OCR {s1['all_found']}/{s1['all']}\n"
                f"24ч: наши {s24['ours_found']}/{s24['ours']}, все OCR {s24['all_found']}/{s24['all']}")

    def rpc(_):
        w = e.watch.stats
        return (f"🌐 pending: {[n.host for n in e.watch.nodes]}, опросов {w['polls']:,}, сбоев {dict(w['poll_err'])}, "
                f"max {w['poll_ms_max']:.0f} мс; первым увидел transmit: {dict(w['first'])}\n"
                f"отправка: {[n.host for n in e.send_pool.nodes]}\nчтение: {[n.host for n in e.read.nodes]}\n"
                f"логи: {[n.host for n in e.logs.nodes]}; книга: блум {e.book.stats['bloom_rechecks']} (второй узел "
                f"дал логи {e.book.stats['bloom_recovered']}), реоргов {e.book.stats['reorgs']}; аудит сбоев "
                f"{dict(e.audit_err)}")

    def errors(_):
        return "🧯 последние ошибки (UTC)\n" + ("\n".join(f"{utc(t)} {w}: {m}" for t, w, m in list(e.errors)[-10:])
                                                or "Ошибок нет.")

    def pause(args):
        if args.strip().isdigit():
            e.paused_until = time.time() + 60 * int(args)
        else:
            e.paused_until = float("inf")
        e.journal.write("pause", until=e.paused_until)
        return f"⏸ пауза {e.paused()}: выстрелов и канареек нет, наблюдение и сверка идут. /resume — снять"

    def resume(_):
        e.paused_until = 0.0
        e.journal.write("resume")
        f = " ⚠️ лежит data/STOP — пауза остаётся, пока файл не убран" if e.stop_file.exists() else ""
        return f"▶️ пауза снята{f}"

    def mode(_):
        return (f"режим {'LIVE' if e.live else 'SIM'} (MODE={e.net.mode})"
                + (f"; почему не LIVE: {e.live_block}" if e.live_block else "")
                + "\n/mode_sim — только симуляция; /mode_live — боевой (YES); после рестарта — из .env")

    def mode_sim(_):
        e.net.mode = "sim"
        e.journal.write("mode", mode="sim")
        return "🧪 режим SIM: выстрелы только симуляцией, канарейки нет (до рестарта или /mode_live)"

    def mode_live(_):
        e.net.mode = "live"
        why = e.check_live()
        if why:
            e.net.mode = "sim"
            return f"🛑 LIVE недоступен: {why}"
        e.live_block = ""
        e.ensure_nonce()
        e.journal.write("mode", mode="live")
        return "🔴 режим LIVE: выстрелы и канарейка в сети"

    def restart(_):
        e.journal.write("restart", by="tg")
        threading.Timer(2.0, lambda: os._exit(0)).start()            # ответ успеет уйти; systemd поднимет заново
        return "♻️ рестарт через 2 с (systemd Restart=always)"

    return {
        "status":    ("Статус: режим, оператор, книга, обнаружения, выстрелы, канарейка", status, False),
        "book":      ("Позиции у границы: /book [HF], по умолчанию HF < 1.10", book, False),
        "stress":    ("Заряд книги: премия при шоке цены; /stress ETH -25 — свой сценарий", stress, False),
        "shots":     ("Последние выстрелы и исход", shots, False),
        "missed":    ("Ликвидации рынка с рестарта: кто взял, почему не мы", missed, False),
        "canary":    ("Канарейка: место в блоке transmit, фаза отправки", canary, False),
        "latency":   ("Скорость: увидели → список / решение / отправка", latency, False),
        "feeds":     ("Фиды с цепи и полнота pending (час / сутки)", feeds, False),
        "rpc":       ("Узлы: pending, отправка, чтение, логи", rpc, False),
        "errors":    ("Последние ошибки", errors, False),
        "pause":     ("Пауза выстрелов: /pause [мин], без числа — до /resume", pause, False),
        "resume":    ("Снять паузу", resume, False),
        "mode":      ("Текущий режим LIVE / SIM", mode, False),
        "mode_sim":  ("Переключить в SIM (до рестарта)", mode_sim, False),
        "mode_live": ("Переключить в LIVE (проверка контракта)", mode_live, True),
        "restart":   ("Перезапуск процесса (systemd поднимет)", restart, True),
    }
