"""Ядро lec: процесс одной сети (S6 + S7, 16.10.2026).

    python main.py --network gnosis            # режим из .env (MODE=live | sim); юнит deploy/lec-gnosis.service

Потоки: книга (по блокам) · голова + 2 опроса pending · обнаружение → выстрел (один исполнитель, по очереди) ·
аудит каждого блока (полнота transmit по AnswerUpdated + сверка с рынком по LiquidationCall, S7) · трекер квитанций
(выстрелы, канарейка, отмена застрявших nonce) · фиды с цепи раз в 60 с · heartbeat раз в час в журнал (TG — раз в LEC_HEARTBEAT_TG_H, деф. 24 ч) · сторож · TG-бот.

Канарейка (S6): на transmit наших фидов без кандидатов HF < 1 — `liquidate` по здоровой позиции с ценой transmit
(δ = 0, ≈ 170k газа): постоянный замер «наша tx в блоке transmit, за ним / до него / позже» — G4 внутри движка.
Бюджет — [canary] budget_xdai_day; не громоздим: пока предыдущая tx не добыта, новую не шлём.

Kill: TG /pause [мин] или файл data/STOP (пока лежит — выстрелов и канареек нет, наблюдение идёт).
Сторож: поток не продвигается дольше порога → TG + выход с кодом 3 → systemd рестарт (урок deadlock le-base 15.10).
Heartbeat = полнота (feedback): transmit в блоках / увидели заранее / канарейка в b0 / отставание книги, а не «я жив».
Тревоги полноты (25.10): каждый час по окну 6 ч — пороги LEC_ALERT_*; TG на переходе в плохо и обратно (не спам).
Суточный пуш остаётся мёртвой рукой: нет его — лежит хост или процесс (сторож тогда сказать не может).
"""
from __future__ import annotations

import argparse
import os
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field

from eth_abi import decode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from adapters.aave_v3 import liquidator as L
from adapters.aave_v3.book import bloom_has
from adapters.aave_v3.canary import shot_for
from adapters.aave_v3.preflight import code_check, setup_todo
from adapters.aave_v3.shot import Shooter
from commands import commands, short, utc
from core import config
from core.journal import Journal
from core.multicall import aggregate
from core.rpc import OK, Pool
from core.sender import Sender
from core.tg import TG
from core.wallet import Operator, require_coincurve
from triggers.chainlink_ocr.live import Live, q

WHY_BACK = 50                                                         # = срок хранения dets
LIQ_CALL = "0x" + keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()
GWEI = 10 ** 9


@dataclass
class Sent:
    """Наша tx в полёте: выстрел / канарейка / отмена застрявшего nonce."""
    kind: str
    tx: str
    nonce: int
    pn: int
    price: int
    t_send: float
    parent_ts: int = 0
    transmits: list[str] = field(default_factory=list)
    user: str = ""
    debt: str = ""
    entry: dict | None = None            # строка /shots или /canary — дописываем исход
    cancelled: bool = False


class Tracker:
    """Квитанции наших tx: место относительно transmit, исход контракта, газ; отмена застрявших (> stuck_s)."""

    def __init__(self, eng: "Engine", stuck_s: float = 60.0):
        self.e = eng
        self.stuck_s = stuck_s
        self.items: dict[str, Sent] = {}
        self.lock = threading.Lock()
        self.spent: deque = deque()                                 # (t, xDAI) — 24 ч
        self.canary = Counter()                                     # место канарейки
        self.t_tick = time.monotonic()

    def add(self, s: Sent) -> None:
        with self.lock:
            self.items[s.tx] = s

    def outstanding(self) -> int:
        with self.lock:
            return sum(1 for s in self.items.values() if s.kind != "cancel")

    def spent_24h(self) -> float:
        lim = time.time() - 86400
        while self.spent and self.spent[0][0] < lim:
            self.spent.popleft()
        return sum(x for _, x in self.spent)

    def _receipt(self, h: str) -> dict | None:
        r = self.e.read.call("eth_getTransactionReceipt", [h])
        return r.value if r.status == OK and r.value else None

    def _place(self, s: Sent, rc: dict) -> tuple[str, dict]:
        """Место нашей tx относительно transmit группы (первый добытый из них)."""
        blk, idx = int(rc["blockNumber"], 16), int(rc["transactionIndex"], 16)
        info = {"blk": blk, "idx": idx}
        for th in s.transmits:
            tr = self._receipt(th)
            if tr is None:
                continue
            tb, ti = int(tr["blockNumber"], 16), int(tr["transactionIndex"], 16)
            info.update(tr_blk=tb, tr_idx=ti)
            if blk == tb:
                return ("b0_after" if idx > ti else "b0_before"), info
            return (f"late+{blk - tb}" if blk > tb else "before_block"), info
        return "no_transmit", info

    def step(self) -> None:
        with self.lock:
            items = list(self.items.values())
        for s in items:
            rc = self._receipt(s.tx)
            if rc is None:
                age = time.time() - s.t_send
                if s.kind == "cancel":
                    if age > 300:
                        self.e.log(f"отмена nonce {s.nonce} {s.tx[:12]} не добыта 5 мин — снимаю с трекинга")
                        self.e.alert(f"⚠️ отмена nonce {s.nonce} не добыта 5 мин — проверить оператора")
                        self._drop(s)
                elif age > self.stuck_s and not s.cancelled:
                    self._cancel(s)
                continue
            if s.transmits and s.kind != "cancel":
                # transmit мог ещё не дойти до узла чтения — подождём, но не дольше stuck_s
                place, info = self._place(s, rc)
                if place == "no_transmit" and time.time() - s.t_send < self.stuck_s:
                    continue
            else:
                place, info = "—", {"blk": int(rc["blockNumber"], 16), "idx": int(rc["transactionIndex"], 16)}
            self._resolve(s, rc, place, info)

    def _drop(self, s: Sent) -> None:
        with self.lock:
            self.items.pop(s.tx, None)

    def _resolve(self, s: Sent, rc: dict, place: str, info: dict) -> None:
        self._drop(s)
        gu = int(rc["gasUsed"], 16)
        eff = int(rc.get("effectiveGasPrice") or hex(s.price), 16)
        cost = gu * eff / 1e18
        self.spent.append((time.time(), cost))
        status = int(rc["status"], 16)
        ev = L.parse_logs(rc.get("logs") or [], self.e.net.liquidator) if self.e.net.liquidator else {}
        res = {"status": status, "place": place, "gas": gu, "cost": round(cost, 8), **info}
        if "skipped" in ev:
            res["skipped"] = ev["skipped"]
        if "liquidated" in ev:
            seized, repaid, profit = ev["liquidated"]
            res["profit"] = profit
            res["profit_usd"] = round(self.e.usd_of(s.debt, profit), 2)
        if s.entry is not None:
            s.entry.update(res)
        self.e.journal.write("receipt", role=s.kind, tx=s.tx, nonce=s.nonce, pn=s.pn, user=s.user,
                             send_phase=round(s.t_send - s.parent_ts, 3) if s.parent_ts else None, **res)
        if s.kind == "canary":
            self.canary[place] += 1
            ok = status == 1 and res.get("skipped") == "healthy"
            self.e.log(f"канарейка {s.tx[:12]} → блок {info['blk']:,} #{info['idx']}: {place}, "
                       f"{'AaveSkipped(healthy)' if ok else 'НЕ ТОТ ИСХОД ' + str(res)}, газ {gu:,}, {cost:.6f} xDAI")
            if not ok:
                self.e.alert(f"⚠️ канарейка {s.tx[:12]}: status {status}, исход {res.get('skipped')} — путь "
                             f"оператор → контракт сломан? блок {info['blk']:,}")
            elif place in ("b0_before", "before_block"):          # разово — норма (пропозер по приходу, 17.10);
                self.e.log(f"⚠️ канарейка встала ДО transmit ({place}, блок {info['blk']:,} #{info['idx']} vs "
                             f"transmit #{info.get('tr_idx')}) — выстрел так получил бы SKIP_HEALTHY")
        elif s.kind == "shot":
            if "liquidated" in ev:
                self.e.alert(f"🎯 ВЗЯЛИ {short(s.user)} блок {info['blk']:,} ({place}): профит "
                             f"${res['profit_usd']:,.2f} → владельцу; газ {gu:,} = {cost:.5f} xDAI; tx {s.tx}")
            else:
                why = res.get("skipped") or ("реверт" if status == 0 else "без события")
                self.e.alert(f"✗ выстрел {short(s.user)} блок {info['blk']:,} ({place}): {why}; газ {gu:,} = "
                             f"{cost:.5f} xDAI; tx {s.tx}")
        else:
            self.e.log(f"отмена nonce {s.nonce} добыта, блок {info['blk']:,}")

    def _cancel(self, s: Sent) -> None:
        """Не добыта за stuck_s: deadline (ts + 10 с) истёк — исход контракта уже SKIP, а nonce держит очередь.
        Перекрываем пустой tx себе с той же nonce и ценой ×2 (≥ 2 gwei)."""
        e = self.e
        s.cancelled = True
        r = e.read.nonce(e.op.address, "latest")
        if r.status == OK and r.value > s.nonce:
            e.log(f"{s.kind} {s.tx[:12]}: nonce {s.nonce} уже занят в цепи (квитанции нет у узла) — снимаю")
            self._drop(s)
            return
        price = max(2 * s.price, 2 * GWEI)
        raw, h = e.op.sign(to=e.op.address, nonce=s.nonce, gas=21_000, max_fee=price, max_prio=price)
        rep = e.sender.broadcast(raw)
        e.log(f"{s.kind} {s.tx[:12]} не добыта {self.stuck_s:.0f} с → отмена nonce {s.nonce} {h[:12]} "
              f"({price / GWEI:.2f} gwei): {'принята' if rep.ok else 'НЕ ПРИНЯТА'}")
        e.journal.write("cancel", of=s.tx, role=s.kind, nonce=s.nonce, tx=h, price=price, send=rep.summary())
        if s.entry is not None:
            s.entry["place"] = "застряла → отмена"
        if s.kind == "canary":
            self.canary["stuck"] += 1
        self._drop(s)
        if rep.ok:
            self.add(Sent("cancel", h, s.nonce, s.pn, price, time.time()))

    def loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.t_tick = time.monotonic()
            try:
                self.step()
            except Exception as ex:                                  # noqa: BLE001
                self.e.err("трекер", ex)
            stop.wait(1.0)


class Engine(Live):
    """Live (S3: книга, pending, обнаружение, аудит, фиды) + выстрел + канарейка + сверка + heartbeat + сторож."""

    def __init__(self, net: config.Net, journal: Journal, log, tg: TG | None):
        super().__init__(net, journal, log, tg)
        self.watch.shadow = None                                    # тень — только приёмка S3
        self.send_pool = Pool(net.rpc_send, "send", timeout=5)
        self.sender = Sender(self.send_pool, timeout=1.5)
        self.op = Operator(net.operator_key, net.chain_id) if net.operator_key else None
        self.shooter = Shooter(net, self.book, self.op, self.sender, journal=journal, log=log, tg=None)
        self.tracker = Tracker(self)
        self.book.on_price = self._on_price                         # отказ цены резерва → TG (17.10)
        c = net.env
        self.canary_every = int(c.get("LEC_CANARY_EVERY", 1))      # каждый K-й transmit без кандидатов; 0 = выкл
        self.canary_budget = float(c.get("LEC_CANARY_BUDGET_XDAI", 0.05))
        self.canary_gas = 400_000
        self.canary_user = ""
        self.min_balance = float(c.get("LEC_MIN_BALANCE_XDAI", 0.3))
        self.hb_tg_h = float(c.get("LEC_HEARTBEAT_TG_H", 24))      # пуш heartbeat в TG раз в N ч (журнал — каждый час)
        self.alert_win_h = float(c.get("LEC_ALERT_WINDOW_H", 6))   # окно порогов полноты
        self.alert_seen_min = float(c.get("LEC_ALERT_SEEN_MIN", 0.8))      # все OCR увидели заранее (норма 96%)
        self.alert_canary_min = float(c.get("LEC_ALERT_CANARY_B0_MIN", 0.6))  # канарейка b0_after (норма 86%)
        self.alert_lag = int(c.get("LEC_ALERT_BOOK_LAG", 10))      # отставание книги, блоков
        self.bad: dict[str, str] = {}                               # активные тревоги полноты: ключ → текст
        self.stop_file = config.ROOT / "data" / "STOP"
        self.paused_until = 0.0                                     # time.time(); inf = до /resume
        self.n_quiet = 0
        self.t_start = time.time()
        self.balance = None
        self.shots: deque = deque(maxlen=50)
        self.canaries: deque = deque(maxlen=100)    # ≈ 37 за сутки — хватает на 24 ч
        self.liqs: deque = deque(maxlen=300)
        self.errors: deque = deque(maxlen=30)
        self.n_err = 0
        self.live_block = ""                                        # причина, почему live недоступен
        self.stop = threading.Event()
        self._liq_buf = None
        self.prog: dict[str, tuple[float, object]] = {}             # поток → (monotonic, значение счётчика)

    # ── служебное ───────────────────────────────────────────────────────────────────────────────
    def alert(self, msg: str) -> None:
        self.log(msg)
        if self.tg:
            self.tg.send(msg)

    def err(self, where: str, ex: Exception) -> None:
        self.n_err += 1
        self.errors.append((time.time(), where, f"{type(ex).__name__}: {str(ex)[:200]}"))
        self.log(f"{where}: {type(ex).__name__}: {str(ex)[:200]}")

    @property
    def live(self) -> bool:
        return self.shooter.live

    def paused(self) -> str:
        if self.stop_file.exists():
            return "файл data/STOP"
        if time.time() < self.paused_until:
            return "до /resume" if self.paused_until == float("inf") else f"до {utc(self.paused_until)} UTC"
        return ""

    def usd_of(self, asset: str, amt: int) -> float:
        r = self.book.reserves.get((asset or "").lower())
        px = self.book.prices.get((asset or "").lower(), 0)
        return amt * px / 10 ** r.decimals / self.book.base_unit if r and px else 0.0

    def sym(self, asset: str) -> str:
        r = self.book.reserves.get((asset or "").lower())
        return r.symbol if r else short(asset)

    def ensure_nonce(self) -> None:
        if self.op is not None and self.op.peek_nonce() is None:
            self.op.sync_nonce(self.send_pool, self.read)

    # ── проверка перед live ───────────────────────────────────────────────────────────────────────
    def check_live(self) -> str:
        """'' — можно live; иначе причина (движок тогда работает как sim, TG-тревога)."""
        n = self.net
        if n.mode != "live":
            return "MODE=sim"
        if not n.liquidator:
            return "нет [contract] liquidator в network.toml"
        if self.op is None:
            return "нет OPERATOR_KEY"
        try:
            ok, msg = code_check(n, self.read, n.liquidator)
            if not ok:
                return f"код контракта: {msg}"
            todo = setup_todo(n, self.read, n.liquidator, self.op.address)
        except Exception as ex:                                      # noqa: BLE001 — сбой проверки ≠ «можно»
            return f"проверка контракта не прошла: {type(ex).__name__}: {str(ex)[:120]}"
        if todo:
            return f"контракт не настроен: {len(todo)} TODO ({todo[0][:80]})"
        return ""

    # ── обнаружение → выстрел / канарейка ───────────────────────────────────────────────────────────
    def _on_transmits(self, pn, parent_ts, grp, t_seen):
        d = self.det.detect(pn, parent_ts, grp, t_seen)             # при HF < 1 → self._hits(d) синхронно
        self.dets[pn] = d
        self.all_dets.append(d)
        for k in [k for k in self.dets if k < pn - 50]:
            self.dets.pop(k, None)
        if len(self.all_dets) > 5000:
            del self.all_dets[:1000]
        if not d.hits and not d.err:
            try:
                self._canary(d, parent_ts)
            except Exception as ex:                                  # noqa: BLE001
                self.err("канарейка", ex)
        try:
            self.det.verify(d)                                       # S8: eth_call после решения; пропуски → выстрел
        except Exception as ex:                                      # noqa: BLE001
            self.err("сверка лок/пул", ex)

    def _on_price(self, gone: str, back: str) -> None:
        if gone:
            self.alert(f"⚠️ AaveOracle: нет цены {gone} — позиции с ним не пересчитываются и не стреляются (пул тоже "
                       f"ревертит); остальная книга работает")
        if back:
            self.alert(f"✅ AaveOracle: цена {back} вернулась")

    def _hits(self, d):
        txt = "; ".join(f"{short(h.user)} HF {h.hf / H.WAD:.4f} долг ${self.book.usd(h.debt_base):,.0f}"
                        for h in d.hits[:5])
        p = self.paused()
        if p:
            self.alert(f"⏸ HF < 1 под transmit → блок {d.pn:,} ({len(d.hits)}): {txt} — ПАУЗА ({p}), не стреляем")
            self.journal.write("paused_hits", pn=d.pn, users=[h.user for h in d.hits], why=p)
            return
        self.log(f"🎯 HF < 1 под transmit → блок {d.pn:,}: {txt}")
        try:
            self.ensure_nonce()
            outs = self.shooter.on_detection(d)
        except Exception as ex:                                      # noqa: BLE001
            self.err("выстрел", ex)
            self.alert(f"🛑 выстрел блок {d.pn:,}: {type(ex).__name__}: {str(ex)[:200]}")
            return
        for o in outs:
            b = o.best
            e = {"t": time.time(), "pn": d.pn, "user": o.user, "verdict": o.verdict, "blind": o.blind,
                 "pair": f"{b.plan.coll_sym}/{b.plan.debt_sym}" if b else "", "usd": round(b.usd, 2) if b else 0.0,
                 "route": b.route.label if b else "", "tx": o.tx, "sent": o.sent, "ms": round(o.ms_total),
                 "live": self.live}
            self.shots.append(e)
            if b is not None:
                lvl = "🎯 выстрел" if o.sent else ("🧪 выстрел (sim)" if not o.tx else "✗ выстрел НЕ ПРИНЯТ")
                self.alert(f"{lvl} {short(o.user)} блок {d.pn:,}: {e['pair']} {e['route']}, профит сим "
                           f"${b.usd:,.2f}{' ВСЛЕПУЮ' if o.blind else ''}; газ {o.gas:,} × {o.price / GWEI:.3f} gwei; "
                           f"увидели → решение {o.ms_total:.0f} мс" + (f"; tx {o.tx}" if o.tx else ""))
            elif o.verdict not in ("dup",):
                self.alert(f"✗ HF < 1 {short(o.user)} блок {d.pn:,}: {o.verdict} (вариантов {len(o.sims)})")
            if o.sent:
                self.tracker.add(Sent("shot", o.tx, o.nonce, d.pn, o.price, time.time(), d.ts - int(self.net.block_s),
                                      [t.hash for t in d.transmits], o.user, b.plan.debt if b else "", e))

    def pick_canary_user(self) -> str:
        """Здоровая позиция с наименьшим числом резервов (газ precheck), среди них крупнейший долг, HF ≥ 1.1."""
        best = None
        with self.book._lock:
            for p in self.book.positions.values():
                if p.hf < int(1.1 * H.WAD) or not p.debt_base:
                    continue
                key = (-bin(p.user_cfg).count("1"), p.debt_base)
                if best is None or key > best[0]:
                    best = (key, p.user)
        self.canary_user = L.cs(best[1]) if best else ""
        return self.canary_user

    def _canary(self, d, parent_ts: int) -> None:
        if not self.live or not self.canary_every or self.paused():
            return
        self.n_quiet += 1
        if self.n_quiet % self.canary_every:
            return
        if self.tracker.outstanding():
            self.journal.write("canary_skip", pn=d.pn, why="предыдущая tx не добыта")
            return
        if self.tracker.spent_24h() >= self.canary_budget:
            self.journal.write("canary_skip", pn=d.pn, why="бюджет суток")
            return
        price = min((t.price for t in d.transmits), default=0)
        user = self.canary_user or self.pick_canary_user()
        if not price or not user:
            return
        pos = self.book.positions.get(user.lower()) or self.book.positions.get(user)
        if pos is not None and pos.hf < int(1.1 * H.WAD):
            user = self.pick_canary_user()
        self.ensure_nonce()
        shot = shot_for(self.net, user, deadline=d.ts + 10)
        nonce = self.op.take_nonce()
        raw, h = self.op.sign(to=self.net.liquidator, data=shot.calldata(), nonce=nonce, gas=self.canary_gas,
                              max_fee=price, max_prio=price)
        rep = self.sender.broadcast(raw)
        if rep.nonce_too_low:
            self.op.reset_nonce()
        e = {"t": time.time(), "pn": d.pn, "tx": h, "price": price, "ok": rep.ok, "ack_ms": rep.first_ack_ms,
             "phase": round(rep.t_send - parent_ts, 3), "ms": round((rep.t_send - d.t_seen) * 1000),
             "feeds": "+".join(self.net.feeds.get(t.aggregator, "?") for t in d.transmits)}
        self.canaries.append(e)
        self.journal.write("canary", **e, user=user, nonce=nonce, send=rep.summary())
        if rep.ok:
            self.tracker.add(Sent("canary", h, nonce, d.pn, price, rep.t_send, parent_ts,
                                  [t.hash for t in d.transmits], user, "", e))
        else:
            self.log(f"канарейка {h[:12]}: ни один узел не принял {rep.summary()['nodes']}")

    # ── аудит блока: + сверка с рынком (S7) ─────────────────────────────────────────────────────────
    def _block_answers(self, hdr):
        self._liq_buf = self._block_liqs(hdr)                       # сбой → исключение → блок повторится целиком
        return super()._block_answers(hdr)

    def _block_liqs(self, hdr) -> list[dict]:
        flt = {"blockHash": hdr["hash"], "address": self.net.aave_pool, "topics": [LIQ_CALL]}
        self._liq_base = int(hdr.get("baseFeePerGas") or "0x0", 16)   # ставка победителя = чаевые сверх базы
        r = self.logs.call("eth_getLogs", [flt])
        if not r.ok:
            raise RuntimeError(f"getLogs LiquidationCall: {r.error[:100]}")
        if r.value or not bloom_has(hdr["logsBloom"], LIQ_CALL):
            return r.value
        oks = [x for x in self.logs.call_all("eth_getLogs", [flt]) if x.ok]
        if not oks:
            raise RuntimeError("getLogs LiquidationCall: все узлы сбой при блуме")
        return max(oks, key=lambda x: len(x.value)).value

    def audit_block(self, n: int) -> bool:
        self._liq_buf = None
        k = len(self.answers)
        ok = super().audit_block(n)
        if not ok:
            return False
        now = time.time()
        for a in self.answers[k:]:
            a["t"] = now
        if len(self.answers) > 30000:
            del self.answers[:10000]
        for lg in self._liq_buf or []:
            try:
                self._reconcile(n, lg)
            except Exception as ex:                                  # noqa: BLE001 — сверка не держит аудит
                self.err(f"сверка {n:,}", ex)
        return True

    def _reconcile(self, n: int, lg: dict) -> None:
        coll, debt, user = ("0x" + t[-40:] for t in lg["topics"][1:4])
        cover, seized, liq_addr, _ = decode(["uint256", "uint256", "address", "bool"], bytes.fromhex(lg["data"][2:]))
        txh = lg["transactionHash"]
        ours = bool(self.net.liquidator) and liq_addr.lower() == self.net.liquidator.lower()
        px = aggregate(self.read, self.net.multicall3, [(self.net.aave_oracle, H.enc_price(a)) for a in (coll, debt)], n)
        rc, rd = self.book.reserves.get(coll.lower()), self.book.reserves.get(debt.lower())
        cu = seized * H.u256(px[0]) / 10 ** rc.decimals / self.book.base_unit if rc and px[0] else 0.0
        du = cover * H.u256(px[1]) / 10 ** rd.decimals / self.book.base_unit if rd and px[1] else 0.0
        rt = self.read.call("eth_getTransactionByHash", [txh])
        tx = rt.value if rt.ok and rt.value else {}                  # сбой ≠ «отправитель пуст, ставка −база»
        base = getattr(self, "_liq_base", 0)
        if not tx:
            gp = None
        elif tx.get("maxPriorityFeePerGas"):                         # чаевые фактические: min(prio, maxFee − база)
            gp = min(int(tx["maxPriorityFeePerGas"], 16), int(tx["maxFeePerGas"], 16) - base)
        else:
            gp = int(tx.get("gasPrice") or "0x0", 16) - base
        b0 = any(a["blk"] == n and a["ours"] for a in self.answers[-200:])
        why = self._why(n, user.lower(), b0) if not ours else "мы"
        rec = {"t": time.time(), "blk": n, "tx": txh, "user": user, "coll": rc.symbol if rc else coll,
               "debt": rd.symbol if rd else debt, "coll_usd": round(cu, 2), "debt_usd": round(du, 2),
               "premium": round(cu - du, 2), "liquidator": liq_addr, "sender": tx.get("from"), "ours": ours,
               "idx": int(lg["transactionIndex"], 16), "gwei": round(gp / GWEI, 3) if gp is not None else None,
               "b0": b0, "why": why}
        self.liqs.append(rec)
        self.journal.write("market_liq", **rec)
        if not ours and rec["premium"] >= 5:
            self.alert(f"🕳 пропуск: {short(user)} {rec['coll']}→{rec['debt']} ${du:,.0f} (премия ≈ ${rec['premium']:,.0f}) "
                       f"блок {n:,} #{rec['idx']} — взял {short(tx.get('from')) if tx else '?'} @ "
                       f"{rec['gwei'] if rec['gwei'] is not None else '?'} gwei"
                       f"{' в блоке transmit' if b0 else ''}; у нас: {why}")

    def _why(self, n: int, user: str, b0: bool) -> str:
        # окно = срок хранения dets (50 блоков ≈ 4 мин): R1y — 32 / 204 ликвидации через 6–300 блоков после transmit
        for pn in range(n, n - WHY_BACK - 1, -1):
            tag = self.shooter.fired.get((pn, user)) or self.shooter.fired.get((pn, L.cs(user)))
            if tag:
                return f"стреляли в блок {pn:,} ({'sim' if tag == 'sim' else tag[:12]})"
        for e in reversed(self.shots):
            if e["user"].lower() == user and n - WHY_BACK <= e["pn"] <= n:
                return f"HF < 1 видели (блок {e['pn']:,}), выстрела нет: {e['verdict']}"
        p = self.paused()
        if p:
            return f"пауза ({p})"
        # обнаружение по transmit в блоке ликвидации или раньше (R1y: 85% премии берут в N + 1 после transmit)
        for pn in range(n, n - WHY_BACK - 1, -1):
            d = self.dets.get(pn)
            if d is None:
                continue
            at = "" if pn == n else f" (transmit блок {pn:,})"
            if d.err:
                return f"сбой обнаружения{at}: {d.err[:80]}"
            for u, h in d.hf_pred.items():
                if u.lower() == user:
                    return f"HF_прог {h / H.WAD:.4f} ≥ 1{at}"
            return f"не кандидат книги{at} (HF ≥ 1.25 / долг < $20 / нет в книге)"
        if b0:
            return "transmit в блоке есть, в pending не видели"
        pos = self.book.positions.get(user) or self.book.positions.get(L.cs(user))
        return ("без transmit в блоке (N+1 / проценты)"
                + (f"; в книге HF {pos.hf_f:.4f}" if pos is not None else "; нет в книге"))

    # ── heartbeat, баланс, сторож ────────────────────────────────────────────────────────────────
    def refresh_balance(self) -> None:
        if self.op is None:
            return
        r = self.read.balance(self.op.address)
        if r.status == OK:
            self.balance = r.value / 1e18
            if self.live and self.balance < self.min_balance:
                self.alert(f"⚠️ баланс оператора {self.balance:.4f} xDAI < {self.min_balance} — пополнить "
                           f"{self.op.address} (выстрел в крах до 0.4 xDAI)")

    def hour_stats(self, hours: float = 1.0) -> dict:
        lim = time.time() - hours * 3600
        A = [a for a in self.answers if a.get("t", 0) >= lim and a["ours"]]
        AL = [a for a in self.answers if a.get("t", 0) >= lim and a["cls"] in ("ours", "ocr")]
        D = [d for d in self.all_dets if d.t_seen >= lim]
        C = [c for c in self.canaries if c["t"] >= lim]
        CP = Counter(c.get("place", "в полёте") for c in C)
        Lq = [x for x in self.liqs if x["t"] >= lim]
        return {"ours": len(A), "ours_found": sum(a["found"] for a in A), "all": len(AL),
                "all_found": sum(a["found"] for a in AL), "dets": len(D), "det_err": sum(1 for d in D if d.err),
                "hits": sum(len(d.hits) for d in D), "ms_p50": q([d.ms_total for d in D], .5),
                "local": sum(1 for d in D if d.mode == "local"),
                "ms_local_p50": q([d.ms_local for d in D if d.mode == "local"], .5),
                "ms_call_p50": q([d.ms_call for d in D if d.ms_call], .5),
                "local_err_max": max((d.local_err for d in D if d.local_err is not None), default=None),
                "local_miss": sum(len(d.local_miss) for d in D), "local_fp": sum(len(d.local_fp) for d in D),
                "canary": len(C), "canary_place": dict(CP), "liqs": len(Lq), "liqs_ours": sum(x["ours"] for x in Lq),
                "liq_premium": round(sum(x["premium"] for x in Lq if not x["ours"]), 2)}

    def heartbeat(self, hours: float = 1.0, write: bool = True) -> str:
        s = self.hour_stats(hours)
        head = self.watch.heads and max(self.watch.heads) or 0
        cp = s["canary_place"]
        span = "час" if hours == 1 else f"{hours:g} ч"
        txt = (f"💓 {span}: наши transmit в блоках {s['ours']}, увидели заранее {s['ours_found']}; все OCR "
               f"{s['all_found']}/{s['all']}; обнаружений {s['dets']} (сбоев {s['det_err']}, HF<1 {s['hits']}), "
               f"увидели → список p50 {s['ms_p50']:.0f} мс (локально {s['local']}/{s['dets']}, лок p50 "
               f"{s['ms_local_p50']:.1f} мс, eth_call p50 {s['ms_call_p50']:.0f} мс, Δ лок/пул "
               f"{s['local_err_max'] if s['local_err_max'] is not None else '—'}, пропуски лок {s['local_miss']})\n"
               f"канарейка: {s['canary']} — в блоке transmit за ним {cp.get('b0_after', 0)}, до него "
               f"{cp.get('b0_before', 0) + cp.get('before_block', 0)}, позже "
               f"{sum(v for k, v in cp.items() if k.startswith('late'))}, застряла {cp.get('застряла → отмена', 0)}\n"
               f"книга: блок {self.book.block:,} (голова {head:,}, отставание {max(0, head - self.book.block)}), "
               f"пропущено {self.book.skipped()}, аудит до {getattr(self, 'audited_to', 0):,}; кандидатов "
               f"{len(self.book.candidates())}"
               + (f"; ⚠️ без цены: {len(self.book.unpriced)} резерв., {len(self.book.stale_users)} заёмщ."
                  if self.book.unpriced or self.book.stale_users else "") + "\n"
               f"рынок: ликвидаций {s['liqs']} (наших {s['liqs_ours']}, чужая премия ${s['liq_premium']:,.0f}); "
               f"режим {'LIVE' if self.live else 'SIM'}{' ⏸ ' + self.paused() if self.paused() else ''}; "
               f"оператор {self.balance if self.balance is not None else '?'} xDAI, газ 24ч "
               f"{self.tracker.spent_24h():.5f} xDAI; ошибок {self.n_err}")
        if not write:
            return txt
        self.journal.write("heartbeat", **s, book=self.book.block, head=head, skipped=self.book.skipped(),
                           balance=self.balance, spent_24h=self.tracker.spent_24h(), errors=self.n_err,
                           unpriced=sorted(self.book.unpriced), stale_users=len(self.book.stale_users),
                           live=self.live)
        return txt

    def health(self) -> dict[str, str]:
        """Тревоги полноты по окну alert_win_h: ключ → текст. Малые выборки не судим (шум, а не деградация)."""
        s = self.hour_stats(self.alert_win_h)
        w = f"{self.alert_win_h:g} ч"
        bad = {}
        if s["all"] == 0:
            bad["ocr"] = f"за {w} ни одного OCR transmit в блоках — аудит/логи слепы?"
        elif s["all"] >= 10 and s["all_found"] / s["all"] < self.alert_seen_min:
            bad["ocr"] = (f"увидели заранее {s['all_found']}/{s['all']} OCR за {w} "
                          f"(< {self.alert_seen_min:.0%}) — pending-узлы?")
        cp = s["canary_place"]
        placed = sum(v for k, v in cp.items() if k != "в полёте")
        if placed >= 5 and cp.get("b0_after", 0) / placed < self.alert_canary_min:
            bad["canary"] = (f"канарейка за transmit в блоке {cp.get('b0_after', 0)}/{placed} за {w} "
                             f"(< {self.alert_canary_min:.0%}): {dict(cp)}")
        if s["det_err"]:
            bad["det"] = f"сбоев обнаружения {s['det_err']} за {w}"
        if s["local_miss"]:
            bad["local"] = f"локальный HF пропустил {s['local_miss']} (сверка eth_call) за {w}"
        head = self.watch.heads and max(self.watch.heads) or 0
        if head and head - self.book.block > self.alert_lag:
            bad["book"] = f"книга отстаёт на {head - self.book.block} блоков (> {self.alert_lag})"
        return bad

    def check_health(self) -> None:
        """TG на переходе: новая тревога — 🔻, ушла — ✅; пока держится — молчим."""
        now = self.health()
        for k, v in now.items():
            if self.bad.get(k) is None:
                self.alert(f"🔻 полнота: {v}")
        for k in [k for k in self.bad if k not in now]:
            self.alert(f"✅ полнота: снято — {self.bad[k]}")
        self.bad = now

    def _progress(self) -> dict[str, tuple[object, float]]:
        """поток → (счётчик, допустимый простой с). Счётчик не меняется дольше порога — поток встал."""
        return {"книга": (self.book.block, 120), "pending": (self.watch.stats["polls"], 60),
                "аудит": (getattr(self, "audited_to", 0), 600),
                "трекер": (self.tracker.t_tick, 60),
                **({"tg-бот": (self.bot.t_tick, 180)} if getattr(self, "bot", None) and self.tg else {})}

    def watchdog(self) -> str:
        now = time.monotonic()
        for name, (v, lim) in self._progress().items():
            last = self.prog.get(name)
            if last is None or last[1] != v:
                self.prog[name] = (now, v)
            elif now - last[0] > lim:
                return f"{name} стоит {now - last[0]:.0f} с (значение {v})"
        return ""

    def _service_loop(self) -> None:
        t_hb = t_bal = t_cu = t_tg = time.time()
        while not self.stop.wait(15):
            try:
                bad = self.watchdog()
                if bad:
                    msg = f"🛑 сторож: {bad} → выход, systemd перезапустит"
                    self.log(msg)
                    self.journal.write("watchdog", why=bad)
                    if self.tg:
                        self.tg.send_now(msg)
                    os._exit(3)
                now = time.time()
                if now - t_bal >= 600:
                    t_bal = now
                    self.refresh_balance()
                if now - t_cu >= 3600:
                    t_cu = now
                    self.pick_canary_user()
                if now - t_hb >= 3600:
                    t_hb = now
                    self.log(self.heartbeat())
                    self.check_health()
                if self.hb_tg_h > 0 and now - t_tg >= self.hb_tg_h * 3600:
                    t_tg = now
                    if self.tg:
                        self.tg.send(self.heartbeat(self.hb_tg_h, write=False))
                if self.live:
                    self.sender.warm()
            except Exception as ex:                                  # noqa: BLE001
                self.err("сервис", ex)

    # ── запуск ──────────────────────────────────────────────────────────────────────────────────
    def run(self) -> None:
        from core.tg_bot import Bot
        if self.tg:
            ids = {int(x) for x in (self.net.env.get("TELEGRAM_ALLOWED_USER_IDS") or self.net.tg_chat or "").split(",")
                   if x.strip().lstrip("-").isdigit()}
            self.bot = Bot(self.tg, commands(self), ids, log=self.log)
        self.book.sync()
        self.refresh_feeds()
        self.live_block = self.check_live()
        if self.live_block and self.net.mode == "live":
            self.net.mode = "sim"                                    # Shooter.live смотрит net.mode
            self.alert(f"🛑 LIVE недоступен: {self.live_block} — работаю как SIM")
        if self.op is not None:
            self.ensure_nonce()
            self.refresh_balance()
        self.pick_canary_user()
        start = self.book.block
        self.audited_to = start
        th = [threading.Thread(target=self.book.run, args=(self.stop,), daemon=True, name="book"),
              threading.Thread(target=self._feeds_loop, args=(self.stop,), daemon=True, name="feeds"),
              threading.Thread(target=self._audit_loop, args=(self.stop, start), daemon=True, name="audit"),
              threading.Thread(target=self.tracker.loop, args=(self.stop,), daemon=True, name="tracker"),
              threading.Thread(target=self._service_loop, daemon=True, name="service"),
              threading.Thread(target=self.det.run_ref, args=(self.stop,), daemon=True, name="ref")]
        for t in th:
            t.start()
        self.watch.start(self.stop)
        if self.tg:
            self.bot.start(self.stop)
        self.journal.write("start", mode=self.net.mode, live=self.live, why=self.live_block, contract=self.net.liquidator,
                           operator=self.op.address if self.op else None, block=start, balance=self.balance)
        self.alert(f"🟢 старт: режим {'LIVE' if self.live else 'SIM'}"
                   f"{'' if self.live else ' (' + (self.live_block or 'MODE=sim') + ')'}; контракт "
                   f"{self.net.liquidator or '— (виртуальный)'}; оператор {self.op.address if self.op else '—'} "
                   f"({self.balance if self.balance is not None else '?'} xDAI, nonce {self.op.peek_nonce() if self.op else '—'}); "
                   f"книга @ {start:,}: позиций {len(self.book.positions)}, кандидатов {len(self.book.candidates())}; "
                   f"фидов {len(self.feeds)}; канарейка {'каждый ' + str(self.canary_every) + '-й transmit' if self.canary_every else 'выкл'} "
                   f"по {short(self.canary_user)}" + (f"; ⏸ {self.paused()}" if self.paused() else ""))
        self.stop.wait()


def main() -> None:
    ap = argparse.ArgumentParser(description="lec — ядро ликвидаций, процесс сети")
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--env")
    a = ap.parse_args()
    net = config.load(a.network, a.env)
    require_coincurve()

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", flush=True)
    tg = None
    if net.tg_token:
        tg = TG(net.tg_token, net.tg_chat, tag=net.tag, server=net.server_name)
        tg.start()
    jr = Journal(config.ROOT / "data" / "journal.jsonl")
    Engine(net, jr, log, tg).run()


if __name__ == "__main__":
    main()
