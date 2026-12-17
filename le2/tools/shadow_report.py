"""Итог тени наблюдателя (сессия 1, выход фаз 1–2) — один пуш в TG и файл data/runs/shadow_report_<время>.txt.

Что считает за окно [since, сейчас]:
- покрытие книги: ликвидации на цепи по протоколам — сколько было в книге ДО ликвидации, в целях раунда, у Atlas
  (`audit.sqlite`); раунды с ликвидациями — коротко;
- здоровье: `lag_ms_max` цикла (максимум по heartbeat), ошибки книг, `drift`, тревоги по видам, дыры потока;
- RPC: вызовы и сбои по узлам (из heartbeat `rpc`), 429 отдельно;
- процесс: CPU (среднее за окно по `CPUUsageNSec` юнита) и память — если юнит systemd задан;
- M1 в тени (сессия 6 ч.1, 17.12): планы движка `le2-morpho` (журнал data/morpho, `m1_plan`) против ликвидаций аудитора
  по (рынок, заёмщик): стоял ли план до блока ликвидации (окно — `[m1] max_blocks` по transmit, `adv_max_blocks` заранее),
  класс, наша ставка против ставки победителя (вне Atlas). Нет журнала движка — раздела нет;
- здоровье движка (17.12): цикл и `loop_lag`, поток, 429 по узлам, тревоги, пулы (живых / ведомых, `pool_drift`), книга
  движка, расчёты M1 (p50/max мс, обрезки бюджета `cut`, причины пропуска целей).

    python -m tools.shadow_report --since <unix> --from-block <N>          отчёт и пуш
    python -m tools.shadow_report --since <unix> --from-block <N> --dry    только печать
Запуск через 24 ч: `sudo systemd-run --on-active=24h --uid=ubuntu -p WorkingDirectory=/opt/le2 \
    /opt/le2/.venv/bin/python -m tools.shadow_report --since <unix> --from-block <N>`
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import time
from collections import Counter
from pathlib import Path

from audit import store as audit_store
from ops import config as cfgmod
from ops.tg import TG, tr_time


def journal_records(jdir: Path, since: float) -> list[dict]:
    out = []
    for f in sorted(jdir.glob("journal-*.jsonl")):
        with f.open() as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("t", 0) >= since:
                    out.append(r)
    return out


def health(recs: list[dict]) -> dict:
    hb = [r for r in recs if r.get("k") == "heartbeat"]
    kinds = Counter(r.get("k") for r in recs)
    rpc: Counter = Counter()
    for r in hb:
        for key, n in (r.get("rpc") or {}).items():
            rpc[key] += n
    by_host: dict[str, Counter] = {}
    for key, n in rpc.items():
        host, _pool, _method, status = (key.split("|") + ["", "", "", ""])[:4]
        by_host.setdefault(host, Counter())[status] += n
    last = hb[-1] if hb else {}
    return {
        "heartbeats": len(hb),
        "lag_ms_max": max((r.get("lag_ms_max") or 0 for r in hb), default=None),
        "loop_lag": sorted(r.get("ms") or 0 for r in recs if r.get("k") == "loop_lag"),     # замеры > 200 мс (G19)
        "lag_where": lag_places(recs),
        "book_errors": last.get("book_errors"),
        "morpho": last.get("morpho", {}),
        "feed": last.get("feed", {}),
        "alerts": {k: n for k, n in kinds.items() if k in (
            "book_stale", "book_gap", "feed_gap", "audit_missed", "task_died", "clock_alarm", "feed_bad_chain",
            "feed_layout_bad", "vt_tick_error", "watchdog", "book_error", "feed_sub_error", "audit_error",
            "log_cb_error", "head_cb_error", "census_error", "feed_ws_error", "tg_bot_error")},
        "rpc": {h: dict(c) for h, c in sorted(by_host.items(), key=lambda x: -sum(x[1].values()))},
        "rate429": sum(n for k, n in rpc.items() if k.endswith("|rate")),     # лимит узла (429 / rate limit)
    }


def m1_match(plans: list[dict], liqs: list[dict], dual_aggs: set[str], max_blocks: int, adv_max: int) -> dict:
    """Ликвидации Morpho против планов M1. План к ликвидации — тот же (рынок, заёмщик), поставлен не позже её блока и
    ещё жив (block0 + окно режима ≥ блока); берётся последний такой. «Впереди» — наша ставка выше ставки победителя
    (только вне Atlas: Atlas платит аукционом, не ставкой tx)."""
    dual_aggs = {a.lower() for a in dual_aggs}
    by: dict[tuple, list[dict]] = {}
    for pl in plans:
        by.setdefault((pl.get("market", "").lower(), pl.get("borrower", "").lower()), []).append(pl)
    rows, n_dual = [], 0
    for x in liqs:
        if (x.get("proto") or "morpho") != "morpho":
            continue
        dual = (x.get("agg") or "").lower() in dual_aggs
        n_dual += dual
        blk = x.get("block") or 0
        live = [pl for pl in by.get(((x.get("market") or "").lower(), (x.get("borrower") or "").lower()), [])
                if pl.get("head", pl.get("block0", 0)) <= blk
                <= pl.get("block0", 0) + (adv_max if pl.get("mode") == "advance" else max_blocks)]
        pl = max(live, key=lambda q: q.get("head", 0)) if live else None
        rows.append({"block": blk, "bonus_usd": x.get("bonus_usd") or 0.0, "atlas": bool(x.get("atlas")), "dual": dual,
                     "klass": x.get("klass"), "win_tip": x.get("tip_gwei"), "plan": pl,
                     "ahead": bool(pl and not x.get("atlas") and (pl.get("tip_gwei") or 0) > (x.get("tip_gwei") or 0))})
    with_plan = [r for r in rows if r["plan"]]
    return {"liqs": len(rows), "dual": n_dual, "with_plan": len(with_plan), "ahead": sum(r["ahead"] for r in rows),
            "bonus_plan": round(sum(r["bonus_usd"] for r in with_plan)), "bonus_dual": round(sum(
                r["bonus_usd"] for r in rows if r["dual"])), "rows": sorted(rows, key=lambda r: -r["bonus_usd"])}


def m1_lines(recs: list[dict], match: dict | None) -> list[str]:
    plans = [r for r in recs if r.get("k") == "m1_plan"]
    ev = [r for r in recs if r.get("k") == "m1_eval"]
    errs = sum(r.get("k") == "m1_error" for r in recs)
    kl = Counter(f"{r.get('mode')}/{r.get('klass')}" for r in plans)
    out = [f"M1 тень: планов {len(plans)} ({dict(kl) or '—'}), маржа по модели {sum(r.get('edge_eth') or 0 for r in plans):.3f} ETH, "
           f"расчётов {len(ev)} (max {max((r.get('ms') or 0 for r in ev), default=0)} мс), ошибок {errs}"]
    if match is not None:
        out.append(f"M1 против цепи: ликвидаций Morpho {match['liqs']}, из них Dual {match['dual']} "
                   f"(${match['bonus_dual']:,}), план стоял у {match['with_plan']} (${match['bonus_plan']:,}), "
                   f"впереди по ставке (вне Atlas) {match['ahead']}")
        for r in match["rows"][:5]:
            pl = r["plan"]
            who = "Atlas" if r["atlas"] else f"tip {r['win_tip'] or 0:,.1f}"
            out.append(f"   блок {r['block']} ${r['bonus_usd']:,.0f} {who} "
                       f"класс {r['klass'] or '?'}" + (f" — наш {pl.get('mode')}/{pl.get('klass')} tip {pl.get('tip_gwei')} "
                                                       f"x {pl.get('x')}" + (" ✅ впереди" if r["ahead"] else "")
                                                       if pl else (" — плана не было" if r["dual"] else " — не Dual")))
    return out


def engine_lines(recs: list[dict], u: dict) -> list[str]:
    """Здоровье движка le2-morpho по его журналу (heartbeat — раз в час; счётчики пулов и M1 — с последнего старта)."""
    h = health(recs)
    hb = [r for r in recs if r.get("k") == "heartbeat"]
    last = hb[-1] if hb else {}
    f, m, pl, m1 = h.get("feed") or {}, h.get("morpho") or {}, last.get("pools") or {}, last.get("m1") or {}
    ev = sorted(r.get("ms") or 0 for r in recs if r.get("k") == "m1_eval")
    cut = Counter(r.get("cut") for r in recs if r.get("k") == "m1_eval" and r.get("cut"))
    ll = h.get("loop_lag") or []
    why = sorted((m1.get("why") or {}).items(), key=lambda kv: -kv[1])[:4]
    out = [f"движок: {u.get('state', '?')}, рестартов {u.get('restarts', '?')}, CPU {u.get('cpu_pct', '?')}%, "
           f"память {u.get('mem_mb', '?')} МБ; heartbeat {h['heartbeats']}, lag_ms_max {h.get('lag_ms_max')}, "
           f"замеров > 200 мс {len(ll)}{f' (max {ll[-1]})' if ll else ''}",
           f"движок поток: дыр {f.get('gap')}, голов по HTTP {f.get('http_heads', 0)}, пауз WS {f.get('ws_pause', 0)}, "
           f"фантомов {f.get('ws_phantom', 0)}; 429 всего {h.get('rate429')}; тревоги {h.get('alerts') or 'нет'}",
           f"движок книга: рынков {m.get('markets')}, позиций {m.get('positions')}, drift {m.get('drift')}; пулы: живых "
           f"{pl.get('live')} из {pl.get('tracked')}, поток {'ок' if pl.get('stream_ok') else 'нет'}, "
           f"pool_drift {sum(r.get('k') == 'pool_drift' for r in recs)}",
           f"M1 расчёт: {len(ev)} в журнале (p50 {ev[(len(ev) - 1) // 2] if ev else 0}, max {ev[-1] if ev else 0} мс), "
           f"обрезок бюджета {sum(cut.values())}{f' {dict(cut)}' if cut else ''}; пропуски целей: "
           + (", ".join(f"{w} {n}" for w, n in why) or "—")]
    if h.get("lag_where"):
        out.append("движок, где цикл стоял: " + "; ".join(f"{n}: {w}" for w, n in h["lag_where"])[:400])
    return out


def unit_stats(unit: str) -> dict:
    try:
        out = subprocess.run(["systemctl", "show", unit, "-p", "CPUUsageNSec", "-p", "MemoryCurrent",
                              "-p", "ActiveEnterTimestampMonotonic", "-p", "ActiveState", "-p", "NRestarts"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    kv = dict(x.split("=", 1) for x in out.split() if "=" in x)
    res: dict = {"state": kv.get("ActiveState"), "restarts": kv.get("NRestarts")}
    try:                                                # CPU — среднее с последнего старта юнита (не за окно)
        cpu_s = int(kv["CPUUsageNSec"]) / 1e9
        up_s = time.monotonic() - int(kv["ActiveEnterTimestampMonotonic"]) / 1e6
        res.update(cpu_pct=round(100 * cpu_s / max(up_s, 1), 1), up_h=round(up_s / 3600, 1))
    except (KeyError, ValueError):
        pass
    try:
        res["mem_mb"] = round(int(kv["MemoryCurrent"]) / 2**20)
    except (KeyError, ValueError):
        pass
    return res


def render(since: float, cov: dict, rounds: str, h: dict, u: dict, extra: list[str] = ()) -> str:
    hours = (time.time() - since) / 3600
    lines = [f"🌗 Тень le2 — итог за {hours:.1f} ч ({tr_time(since)} → {tr_time()})"]
    if cov:
        for proto, c in cov.items():
            n = c["n"] or 0
            pct = 100 * (c["in_book"] or 0) / n if n else 0
            lines.append(f"покрытие {proto}: ликвидаций {n}, в книге {c['in_book'] or 0} ({pct:.0f}%), в целях раунда "
                         f"{c['in_targets'] or 0}, Atlas {c['atlas'] or 0}, премия ${c['bonus_usd'] or 0:,.0f}")
    else:
        lines.append("покрытие: ликвидаций за окно нет (тихий рынок — критерий выхода не проверен)")
    m = h.get("morpho") or {}
    lines.append(f"Morpho: рынков {m.get('markets')}, позиций {m.get('positions')}, drift {m.get('drift')} "
                 f"(опоздавших логов {m.get('late_log', '—')}, чтений старше лога {m.get('stale_read', '—')}), "
                 f"ошибок книг {h.get('book_errors')}")
    ll = h.get("loop_lag") or []
    lines.append(f"цикл: lag_ms_max {h.get('lag_ms_max')}, замеров > 200 мс {len(ll)}"
                 f"{f' (p50 {ll[(len(ll) - 1) // 2]}, max {ll[-1]})' if ll else ''}, heartbeat {h.get('heartbeats')}; "
                 f"поток: дыр {(h.get('feed') or {}).get('gap')}, сбоев сверки {(h.get('feed') or {}).get('reconcile_fail')}, "
                 f"голов по HTTP {(h.get('feed') or {}).get('http_heads', 0)}, пауз WS {(h.get('feed') or {}).get('ws_pause', 0)}, "
                 f"фантомов WS {(h.get('feed') or {}).get('ws_phantom', 0)}")
    if h.get("lag_where"):
        lines.append("где цикл стоял (G19, выборок по 50 мс: место): " + "; ".join(f"{n}: {w}" for w, n in h["lag_where"])[:600])
    if u:
        lines.append(f"процесс: {u.get('state')}, рестартов {u.get('restarts')}, CPU {u.get('cpu_pct')}% "
                     f"за {u.get('up_h')} ч, память {u.get('mem_mb')} МБ")
    lines.append(f"тревоги: {h.get('alerts') or 'нет'}")
    top = list((h.get("rpc") or {}).items())[:6]
    lines.append(f"RPC (узел: исходы), 429 всего {h.get('rate429')}: "
                 + "; ".join(f"{host} {dict(c)}" for host, c in top))
    lines.append("Что сделать: покрытие Morpho < 100% или drift ≠ 0 — смотреть /book и журнал; lag_ms_max > 200 или "
                 "CPU > 60% — тип сервера (§9.1); иначе — сессия 1 закрыта, дальше сессия 2. "
                 "Счётчики книг и потока — с последнего старта процесса.")
    lines += list(extra)                                # M1 и движок — до раундов: обрезка под TG режет раунды, не их
    head = "\n".join(lines)
    return head + "\nраунды с ликвидациями:\n" + (rounds if len(rounds) <= 3900 - len(head) else rounds[:max(0, 3880 - len(head))] + " …")


def lag_places(recs: list[dict]) -> list[tuple[str, int]]:
    """Места остановок цикла по всем `loop_lag`: «место ×N < lib | …» → {место: выборок} (старый формат без ×N = 1)."""
    c: Counter = Counter()
    for r in recs:
        if r.get("k") == "loop_lag" and r.get("where"):
            for part in str(r["where"]).split(" | "):
                place = part.split(" < ")[0]
                m = re.search(r" ×(\d+)$", place)
                c[place[:m.start()] if m else place] += int(m.group(1)) if m else 1
    return c.most_common(3)


async def run(a: argparse.Namespace) -> int:
    cfg = cfgmod.load(a.network, a.env)
    st = audit_store.Store(cfg.data_dir / "audit.sqlite")
    try:
        from_block = a.from_block
        cov = await audit_store.coverage(st, from_block) if from_block else {}
        rounds = await audit_store.report(st, from_block, limit=8) if from_block else "—"
    finally:
        await st.close()
    h = health(journal_records(cfg.data_dir / "journal", a.since))
    extra: list[str] = []
    ej = cfg.data_dir / "morpho" / "journal"
    if ej.exists():
        erecs = journal_records(ej, a.since)
        match = None
        if from_block:
            st = audit_store.Store(cfg.data_dir / "audit.sqlite")
            try:
                liqs = await st.query("SELECT * FROM liqs WHERE block >= ?", (from_block,))
                dual = {r["agg"] for r in await st.query("SELECT DISTINCT agg FROM rounds WHERE kind = 'dual'")}
            finally:
                await st.close()
            match = m1_match([r for r in erecs if r.get("k") == "m1_plan"], liqs, dual, cfg.m1.max_blocks,
                             cfg.m1.adv_max_blocks)
        eu = unit_stats("le2-morpho") if a.unit else {}
        extra = m1_lines(erecs, match) + engine_lines(erecs, eu)
    txt = render(a.since, cov, rounds, h, unit_stats(a.unit), extra)
    out = cfg.data_dir / "runs" / f"shadow_report_{time.strftime('%Y%m%d_%H%M', time.gmtime())}.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(txt + "\n\n" + json.dumps(h, ensure_ascii=False, indent=1) + "\n")
    print(txt)
    if not a.dry:
        tg = TG(cfg.tg_token, cfg.tg_chat, prefix=f"[{cfg.server}] " if cfg.server else "")
        ok = await tg.send_now(txt[:4000])
        await tg.close()
        if not ok:
            print(f"⚠ пуш в TG не ушёл — итог только в {out}")
            return 3
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None)
    ap.add_argument("--since", type=float, required=True, help="unix-время начала тени")
    ap.add_argument("--from-block", type=int, required=True, help="блок начала тени (покрытие ликвидаций с него)")
    ap.add_argument("--unit", default="le2-base")
    ap.add_argument("--dry", action="store_true")
    raise SystemExit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
