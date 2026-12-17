"""Технические экраны (17.12): полная картина RPC (узлы по ролям, WS, квоты ключевых), скорость цепочки M1, книги,
последние тревоги. Счётчики RPC — с запуска процессов (наблюдатель — свои, движок — из снимка `state.json`)."""
from __future__ import annotations

import json
import time

from bot import alerts as A
from bot import ledger as L
from bot.fmt import Screen, esc, go, table, tr
from chain import rpc

ERR_KINDS = set(A.ALERTS) | {"m1_error", "listener_error", "tg_bot_error", "bot_state_error", "census_error", "vt_revert"}


def _hosts(urls: list[str]) -> list[str]:
    """Метки узлов как в счётчиках rpc: ключевой — по имени ключа (`rpc.KEY_NAMES`), остальные — по хосту."""
    return list(dict.fromkeys(rpc.KEY_NAMES.get(u) or rpc.host(u) for u in urls if u))


def _quotas(c) -> dict:
    try:
        return json.loads((c.cfg.root / "networks" / c.cfg.chain.name / "rpc_quotas.json").read_text())
    except (OSError, ValueError):
        return {}


def _quota(q: dict, name: str, url: str) -> tuple[str, int | None, str]:
    """(подпись, потолок/сут, кто ещё тратит ключ): по имени ключа, иначе по провайдеру хоста."""
    k = (q.get("keys") or {}).get(name)
    if k:
        return name, k.get("day"), k.get("shared", "")
    p = next((x for x in q.get("providers", []) if x["match"] in rpc.host(url)), None)
    return (f"{name} ({p['name']})" if p else name), (p or {}).get("day"), ""


def _shared_note(q: dict, urls: list[str]) -> str:
    sh = sorted({f"{rpc.KEY_NAMES.get(u)}: {x}" for u in urls if (x := _quota(q, rpc.KEY_NAMES.get(u) or "", u)[2])})
    return ("\n<i>* ключ тратит и арб-движок: " + "; ".join(sh) + "</i>") if sh else ""


def day_used(c) -> dict[str, int]:
    """Вызовы ключей за сутки UTC: файлы счётчиков наблюдателя и движка (переживают рестарт), свои — из памяти."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    used: dict[str, int] = dict(rpc.totals()["day"].get(day, {}))
    try:
        eng = json.loads((c.cfg.data_dir / "morpho" / "rpc_day.json").read_text()).get(day, {})
    except (OSError, ValueError):
        eng = {}
    for h, n in eng.items():
        used[h] = used.get(h, 0) + n
    return used


def rpc_(c, _a: str = "") -> Screen:
    cfg, s = c.cfg, c.st() or {}
    own, eng = rpc.totals(), (s.get("rpc") or {})
    nodes: dict[str, list] = {}
    for src in (own.get("nodes", {}), eng.get("nodes", {})):
        for k, v in src.items():
            t = nodes.setdefault(k, [0, 0, 0, 0, 0.0, 0.0])
            for i in range(5):
                t[i] += v[i]
            t[5] = max(t[5], v[5])
    roles = [("read", "чтение (холодное)", cfg.rpc.read), ("logs", "логи (дочитка)", cfg.rpc.logs),
             ("hot", "горячее (движок)", cfg.hot_urls), ("sim", "симуляция M1", cfg.rpc.sim)]
    lines = [f"📡 <b>RPC</b> — счёт с запуска процессов (наблюдатель {_up(c.o.t_start)}, движок "
             f"{_up(s.get('started')) if s.get('started') else '—'})"]
    verdict = []
    for pool, name, urls in roles:
        hs = _hosts(urls)
        rows, alive, called = [], 0, 0
        for h in hs:
            t = nodes.get(f"{h}|{pool}")
            n = sum(t[:4]) if t else 0
            if not n:
                rows.append([h[:24], "0", "–", "–", "–"])
                continue
            bad = (t[2] + t[3]) / n
            called += 1
            alive += bad < 0.2
            rows.append([h[:24], _n(n), f"{bad:.0%}", str(t[3]), f"{t[4] / n:.0f}" if n else "–"])
        verdict.append((name, alive, len(hs), called))
        lines.append(f"\n<b>{name}</b> — узлов {len(hs)}" + table(["узел", "вызовов", "сбой", "429", "мс"], rows)[0:])
    lines.append(f"\n<b>отправка tx</b>: секвенсер {esc(rpc.host(cfg.rpc.sequencer))}"
                 + (f" + запас {', '.join(esc(h) for h in _hosts(cfg.rpc.vt_fallback))}" if cfg.rpc.vt_fallback else ""))
    ws = []
    for src, name in ((c.o.feed.ws_state, "набл"), (s.get("ws") or {}, "движ")):
        for k, (since, up, drops) in sorted(src.items()):
            kind, h = k.split("|", 1)
            ws.append([f"{name} {kind[:4]} {h[:18]}", "✅" if up else "⏸", _ago(since), drops])
    first = c.o.feed.stats.get("first") or {}
    tot = sum(first.values()) or 1
    lines.append("\n<b>WebSocket</b> (жив / пауза, сколько в этом состоянии, обрывов)"
                 + table(["поток", "", "давно", "обр"], ws or [["нет", "", "", ""]]))
    lines.append("первым голову приносит: " + ", ".join(f"{esc(h)} {n / tot:.0%}" for h, n in
                                                         sorted(first.items(), key=lambda kv: -kv[1])[:5]) or "—")
    if not cfg.rpc_keyed:
        lines.append("\n<b>Ключевые узлы</b>: ⏸ выключены до боя (решение владельца) — LE2_RPC_KEYED пуст")
    else:
        used, q = day_used(c), _quotas(c)
        rows = []
        for u in cfg.rpc_keyed:
            name = rpc.KEY_NAMES.get(u) or rpc.host(u)
            label, cap, shared = _quota(q, name, u)
            n = used.get(name, 0)
            rows.append([label[:20], _n(n), _n(cap) if cap else "?", f"{n / cap:.0%}" if cap else "–"])
            if shared:
                rows[-1][0] += "*"
        lines.append("\n<b>Ключевые узлы</b> — сутки провайдера с 03:00 по Турции (00:00 UTC), счёт переживает рестарт"
                     + table(["ключ", "сегодня", "потолок", "доля"], rows)
                     + _shared_note(q, cfg.rpc_keyed))
    head = []
    for name, a, t, called in verdict:
        if t == 0:
            head.append(f"⚠️ {name}: узлов нет" + (" ([rpc] sim) — бой планы не ставит" if name.startswith("симуляция") else ""))
        elif called == 0:
            head.append(f"⏳ {name}: вызовов ещё не было")
        elif a == 0:
            head.append(f"🔴 {name}: живых узлов нет")
        elif a == 1 and called > 1:
            head.append(f"⚠️ {name}: держится на одном узле")
    lines.insert(1, "\n".join(head) or "🟢 все роли закрыты: в каждой ≥ 2 живых узлов")
    return Screen("\n".join(lines), [go("🔄 обновить", "rpc"), go("⏱ Скорость", "speed")],
                  about="Узлы по ролям: холодное чтение и логи (наблюдатель и движок), горячее чтение (решение перед "
                        "отправкой, квитанции, nonce), симуляция планов M1, отправка tx. По узлу — вызовы, доля сбоев "
                        "(сбой узла или лимит), 429 отдельно, средняя задержка. Узел живой, если сбоев < 20%. WebSocket — "
                        "головы и логи, кто первым приносит голову. Ключевые — расход за сутки провайдера (с 00:00 UTC) "
                        "против суточного потолка ключа (networks/base/rpc_quotas.json, потолки — из арб-движка); "
                        "* — ключ делим с арб-движком. Имя ключа — «имя=URL» в LE2_RPC_KEYED. Это учёт: "
                        "ограничителя по потолку в движке нет (у провайдера — 429 и карантин узла).")


def _n(x: int | None) -> str:
    if x is None:
        return "?"
    return f"{x / 1e6:.1f}M" if x >= 1e6 else (f"{x / 1e3:.1f}k" if x >= 1e3 else str(x))


def _ago(t: float) -> str:
    s = int(max(0, time.time() - t))
    return f"{s // 3600}ч" if s >= 3600 else (f"{s // 60}м" if s >= 60 else f"{s}с")


def _up(t: float | None) -> str:
    return _ago(t) if t else "—"


def speed(c, _a: str = "") -> Screen:
    day = time.time() - 86400
    ev = [r.get("ms") or 0 for r in c.etail.of("m1_eval", since=day)]
    sim = [r.get("ms") or 0 for r in c.etail.of("m1_sim", "m1_sim_fail", since=day) if r.get("ms")]
    lag_bl = [(p.get("head") or 0) - (p.get("block0") or 0) for p in c.etail.of("m1_plan", since=day)
              if p.get("mode") != "advance" and p.get("head") and p.get("block0")]
    ll_e = [r.get("ms") or 0 for r in c.etail.of("loop_lag", since=day)]
    ll_o = [r.get("ms") or 0 for r in c.otail.of("loop_lag", since=day)]

    def row(name: str, xs: list[float]) -> list:
        return [name, len(xs), f"{L.pctl(xs, .5):.0f}", f"{L.pctl(xs, .95):.0f}", f"{max(xs, default=0):.0f}"]
    s = c.st() or {}
    txt = ("⏱ <b>Скорость за 24 ч</b>\n"
           + table(["этап", "n", "p50", "p95", "max"],
                   [row("расчёт плана мс", ev), row("симуляция мс", sim), row("transmit→план бл", lag_bl),
                    row("стоп цикла движ мс", ll_e), row("стоп цикла набл мс", ll_o)])
           + f"\nсейчас: цикл движка стоял до {s.get('lag_ms') or 0:.0f} мс за час"
           + "\n<i>медиана transmit → разлок ≈ 2.8 с (14 блоков): план и симуляция должны уложиться раньше</i>")
    return Screen(txt, [go("🔄 обновить", "speed"), go("🤖 M1", "m1"), go("📡 RPC", "rpc")],
                  about="Скорость цепочки M1 по журналу движка: расчёт плана в цикле событий (потолок [m1] budget_ms), "
                        "симуляция в худшей точке (потолок sim_timeout_s), сколько блоков от transmit до записи плана, "
                        "остановки цикла событий > 200 мс у движка и наблюдателя (G19).")


def book(c, _a: str = "") -> Screen:
    o, s = c.o, c.st() or {}
    b, pl = s.get("book") or {}, s.get("pools") or {}
    ms = o.morpho.summary()
    lines = ["📒 <b>Книги</b>",
             f"наблюдатель Morpho: рынков {ms.get('markets')}, позиций {ms.get('positions')}, грязных {ms.get('dirty')}, "
             f"блок {ms.get('block')}, drift {ms.get('drift', 0)}, ошибок {o.book_errors}",
             f"Moonwell: рынков {len(o.moonwell.markets)}"
             + ("" if o.mw_accounts else " (счета выкл флагом до сессии 11)"),
             f"фиды: {esc(json.dumps(o.feeds.summary(), ensure_ascii=False))[:300]}",
             f"аудитор: раундов {o.auditor.stats['rounds']}, ликвидаций {o.auditor.stats['liqs']}, не в книге "
             f"{o.auditor.stats['missed_book']}, мимо целей {o.auditor.stats['missed_targets']}",
             f"движок: рынков {b.get('markets')}, позиций {b.get('positions')}; пулы живых {pl.get('live')} из "
             f"{pl.get('tracked')}, поток {'ок' if pl.get('stream_ok') else 'отстал'}"]
    return Screen("\n".join(lines) + c.footer(), [go("🔄 обновить", "book"), go("🧯 Ошибки", "errors")],
                  about="Состояние книг: Morpho наблюдателя (все рынки) и движка (рынки с Dual), Moonwell, фиды, "
                        "аудитор (ликвидации не из книги — дыра покрытия), пулы маршрутов движка (живые — по событиям).")


def errors(c, _a: str = "") -> Screen:
    day = time.time() - 86400
    recs = sorted([("движ", r) for r in c.etail.of(*ERR_KINDS, since=day)]
                  + [("набл", r) for r in c.otail.of(*ERR_KINDS, since=day)], key=lambda x: x[1]["t"])[-15:]
    lines = ["🧯 <b>Тревоги и ошибки за 24 ч</b>"]
    for who, r in reversed(recs):
        txt = A.render(r["k"], r, "")
        head = txt[1].split("\n")[0] if txt else f"{r['k']}: " + esc(str(r.get("err") or r.get("why") or ""))[:160]
        lines.append(f"{tr(r['t'], '%d.%m %H:%M')} [{who}] {esc(head)[:220]}")
    if len(lines) == 1:
        lines.append("нет")
    return Screen("\n".join(lines), [go("🔄 обновить", "errors"), go("📊 Статус", "status")],
                  about="Последние тревоги и ошибки обоих процессов из журналов за сутки (тексты — как в пушах). "
                        "Полностью — data/journal и data/morpho/journal на сервере.")
