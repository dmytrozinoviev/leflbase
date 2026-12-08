"""Приёмка S3 (б): живой прогон триггера — книга + pending + обнаружение + аудит по блокам (S3, 16.10.2026).

Полнота — по логам блока, не «я жив» (feedback heartbeat): каждый AnswerUpdated наших фидов в вышедшем блоке n →
был ли этот transmit в pending заранее (впервые увиден в pending с номером ≤ n) и насколько до начала слота
(ts блока − время «увидели»). Точность — HF_прог обнаружения pn против getUserAccountData на вышедшем блоке pn
(только если в блоке ровно тот набор transmit, что предсказывали). Скорость — «увидели → список».

Фиды — с цепи (feeds.feed_set) на старте и раз в `--feeds-every` с; расхождение с network.toml — тревога.

    python -m triggers.chainlink_ocr.live --minutes 120
"""
from __future__ import annotations

import argparse
import threading
import time
from collections import Counter, defaultdict

from eth_abi import decode

from adapters.aave_v3 import hf as H
from adapters.aave_v3.book import Book, bloom_has
from core import config
from core.journal import Journal
from core.codec import make_call_encoder
from core.multicall import aggregate
from core.rpc import Pool
from triggers.chainlink_ocr.decode import ANSWER_UPDATED, Transmit, any_agg
from triggers.chainlink_ocr.detect import Detector
from triggers.chainlink_ocr.feeds import feed_set
from triggers.chainlink_ocr.pending import PendingWatcher


def q(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else float("nan")


class Live:
    def __init__(self, net: config.Net, journal: Journal, log, tg=None, feeds_every: float = 60.0):
        self.net, self.journal, self.log, self.tg = net, journal, log, tg
        self.read = Pool(net.rpc_read, "read", timeout=5, spread=True)     # RL: аудит/фиды — фон, по кругу
        self.logs = Pool(net.rpc_logs, "logs", timeout=10, spread=True)
        self.book = Book(net, journal=journal, log=log)
        self.dets: dict[int, object] = {}            # pn → последнее обнаружение (сверка с блоком)
        self.all_dets: list = []                      # все (скорость, итог)
        self.det = Detector(net, self.book, journal=journal, log=log, on_hits=self._hits)
        self.watch = PendingWatcher(net, self._on_transmits, log=log, shadow=self._shadow)
        self.shadow_ms: list[float] = []
        self.shadow_call: list[float] = []
        self.shadow_err = 0
        self.shadow_undecodable = 0
        self.feeds_every = feeds_every
        self.feeds: dict[str, list[str]] = {}
        self.answers: list[dict] = []
        self.acc: list[float] = []
        self.acc_exact = self.acc_blocks = 0
        self.feed_changes = 0
        self.audit_err = Counter()
        self.drill_res: dict = {}

    # ── обнаружение ─────────────────────────────────────────────────────────────────────────────
    def _on_transmits(self, pn, parent_ts, grp, t_seen):
        d = self.det.detect(pn, parent_ts, grp, t_seen)
        self.dets[pn] = d
        self.all_dets.append(d)
        for k in [k for k in self.dets if k < pn - 50]:
            self.dets.pop(k, None)
        self.det.verify(d)                              # S8: локальный HF → сверка eth_call

    def _shadow(self, pn, parent_ts, tr, t_seen):
        """Тот же путь, что у нашего фида: override агрегатора transmit → eth_call по кандидатам (замер скорости)."""
        users = [p.user for p in self.book.candidates()]
        if not users:
            return
        t0 = time.perf_counter()
        try:
            self.det.predict(users, [tr], pn - 1, parent_ts + int(self.net.block_s), pn)
        except Exception:                               # noqa: BLE001
            self.shadow_err += 1
            return
        self.shadow_call.append((time.perf_counter() - t0) * 1000)
        self.shadow_ms.append((time.time() - t_seen) * 1000)

    def _hits(self, d):
        txt = "; ".join(f"{h.user[:10]} HF {h.hf / H.WAD:.4f} (было {h.hf_book / H.WAD:.4f}) долг "
                        f"${self.book.usd(h.debt_base):,.0f}" for h in d.hits[:5])
        self.log(f"🎯 HF < 1 под transmit → блок {d.pn:,}: {txt}")
        if self.tg:
            self.tg.send(f"🎯 S3: HF < 1 под transmit → блок {d.pn:,} ({len(d.hits)}): {txt}")

    # ── фиды с цепи ─────────────────────────────────────────────────────────────────────────────
    def refresh_feeds(self) -> None:
        fs = feed_set(self.read, self.net.multicall3, self.net.aave_oracle, self.net.aave_pool, "latest")
        if not fs:
            raise RuntimeError("фидов с цепи 0 — не верю (сбой разбора?)")
        if set(fs) != set(self.watch.feeds):
            toml = set(self.net.feeds)
            msg = (f"фиды с цепи: {len(fs)} агрегаторов; не в network.toml: {sorted(set(fs) - toml)}; "
                   f"в toml, но не на цепи: {sorted(toml - set(fs))}")
            if self.feeds:
                self.feed_changes += 1
                msg = "⚠️ СМЕНА АГРЕГАТОРА: " + msg
            if self.feeds or set(fs) != toml:
                self.log(msg)
                if self.tg:
                    self.tg.send(f"⚠️ S3 {msg}")
            self.journal.write("feeds", feeds=fs, toml=sorted(toml))
        self.feeds = fs
        self.watch.feeds = set(fs)

    def _feeds_loop(self, stop):
        while not stop.wait(self.feeds_every):
            try:
                self.refresh_feeds()
            except Exception as e:                      # noqa: BLE001 — оставляем прежний набор
                self.log(f"фиды: {type(e).__name__}: {str(e)[:150]}")

    # ── аудит по блокам ─────────────────────────────────────────────────────────────────────────
    def _block_answers(self, hdr) -> list[dict]:
        """AnswerUpdated ВСЕХ агрегаторов блока (полнота pending — по любому фиду Chainlink; наши — отдельно)."""
        flt = {"blockHash": hdr["hash"], "topics": [ANSWER_UPDATED]}
        r = self.logs.call("eth_getLogs", [flt])
        if not r.ok:
            raise RuntimeError(f"getLogs: {r.error[:100]}")
        if r.value or not bloom_has(hdr["logsBloom"], ANSWER_UPDATED):
            return r.value
        oks = [x for x in self.logs.call_all("eth_getLogs", [flt]) if x.ok]
        if not oks:
            raise RuntimeError("getLogs: все узлы сбой при блуме")
        return max(oks, key=lambda x: len(x.value)).value

    def audit_block(self, n: int) -> bool:
        r = self.read.get_block(n)
        if not r.ok or not r.value:
            return False
        hdr = r.value
        ts = int(hdr["timestamp"], 16)
        logs = self._block_answers(hdr)
        w = self.watch
        hashes = set()
        recs = []
        for x in logs:
            h = x["transactionHash"].lower()
            agg = x["address"].lower()
            ours = agg in self.feeds
            if ours:
                hashes.add(h)
            by = w.seen_by.get(h) or {}
            t_seen = min(by.values()) if by else w.seen.get(h)
            pn0 = w.seen_pn.get(h)
            if ours or h in w.tx_of:
                kind = "ours"
            else:
                tx = self.read.call("eth_getTransactionByHash", [h])
                kind = ("ocr" if any_agg(tx.value) else "other") if tx.ok and tx.value else "?"
            rec = {"blk": n, "tx": h, "ours": ours, "cls": kind, "feed": self.net.feeds.get(agg, agg[:10]),
                   "found": pn0 is not None and pn0 <= n, "pn0": pn0,
                   "lead": round(ts - t_seen, 3) if t_seen else None,
                   "first": min(by, key=by.get) if by else None,
                   "answer": decode(["int256"], bytes.fromhex(x["topics"][1][2:]))[0]}
            if ours:
                tr = w.tx_of.get(h)
                rec["px_ok"] = tr is not None and tr.answer == rec["answer"]
            recs.append(rec)
            if ours and not rec["found"]:
                self.log(f"✗ AnswerUpdated {rec['feed']} блок {n:,} {h[:12]} — в pending заранее НЕ видели (pn0 {pn0})")
        self.answers.extend(recs)                       # блок целиком или никак (сбой → повтор без дублей)
        for rec in recs:
            self.journal.write("answer", **rec)
        d = self.dets.get(n)
        if d is not None and d.hf_pred and {t.hash for t in d.transmits} == hashes and d.ts == ts:
            users = sorted(d.hf_pred)
            out = aggregate(self.read, self.net.multicall3, [(self.net.aave_pool, H.enc_account(u)) for u in users], n)
            self.acc_blocks += 1
            for u, o in zip(users, out):
                if o is None:
                    continue
                f = H.decode_account(o)[5]
                p = d.hf_pred[u]
                if f and f < H.MAX_U256:
                    self.acc.append(abs(p - f) / f)
                    self.acc_exact += p == f
        return True

    def _audit_loop(self, stop, start: int):
        n = start
        while not stop.is_set():
            hr = self.read.block_number()
            if hr.ok:
                while n < hr.value and not stop.is_set():
                    try:
                        if not self.audit_block(n + 1):
                            break
                    except Exception as e:              # noqa: BLE001 — блок не проверен: повтор, не пропуск
                        self.audit_err[type(e).__name__] += 1
                        if sum(self.audit_err.values()) % 20 == 1:
                            self.log(f"аудит {n + 1:,}: {type(e).__name__}: {str(e)[:120]}")
                        break
                    n += 1
            self.audited_to = n
            stop.wait(1.0)

    # ── учения: синтетический transmit «фид −20%» через тот же predict на живой голове ───────────────
    def drill(self, drop: float = 0.20, reps: int = 5) -> dict:
        hdr = self.read.get_block("latest").unwrap()
        head, ts = int(hdr["number"], 16), int(hdr["timestamp"], 16)
        users = [p.user for p in self.book.candidates()]
        la = make_call_encoder("latestAnswer()")()
        out = {"block": head, "cands": len(users), "feeds": {}}
        allt = []
        for i, agg in enumerate(sorted(self.feeds)):
            cur = decode(["int256"], self.read.eth_call(agg, la, head).unwrap())[0]
            tr = Transmit("drill-" + agg, agg, int(cur * (1 - drop)), 0, "drill", i, 0)
            allt.append(tr)
            ms, hits = [], 0
            for _ in range(reps):
                t0 = time.perf_counter()
                pred = self.det.predict(users, [tr], head, ts + int(self.net.block_s), head + 1)
                ms.append((time.perf_counter() - t0) * 1000)
                hits = sum(1 for _, b, h in pred.values() if b and h < H.WAD)
            out["feeds"][self.net.feeds.get(agg, agg[:10])] = {"hits": hits, "ms_p50": round(q(ms, .5)),
                                                                "ms_max": round(max(ms))}
        t0 = time.perf_counter()
        pred = self.det.predict(users, allt, head, ts + int(self.net.block_s), head + 1)
        out["all_ms"] = round((time.perf_counter() - t0) * 1000)
        out["all_hits"] = sum(1 for _, b, h in pred.values() if b and h < H.WAD)
        self.log(f"учения @ {head:,}, кандидатов {len(users)}, фид −{drop:.0%}: " +
                 ", ".join(f"{k} HF<1 {v['hits']} ({v['ms_p50']} мс)" for k, v in out["feeds"].items()) +
                 f"; все сразу HF<1 {out['all_hits']} ({out['all_ms']} мс)")
        self.journal.write("s3_drill", **out)
        return out

    # ── прогон ──────────────────────────────────────────────────────────────────────────────────
    def run(self, minutes: float) -> dict:
        self.book.sync()
        self.refresh_feeds()
        self.drill_res = self.drill()
        stop = threading.Event()
        start = self.book.block
        self.audited_to = start
        th = [threading.Thread(target=self.book.run, args=(stop,), daemon=True, name="book"),
              threading.Thread(target=self._feeds_loop, args=(stop,), daemon=True, name="feeds"),
              threading.Thread(target=self._audit_loop, args=(stop, start), daemon=True, name="audit"),
              threading.Thread(target=self.det.run_ref, args=(stop,), daemon=True, name="ref")]
        for t in th:
            t.start()
        self.watch.start(stop)
        self.log(f"S3 живой прогон {minutes:g} мин: книга @ {start:,}, кандидатов {len(self.book.candidates())}, "
                 f"фидов {len(self.feeds)}, pending {[n.host for n in self.watch.nodes]}")
        t_end, t_hour = time.time() + minutes * 60, time.time()
        while time.time() < t_end:
            time.sleep(5)
            if time.time() - t_hour >= 1800:
                t_hour = time.time()
                self.log("полчаса: " + self.summary())
        time.sleep(12)                                  # аудит догоняет последний блок
        stop.set()
        return self.final(start)

    def summary(self) -> str:
        A, st = [a for a in self.answers if a["ours"]], self.det.stats
        f = [a for a in A if a["found"]]
        lead = [a["lead"] for a in f if a["lead"] is not None]
        ms = [d.ms_total for d in self.all_dets]
        al = [a for a in self.answers if a["cls"] != "other"]
        return (f"все OCR: {sum(a['found'] for a in al)}/{len(al)}; наши AnswerUpdated {len(A)}, в pending заранее {len(f)} ({len(f) / max(1, len(A)):.0%}), до начала слота "
                f"{sum(1 for x in lead if x > 0)}; обнаружений {st['detections']}, сбоев {st['errors']}, HF<1 "
                f"{st['hits']}; увидели → список p50 {q(ms, .5):.0f} мс")

    def final(self, start: int) -> dict:
        w, st = self.watch, self.det.stats
        A = [a for a in self.answers if a["ours"]]
        AL = [a for a in self.answers if a["cls"] in ("ours", "ocr")]
        f = [a for a in A if a["found"]]
        lead = [a["lead"] for a in f if a["lead"] is not None]
        lead_all = [a["lead"] for a in AL if a["found"] and a["lead"] is not None]
        ms = [d.ms_total for d in self.all_dets]
        mc = [d.ms_call for d in self.all_dets if d.n_cands]
        res = {
            "blocks": (start, self.audited_to), "answers": len(A), "found": len(f),
            "found_pct": len(f) / max(1, len(A)), "before_slot": sum(1 for x in lead if x > 0),
            "lead_p50": q(lead, .5), "lead_p10": q(lead, .1), "px_ok": sum(1 for a in A if a["px_ok"]),
            "all": len(AL), "all_found": sum(1 for a in AL if a["found"]),
            "all_before_slot": sum(1 for x in lead_all if x > 0), "all_lead_p50": q(lead_all, .5),
            "drill": self.drill_res, "other": sum(1 for a in self.answers if a["cls"] == "other"),
            "shadow_n": len(self.shadow_ms), "shadow_p50": q(self.shadow_ms, .5), "shadow_p90": q(self.shadow_ms, .9),
            "shadow_call_p50": q(self.shadow_call, .5), "shadow_err": self.shadow_err,
            "shadow_undecodable": self.watch.stats["shadow_undecodable"],
            "detections": st["detections"], "det_err": st["errors"], "hits": st["hits"],
            "ms_p50": q(ms, .5), "ms_p90": q(ms, .9), "call_p50": q(mc, .5), "call_p90": q(mc, .9),
            "acc_blocks": self.acc_blocks, "acc_n": len(self.acc), "acc_exact": self.acc_exact,
            "acc_p99": q(self.acc, .99), "acc_max": max(self.acc, default=float("nan")),
            "by_feed": {k: [sum(1 for a in A if a["feed"] == k and a["found"]), sum(1 for a in A if a["feed"] == k)]
                        for k in sorted({a["feed"] for a in A})},
            "first": dict(w.stats["first"]), "polls": w.stats["polls"], "poll_err": dict(w.stats["poll_err"]),
            "decode_err": w.stats["decode_err"], "feed_changes": self.feed_changes,
            "book_skipped": self.book.skipped(), "bloom": [self.book.stats["bloom_rechecks"],
                                                           self.book.stats["bloom_recovered"]],
            "audit_err": dict(self.audit_err), "cands": len(self.book.candidates()),
        }
        self.journal.write("s3_live", **res)
        return res


def main():
    ap = argparse.ArgumentParser(description="Приёмка S3 (б): живой триггер")
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--env")
    ap.add_argument("--minutes", type=float, default=120)
    ap.add_argument("--journal")
    a = ap.parse_args()
    net = config.load(a.network, a.env)
    jr = Journal(a.journal or config.ROOT / "data" / "journal.jsonl")

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", flush=True)
    tg = None
    if net.tg_token:
        from core.tg import TG
        tg = TG(net.tg_token, net.tg_chat, tag=net.tag, server=net.server_name)
        tg.start()
    r = Live(net, jr, log, tg).run(a.minutes)
    txt = (f"S3 живой прогон {a.minutes:g} мин, блоки {r['blocks'][0]:,}→{r['blocks'][1]:,}\n"
           f"AnswerUpdated {r['answers']}: в pending заранее {r['found']} ({r['found_pct']:.0%}), до начала слота "
           f"{r['before_slot']}, опережение p50 {r['lead_p50']:.2f} с p10 {r['lead_p10']:.2f} с; цена из calldata = лог "
           f"{r['px_ok']}/{r['answers']}\n"
           f"по фидам (нашли/всего): {r['by_feed']}; первым увидел: {r['first']}\n"
           f"все transmit OCR (любой фид Chainlink): {r['all_found']}/{r['all']} в pending заранее, до начала слота "
           f"{r['all_before_slot']}, опережение p50 {r['all_lead_p50']:.2f} с; не-OCR AnswerUpdated {r['other']} (вне счёта)\n"
           f"тень (чужой transmit → тот же eth_call): n {r['shadow_n']}, увидели → список p50 {r['shadow_p50']:.0f} мс "
           f"p90 {r['shadow_p90']:.0f}, eth_call p50 {r['shadow_call_p50']:.0f}, сбоев {r['shadow_err']}, неразборных чужих отчётов "
           f"{r['shadow_undecodable']}\n"
           f"учения (фид −20%): {r['drill'].get('feeds')}; все сразу HF<1 {r['drill'].get('all_hits')} "
           f"({r['drill'].get('all_ms')} мс)\n"
           f"обнаружений {r['detections']}, сбоев {r['det_err']}, HF<1 {r['hits']}; увидели → список p50 "
           f"{r['ms_p50']:.0f} мс p90 {r['ms_p90']:.0f}; eth_call p50 {r['call_p50']:.0f} p90 {r['call_p90']:.0f}\n"
           f"точность HF_прог vs факт: блоков {r['acc_blocks']}, позиций {r['acc_n']}, до wei {r['acc_exact']}, "
           f"p99 {r['acc_p99']:.1e}, max {r['acc_max']:.1e}\n"
           f"опросов pending {r['polls']}, сбоев {r['poll_err']}, ошибок разбора {r['decode_err']}; смен фидов "
           f"{r['feed_changes']}; книга: пропущено {r['book_skipped']}, блум {r['bloom'][0]} (второй узел дал логи "
           f"{r['bloom'][1]}); аудит сбоев {r['audit_err']}; кандидатов {r['cands']}")
    print("\n" + txt, flush=True)
    if tg:
        tg.send_now("📙 " + txt)


if __name__ == "__main__":
    main()
