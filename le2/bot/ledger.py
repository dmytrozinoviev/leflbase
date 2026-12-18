"""Учёт для бота (17.12): журналы процессов → деньги по суткам Турции, выстрелы, тень M1 против ликвидаций рынка.

Деньги — по квитанциям наших tx (журнал движка `vt_landed`): M1 = поступления owner в tx (`gain_eth`, переводы
токенов owner Lite V3 по ценам пулов движка) − газ L2+L1; откат — только газ; «прочее» — газ остальных наших tx (проба
порога, отмены). ETH → $ — по курсу ETH/USD Chainlink на тот день (наблюдатель пишет его раз в час в
data/eth_usd.json). Тень (👻) — модель: ликвидации рынка на фидах Dual (аудитор, `audit_liq`) против планов M1
(`m1_plan`): стоял ли план и была ли наша ставка выше ставки победителя (вне Atlas). Это не деньги, а оценка.
Журналы читаются хвостом (смещение по файлу): после первого чтения — только новые строки."""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from pathlib import Path

from bot.fmt import day_start, tr_day

LONG = ("vt_landed", "vt_revert", "vt_cancel", "vt_preempt", "vt_expired", "vt_foreign_nonce", "audit_liq",
        "m1_quarantine", "m1_pause", "restart", "start", "zone", "tg_action", "m1_plan")
SHORT = ("m1_sim", "m1_sim_fail", "m1_eval", "m1_vskip", "loop_lag", "heartbeat", "vt_skip", "vt_no_funds",
         "task_died", "watchdog", "feed_gap", "book_stale", "audit_missed", "clock_alarm", "listener_error",
         "tg_bot_error", "m1_error", "vt_tick_error", "pool_drift", "bot_state_error", "vt_settle_stuck",
         "feed_bad_chain", "m1_not_operator", "m1_operator_unread", "book_gap", "feed_layout_bad", "census_error")
SHORT_S = 3 * 86400
# ревью 18.12: тень и зона (много записей в пролив) — в памяти 62 дня (хватает «30 дн» и тени за 2 мес), деньги и
# события выстрелов — всегда; чистка — не чаще раза в PRUNE_S (раньше — список пересобирался на каждом опросе)
MID = frozenset({"m1_plan", "audit_liq", "zone"})
MID_S = 62 * 86400
PRUNE_S = 600.0
M1_KEY = "m1:"


class Tail:
    """Записи журнала-папки нужных видов: долгие — все, короткие — за SHORT_S.

    Выжимка на диске (`ckpt`, ревью 18.12): смещения по файлам журнала + отобранные записи — раз в PRUNE_S и после
    первого чтения. Старт берёт её и дочитывает журналы с сохранённых мест, а не с начала (раньше — все журналы целиком,
    время и память росли со сроком жизни); деньги переживают и удаление старых журналов. Файл журнала короче своего
    смещения (подменён) или выжимка не читается — полное чтение, как раньше."""

    def __init__(self, folder: Path, kinds=LONG + SHORT, ckpt: Path | None = None):
        self.folder, self.kinds, self.ckpt = folder, set(kinds), ckpt
        self.need = tuple(f'"k":"{k}"' for k in self.kinds)
        self.off: dict[str, int] = {}
        self.recs: list[dict] = []
        self.t_poll = 0.0
        self.t_prune = 0.0
        self.lock = threading.Lock()
        self.primed = False                             # до первого чтения в потоке (`prime`) цикл журнал не читает

    def poll(self, every_s: float = 2.0) -> list[dict]:
        """Новые строки журнала. Чтение уже идёт (первое — в потоке, `prime`) — отдаём что есть, цикл не ждёт."""
        if not self.primed or time.time() - self.t_poll < every_s or not self.lock.acquire(blocking=False):
            return self.recs
        try:
            self.t_poll = time.time()
            if self.folder.exists():
                self._read()
        finally:
            self.lock.release()
        return self.recs

    def _load_ckpt(self) -> None:
        if self.ckpt is None:
            return
        try:
            d = json.loads(self.ckpt.read_text(encoding="utf-8"))
            if d.get("kinds") != sorted(self.kinds):    # набор видов сменился — история нового вида только в журналах
                return
            off, recs = {str(k): int(v) for k, v in d["off"].items()}, list(d["recs"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return
        for name, pos in off.items():                   # подменённый (укороченный) журнал — выжимке не верим
            f = self.folder / name
            if f.exists() and f.stat().st_size < pos:
                return
        self.off, self.recs = off, recs

    def _save_ckpt(self) -> float:
        """Запись выжимки — в потоке (`save`, `prime`), не в цикле событий: json.dumps растёт со сроком жизни. мс."""
        if self.ckpt is None:
            return 0.0
        t0 = time.perf_counter()
        with self.lock:                                 # согласованная пара: смещения и записи одного чтения
            self.off = {k: v for k, v in self.off.items() if (self.folder / k).exists()}   # удалённые журналы
            snap = {"kinds": sorted(self.kinds), "off": dict(self.off), "recs": list(self.recs)}
        try:
            tmp = self.ckpt.with_name(self.ckpt.name + ".tmp")
            tmp.write_text(json.dumps(snap, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.ckpt)
        except (OSError, ValueError):
            pass                                        # не записали — в следующий раз; старт тогда читает дольше
        return (time.perf_counter() - t0) * 1000

    async def save(self) -> float:
        """Выжимка на диск в потоке (раз в PRUNE_S из `digest_loop`). мс."""
        import asyncio
        return await asyncio.to_thread(self._save_ckpt)

    def _read(self) -> None:
        for f in sorted(self.folder.glob("journal-*.jsonl")):
            pos = self.off.get(f.name, 0)
            if f.stat().st_size <= pos:
                continue
            with f.open("rb") as fh:
                fh.seek(pos)
                data = fh.read()
            end = data.rfind(b"\n") + 1                  # оборванную последнюю строку — в следующий раз
            self.off[f.name] = pos + end
            for line in data[:end].decode("utf-8", "replace").splitlines():
                if not any(n in line for n in self.need):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("k") in self.kinds:
                    self.recs.append(r)
        now = time.time()
        if now - self.t_prune >= PRUNE_S:
            self.t_prune = now
            cut, mid = now - SHORT_S, now - MID_S
            self.recs = [r for r in self.recs
                         if (r.get("k") in LONG and r.get("k") not in MID) or r.get("t", 0) >= (mid if r.get("k") in MID else cut)]

    async def prime(self) -> None:
        """Первое (долгое) чтение всего журнала — в потоке, не в цикле событий."""
        import asyncio

        def first() -> None:
            with self.lock:
                self._load_ckpt()
                if self.folder.exists():
                    self._read()
                self.t_poll, self.primed = time.time(), True
            self._save_ckpt()
        await asyncio.to_thread(first)

    def of(self, *kinds: str, since: float = 0.0) -> list[dict]:
        return [r for r in self.poll() if r.get("k") in kinds and r.get("t", 0) >= since]


def day_bounds(day: str) -> tuple[float, float]:
    t = day_start(day)
    return t, t + 86400


def shot(r: dict) -> dict:
    """vt_landed → {день, вид, чистые ETH}."""
    cost = (r.get("cost_wei") or 0) / 1e18
    key = r.get("key") or ""
    if r.get("status") == 0:
        kind, net = "revert", -cost
    elif key.startswith(M1_KEY):
        kind, net = "m1", (r.get("gain_eth") or 0.0) - cost
    else:
        kind, net = "other", -cost
    return {"day": tr_day(r["t"]), "t": r["t"], "kind": kind, "net": net, "cost": cost, "gain": r.get("gain_eth"),
            "rec": r}


def days(engine: Tail) -> dict[str, dict]:
    """Сутки (Турция) → {m1, revert, other, tot, n, rv} в ETH."""
    out: dict[str, dict] = {}
    for r in engine.of("vt_landed"):
        s = shot(r)
        d = out.setdefault(s["day"], {"m1": 0.0, "revert": 0.0, "other": 0.0, "tot": 0.0, "n": 0, "rv": 0})
        d[s["kind"]] += s["net"]
        d["tot"] += s["net"]
        d["n"] += s["kind"] == "m1"
        d["rv"] += s["kind"] == "revert"
    return out


class Rates:
    """ETH/USD по суткам Турции (Chainlink у наблюдателя): data/eth_usd.json {день: цена}."""

    def __init__(self, path: Path):
        self.path = path
        self.d: dict[str, float] = {}
        try:
            self.d = json.loads(path.read_text())
        except (OSError, ValueError):
            pass

    def put(self, px: float | None) -> None:
        if not px:
            return
        self.d[tr_day(time.time())] = round(px, 2)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.d))
        tmp.replace(self.path)

    def get(self, day: str) -> float | None:
        if day in self.d:
            return self.d[day]
        older = [k for k in self.d if k <= day]
        return self.d[max(older)] if older else (self.d[max(self.d)] if self.d else None)


def m1_match(plans: list[dict], liqs: list[dict], dual_aggs: set[str], max_blocks: int, adv_max: int) -> dict:
    """Ликвидации Morpho против планов M1. План к ликвидации — тот же (рынок, заёмщик), поставлен не позже её блока и
    ещё жив (block0 + окно режима ≥ блока); берётся последний такой. «Впереди» — наша ставка выше ставки победителя
    (только вне Atlas: Atlas платит аукционом, не ставкой tx)."""
    dual_aggs = {a.lower() for a in dual_aggs}
    by = plans_by(plans)
    rows, n_dual = [], 0
    for x in liqs:
        if (x.get("proto") or "morpho") != "morpho":
            continue
        dual = (x.get("agg") or "").lower() in dual_aggs
        n_dual += dual
        rows.append(match_one(x, by, dual, max_blocks, adv_max))
    with_plan = [r for r in rows if r["plan"]]
    return {"liqs": len(rows), "dual": n_dual, "with_plan": len(with_plan), "ahead": sum(r["ahead"] for r in rows),
            "bonus_plan": round(sum(r["bonus_usd"] for r in with_plan)), "bonus_dual": round(sum(
                r["bonus_usd"] for r in rows if r["dual"])), "rows": sorted(rows, key=lambda r: -r["bonus_usd"])}


def plans_by(plans: list[dict]) -> dict[tuple, list[dict]]:
    by: dict[tuple, list[dict]] = {}
    for pl in plans:
        by.setdefault((pl.get("market", "").lower(), pl.get("borrower", "").lower()), []).append(pl)
    return by


def match_one(x: dict, by: dict, dual: bool, max_blocks: int, adv_max: int) -> dict:
    blk = x.get("block") or 0
    key = ((x.get("market") or "").lower(), (x.get("borrower") or "").lower())
    live = [pl for pl in by.get(key, [])
            if pl.get("head", pl.get("block0", 0)) <= blk
            <= pl.get("block0", 0) + (adv_max if pl.get("mode") == "advance" else max_blocks)]
    pl = max(live, key=lambda q: q.get("head", 0)) if live else None
    return {"block": blk, "bonus_usd": x.get("bonus_usd") or 0.0, "atlas": bool(x.get("atlas")), "dual": dual,
            "klass": x.get("klass"), "win_tip": x.get("tip_gwei"), "plan": pl, "liq": x,
            # ревью 18.12: ставки победителя нет в данных — «впереди» не знаем (было: 0 → всегда впереди)
            "ahead": bool(pl and not x.get("atlas") and x.get("tip_gwei") is not None
                          and (pl.get("tip_gwei") or 0) > x["tip_gwei"])}


def shadow_days(liqs: list[dict], plans: list[dict], dual_aggs: set[str], max_blocks: int, adv_max: int) -> dict:
    """👻 сутки → {liq, usd, plan, plan_usd, ahead, ahead_usd, edge_eth} по ликвидациям Morpho на фидах Dual."""
    m = m1_match(plans, liqs, dual_aggs, max_blocks, adv_max)
    out: dict[str, dict] = {}
    t_of = {(x.get("block"), x.get("borrower")): x.get("t", 0) for x in liqs}
    for r in m["rows"]:
        if not r["dual"]:
            continue
        day = tr_day(t_of.get((r["block"], r["liq"].get("borrower")), 0) or time.time())
        d = out.setdefault(day, {"liq": 0, "usd": 0.0, "plan": 0, "plan_usd": 0.0, "ahead": 0, "ahead_usd": 0.0,
                                 "edge_eth": 0.0})
        d["liq"] += 1
        d["usd"] += r["bonus_usd"]
        if r["plan"]:
            d["plan"] += 1
            d["plan_usd"] += r["bonus_usd"]
            d["edge_eth"] += r["plan"].get("edge_eth") or 0.0
        if r["ahead"]:
            d["ahead"] += 1
            d["ahead_usd"] += r["bonus_usd"]
    return out


def pctl(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))]


def reasons(recs: list[dict], top: int = 4) -> list[tuple[str, int]]:
    c = Counter(str(r.get("why") or "?")[:70] for r in recs)
    return c.most_common(top)
