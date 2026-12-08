"""Обнаружение: transmit в pending → HF кандидатов книги ПОСЛЕ него (S3, 16.10.2026).

Один eth_call Multicall3.aggregate3(getUserAccountData × кандидаты) на блоке-родителе pending (pn − 1) с подменой
агрегатора(ов) всех transmit этого pending-блока и blockOverrides {number: pn, time: ts(pn − 1) + block_s}.
HF считает сам пул под новой ценой (G11: 191 / 191). Выход — HF < 1 (→ S4); пусто — журнал «кандидатов N, HF_min».

`time` — не из pending: у Nethermind timestamp pending-блока = родитель + 12 с (замер 16.10), а слот Gnosis — 5 с.
Сбой eth_call — не вердикт «никого»: Detection.err, журнал, без попаданий (S4 не стреляет вслепую).

S8 (17.10): eth_call — ≈ 150 мс из 160 мс «увидели → список» (данные S6). Локальный путь: опорные цены каждого блока
(AaveOracle × резервы, latestAnswer ПРОКСИ фидов, getPriceCap стейблов — один multicall в потоке `ref`;
агрегатор OCR2 сам закрыт доступом — latestAnswer из Multicall ревертит, прокси в его белом списке) → цена
AaveOracle под ответом transmit по формуле адаптера (G10: direct = ответ; ratio = ответ × опорная / опорный ответ;
stable = min(ответ, cap)) → HF по балансам книги (`hf.local_account`, S2: Δ = 0 к пулу на 286 позициях) → попадания
сразу в выстрел. Затем `verify`: тот же eth_call — истина для сверки S7 (hf_pred), расхождение лок / пул в журнал,
пропущенные локальным попадания — вторым проходом в выстрел (не хуже S3). Нет опорных цен / они старые / сбой
локального — eth_call до решения, как раньше.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, replace

from adapters.aave_v3 import hf as H
from core import config
from core.codec import make_call_encoder
from core.journal import Journal
from core.multicall import MulticallError, aggregate
from core.rpc import Pool
from triggers.chainlink_ocr.decode import Transmit
from triggers.chainlink_ocr.override import block_overrides, build_state


enc_latest_answer = make_call_encoder("latestAnswer()")
enc_price_cap = make_call_encoder("getPriceCap()")
enc_base_to_usd = make_call_encoder("BASE_TO_USD_AGGREGATOR()")
enc_asset_to_usd = make_call_encoder("ASSET_TO_USD_AGGREGATOR()")


@dataclass
class Ref:
    """Опорные цены на блоке `block` (S8): из них и ответа transmit — цена AaveOracle без eth_call."""
    block: int
    prices: dict[str, int]       # резерв → getAssetPrice
    answers: dict[str, int]      # агрегатор → latestAnswer
    caps: dict[str, int]         # адаптер stable → getPriceCap
    t: float = 0.0
    missing: set[str] = field(default_factory=set)   # резервы без цены на этом блоке (реверт оракула) — не считаем


def _i256(raw: bytes | None) -> int:
    v = int.from_bytes(raw[:32], "big") if raw else 0
    return v - (1 << 256) if v >> 255 else v


@dataclass
class Hit:
    user: str
    hf: int                  # HF_прог (wad) под ценой transmit
    hf_book: int             # HF книги до transmit
    coll_base: int
    debt_base: int


@dataclass
class Detection:
    pn: int                  # блок pending, куда войдёт transmit
    ts: int
    transmits: list[Transmit]
    n_cands: int = 0
    hits: list[Hit] = field(default_factory=list)
    hf_min: float = float("inf")
    hf_pred: dict[str, int] = field(default_factory=dict)   # user → HF_прог (живая сверка с фактом, S3)
    prices: dict[str, int] = field(default_factory=dict)    # резерв → цена AaveOracle ПОД override (S4: размер, $)
    t_seen: float = 0.0      # первое появление самого нового transmit группы (time.time)
    ms_call: float = 0.0
    ms_total: float = 0.0    # увидели → список
    err: str = ""
    mode: str = "call"       # call — eth_call до решения (S3); local — локальный HF, eth_call после (S8)
    ms_local: float = 0.0
    hf_local: dict[str, int] = field(default_factory=dict)
    hf_book: dict[str, int] = field(default_factory=dict)
    ref_block: int = 0
    local_err: float | None = None     # max |HF_лок − HF_пул| / HF_пул по кандидатам (verify)
    local_miss: list[str] = field(default_factory=list)   # пул HF < 1, локальный — нет
    local_fp: list[str] = field(default_factory=list)     # локальный — попадание, пул HF ≥ 1
    verify_err: str = ""
    unpriced: list[str] = field(default_factory=list)     # без цены резерва / пул ревертит — HF не посчитан


class Detector:
    def __init__(self, net: config.Net, book=None, pool: Pool | None = None, journal: Journal | None = None,
                 log=print, on_hits=None, timeout: float = 2.0):
        self.net = net
        self.book = book
        self.pool = pool or Pool(net.rpc_read, "detect", timeout=timeout)
        self.journal = journal
        self.log = log
        self.on_hits = on_hits
        self.timeout = timeout
        self.stats = {"detections": 0, "errors": 0, "hits": 0, "local": 0, "local_fail": 0, "local_miss": 0,
                      "local_fp": 0, "local_err_max": 0.0, "verify_err": 0, "ref_err": 0}
        c = net.detect
        self.local_on = bool(c.get("local_hf", False))
        self.ref_max_lag = int(c.get("ref_max_lag", 2))
        self.margin = int(float(c.get("local_hf_margin", 1e-6)) * H.WAD)
        self.ref: Ref | None = None
        self.ref_pool = Pool(net.rpc_read, "ref", timeout=timeout)
        # резерв → (вид, адаптер, агрегатор) — всё в нижнем регистре (Transmit.aggregator — lower, toml — checksum)
        self.amap = {net.tokens[sym].address.lower(): config.Asset(sym, a.kind, a.adapter.lower(), a.aggregator.lower())
                     for sym, a in net.assets.items() if sym in net.tokens}
        self._t_ref_log = 0.0
        self.proxy: dict[str, str] = {}             # агрегатор → прокси Chainlink (читаем ответ через него)

    def _resolve_proxies(self, block: int) -> None:
        """direct: адаптер AaveOracle = прокси; ratio — BASE_TO_USD_AGGREGATOR(); stable — ASSET_TO_USD_AGGREGATOR()."""
        px = {a.aggregator: a.adapter for a in self.amap.values() if a.kind == "direct"}
        rest = sorted({(a.adapter, a.kind, a.aggregator) for a in self.amap.values() if a.kind != "direct"})
        calls = [(ad, enc_base_to_usd() if k == "ratio" else enc_asset_to_usd()) for ad, k, _ in rest]
        out = aggregate(self.ref_pool, self.net.multicall3, calls, block, timeout=self.timeout) if calls else []
        for (_, _, agg), o in zip(rest, out):
            if o is None or len(o) != 32:
                raise MulticallError(f"прокси фида {agg[:10]}: подвызов упал @ {block}")
            px.setdefault(agg, "0x" + o[12:].hex())
        self.proxy = px

    # ── опорные цены (S8) ───────────────────────────────────────────────────────────────────────
    def refresh_ref(self, block: int) -> Ref:
        assets = list(self.book.reserves)
        aggs = sorted({a.aggregator for a in self.amap.values()})
        if set(self.proxy) != set(aggs):
            self._resolve_proxies(block)
        caps = sorted({a.adapter for a in self.amap.values() if a.kind == "stable"})
        calls = ([(self.net.aave_oracle, H.enc_price(a)) for a in assets]
                 + [(self.proxy[g], enc_latest_answer()) for g in aggs]
                 + [(c, enc_price_cap()) for c in caps])
        out = aggregate(self.ref_pool, self.net.multicall3, calls, block, timeout=self.timeout)
        n, m = len(assets), len(aggs)
        if all(o is None for o in out[:n]):
            raise MulticallError(f"опорные цены: getAssetPrice упал у всех @ {block}")
        # реверт одного резерва (оракул GNO 29–30.09) — резерв «без цены», остальные считаем; ответ / cap фида без
        # значения — резервы этого фида тоже без цены (формулу не посчитать)
        prices = {a: H.u256(o) for a, o in zip(assets, out[:n]) if o is not None and H.u256(o)}
        answers = {g: _i256(o) for g, o in zip(aggs, out[n:n + m]) if o is not None}
        capv = {c: _i256(o) for c, o in zip(caps, out[n + m:]) if o is not None}
        missing = {a for a in assets if a not in prices}
        for a, x in self.amap.items():
            if a in prices and ((x.kind == "ratio" and answers.get(x.aggregator, 0) <= 0)
                                or (x.kind == "stable" and x.adapter not in capv)):
                missing.add(a)
        ref = Ref(block, prices, answers, capv, time.time(), missing)
        self.ref = ref
        return ref

    def run_ref(self, stop, poll_s: float = 0.2) -> None:
        """Поток `ref`: опорные цены на каждом новом блоке книги (≈ 16 подвызовов одним eth_call)."""
        while not stop.is_set():
            b = getattr(self.book, "block", 0)
            if b and (self.ref is None or b > self.ref.block):
                try:
                    self.refresh_ref(b)
                except Exception as e:                  # noqa: BLE001 — старый ref отсечёт ref_max_lag
                    self.stats["ref_err"] += 1
                    if time.time() - self._t_ref_log > 300:
                        self._t_ref_log = time.time()
                        self.log(f"опорные цены @ {b:,}: {type(e).__name__}: {str(e)[:150]}")
            stop.wait(poll_s)

    def new_prices(self, transmits: list[Transmit], ref: Ref) -> dict[str, int]:
        """Цены AaveOracle после transmit группы — формулы адаптеров G10 от опорных цен."""
        last: dict[str, int] = {}
        for t in sorted(transmits, key=lambda t: t.idx):
            last[t.aggregator] = t.answer
        out = {a: v for a, v in ref.prices.items() if a not in ref.missing}
        for asset, a in self.amap.items():
            if a.aggregator not in last or asset not in out:
                continue
            ans = last[a.aggregator]
            if a.kind == "direct":
                out[asset] = max(ans, 0)
            elif a.kind == "stable":
                out[asset] = max(min(ans, ref.caps[a.adapter]), 0)
            else:                                       # ratio: опорная = опорный ответ × курс → курс сохраняется
                old = ref.answers.get(a.aggregator, 0)
                if old <= 0:
                    raise ValueError(f"опорный ответ {a.aggregator[:10]} = {old}")
                out[asset] = max(ans, 0) * ref.prices[asset] // old
        return out

    def _local(self, d: Detection, cands, transmits) -> bool:
        ref = self.ref
        if not (self.local_on and ref is not None and getattr(self.book, "reserves", None)
                and ref.block >= d.pn - 1 - self.ref_max_lag):
            return False
        t0 = time.perf_counter()
        try:
            prices = self.new_prices(transmits, ref)
            hits = []
            stale = getattr(self.book, "stale_users", set())
            for p in cands:
                if p.user in stale or any(a not in prices for a in (*p.coll, *p.debt)):
                    d.unpriced.append(p.user)            # пул тоже не посчитает (реверт) — ни выстрела, ни «здоров»
                    continue
                c, b, h = H.local_account(p, self.book.reserves, self.book.emodes, prices)
                d.hf_local[p.user] = h
                if b and h < H.WAD + self.margin:
                    hits.append(Hit(p.user, h, p.hf, c, b))
        except Exception as e:                          # noqa: BLE001 — локальный не смог → eth_call до решения
            self.stats["local_fail"] += 1
            self.log(f"локальный HF @ {d.pn:,}: {type(e).__name__}: {str(e)[:150]} → eth_call")
            d.hf_local.clear()
            return False
        d.mode, d.prices, d.ref_block = "local", prices, ref.block
        d.hits = sorted(hits, key=lambda x: x.hf)
        d.hf_min = min(d.hf_local.values(), default=H.MAX_U256) / H.WAD
        d.ms_local = (time.perf_counter() - t0) * 1000
        self.stats["local"] += 1
        return True

    def stress(self, moves: list[tuple[str, float]]) -> dict:
        """«Заряд» книги (17.10, /stress): мгновенный сдвиг ответа фидов {пара: доля} → позиции с HF < 1 по локальному
        HF от опорных цен, их долг и оценка премии (≈ 5% долга к покрытию: 50% при HF > 0.95 и долге ≥ $2k)."""
        ref = self.ref
        if ref is None or not getattr(self.book, "positions", None):
            raise RuntimeError("нет опорных цен или книги")
        by = {self.net.feeds.get(g, g): g for g in ref.answers}
        trs = []
        for i, (feed, m) in enumerate(moves):
            g = by.get(feed)
            if g is None:
                raise ValueError(f"фид {feed}: нет в опорных ({', '.join(sorted(by))})")
            trs.append(Transmit("stress", g, int(ref.answers[g] * (1 + m)), 0, "stress", i, 0))
        pos = list(self.book.positions.values())
        d = Detection(ref.block + 1, 0, trs)
        if not self._local(d, pos, trs):
            raise RuntimeError("локальный HF недоступен")
        bu = getattr(self.book, "base_unit", 10 ** 8)
        hit = [p for p in pos if p.user in d.hf_local and d.hf_local[p.user] < H.WAD and p.debt_base]
        prem = sum((0.5 if d.hf_local[p.user] > 95 * 10 ** 16 and p.debt_base >= 2000 * bu else 1.0)
                   * p.debt_base / bu * 0.05 for p in hit)
        return {"n": len(hit), "debt": sum(p.debt_base for p in hit) / bu, "prem": prem, "ref_block": ref.block,
                "unpriced": len(d.unpriced)}

    def verify(self, d: Detection) -> list[Hit]:
        """После решения по локальному HF: eth_call пула — hf_pred (сверка S7), расхождение, пропуски → выстрел."""
        if d.mode != "local":
            return []
        t0 = time.perf_counter()
        px: dict[str, int] = {}
        try:
            pred = self.predict(list(d.hf_local), d.transmits, d.pn - 1, d.ts, d.pn, prices=px)
        except Exception as e:                          # noqa: BLE001 — сверки нет; решение уже принято локально
            d.verify_err = f"{type(e).__name__}: {str(e)[:200]}"
            d.ms_call = (time.perf_counter() - t0) * 1000
            self.stats["verify_err"] += 1
            self._report(d)
            return []
        d.ms_call = (time.perf_counter() - t0) * 1000
        shot = {h.user for h in d.hits}
        new, err = [], 0.0
        for u, (c, b, h) in pred.items():
            d.hf_pred[u] = h
            hl = d.hf_local.get(u)
            if hl is not None and 0 < h < H.MAX_U256 and hl < H.MAX_U256:
                err = max(err, abs(hl - h) / h)
            if b and h < H.WAD and u not in shot:
                new.append(Hit(u, h, d.hf_book.get(u, 0), c, b))
            elif u in shot and h >= H.WAD:
                d.local_fp.append(u)
        d.local_err = err
        d.local_miss = [h.user for h in new]
        d.hf_min = min((h for _, _, h in pred.values()), default=H.MAX_U256) / H.WAD
        self.stats["local_err_max"] = max(self.stats["local_err_max"], err)
        self.stats["local_miss"] += len(new)
        self.stats["local_fp"] += len(d.local_fp)
        if new:
            self.stats["hits"] += len(new)
            d.hits = sorted(d.hits + new, key=lambda x: x.hf)
        self._report(d)
        if new and self.on_hits:
            self.on_hits(replace(d, hits=sorted(new, key=lambda x: x.hf), prices=px or d.prices))
        return new

    def predict(self, users: list[str], transmits: list[Transmit], parent: int, ts: int,
                number: int | None = None, prices: dict | None = None) -> dict[str, tuple[int, int, int]]:
        """→ {user: (coll_base, debt_base, hf)}. Исключение — сбой (не «все здоровы»).
        prices (dict) — заполнить ценами AaveOracle резервов книги под тем же override (тот же eth_call, S4)."""
        state = build_state(transmits, ts)
        bo = block_overrides(parent + 1 if number is None else number, ts)
        calls = [(self.net.aave_pool, H.enc_account(u)) for u in users]
        assets = list(getattr(self.book, "reserves", None) or []) if prices is not None else []
        calls += [(self.net.aave_oracle, H.enc_price(a)) for a in assets]
        out = aggregate(self.pool, self.net.multicall3, calls, parent, batch=209,   # 200 кандидатов + 9 цен — один вызов, как в S3
                        timeout=self.timeout, state=state, block_ovr=bo)
        if assets:
            px = out[len(users):]
            prices.update({a: H.u256(o) for a, o in zip(assets, px) if o is not None and H.u256(o)})
            out = out[:len(users)]
        if users and all(o is None for o in out):
            raise MulticallError(f"getUserAccountData упал у всех {len(users)} под override @ {parent}")
        res = {}
        for u, o in zip(users, out):
            if o is None:                               # пул ревертит для этого заёмщика (цена резерва) — пропуск
                continue
            t = H.decode_account(o)
            res[u] = (t[0], t[1], t[5])
        return res

    def detect(self, pn: int, parent_ts: int, transmits: list[Transmit], t_seen: float) -> Detection:
        ts = parent_ts + int(self.net.block_s)
        d = Detection(pn, ts, list(transmits), t_seen=t_seen)
        cands = self.book.candidates() if self.book is not None else []
        d.n_cands = len(cands)
        d.hf_book = {p.user: p.hf for p in cands}
        if cands and self._local(d, cands, transmits):
            d.ms_total = (time.time() - t_seen) * 1000 if t_seen else 0.0
            self.stats["detections"] += 1
            self.stats["hits"] += len(d.hits)
            if d.hits and self.on_hits:
                self.on_hits(d)
            return d                                    # журнал и сверка — verify (после выстрела / канарейки)
        if cands:
            t0 = time.perf_counter()
            try:
                pred = self.predict([p.user for p in cands], transmits, pn - 1, ts, pn, prices=d.prices)
            except Exception as e:                      # noqa: BLE001 — сбой ≠ «никого»
                d.err = f"{type(e).__name__}: {str(e)[:200]}"
                self.stats["errors"] += 1
                pred = {}
            d.ms_call = (time.perf_counter() - t0) * 1000
            book_hf = {p.user: p.hf for p in cands}
            d.unpriced = [p.user for p in cands if p.user not in pred] if not d.err else []
            for u, (c, b, h) in pred.items():
                d.hf_pred[u] = h
                if b and h < H.WAD:
                    d.hits.append(Hit(u, h, book_hf[u], c, b))
            d.hits.sort(key=lambda x: x.hf)
            d.hf_min = min((h for _, _, h in pred.values()), default=H.MAX_U256) / H.WAD if pred else float("inf")
        d.ms_total = (time.time() - t_seen) * 1000 if t_seen else 0.0
        self.stats["detections"] += 1
        self.stats["hits"] += len(d.hits)
        self._report(d)
        if d.hits and self.on_hits:
            self.on_hits(d)
        return d

    def _report(self, d: Detection) -> None:
        feeds = [self.net.feeds.get(t.aggregator, t.aggregator[:10]) for t in d.transmits]
        msg = (f"transmit {'+'.join(feeds)} → блок {d.pn:,}: кандидатов {d.n_cands}, HF_min {d.hf_min:.4f}, "
               f"HF<1: {len(d.hits)}, " + (f"лок {d.ms_local:.1f} мс (ref @ {d.ref_block:,}), " if d.mode == "local"
                                           else "") +
               f"eth_call {d.ms_call:.0f} мс, увидели → список {d.ms_total:.0f} мс"
               + (f"; без цены {len(d.unpriced)}" if d.unpriced else ""))
        if d.mode == "local":
            msg += (f"; лок/пул Δ {d.local_err:.1e}" if d.local_err is not None else "") + \
                   (f"; ПРОПУСК лок {len(d.local_miss)}" if d.local_miss else "") + \
                   (f"; лишние лок {len(d.local_fp)}" if d.local_fp else "") + \
                   (f"; сверка СБОЙ {d.verify_err[:100]}" if d.verify_err else "")
        if d.err:
            msg += f" — СБОЙ {d.err[:120]}"
        self.log(msg)
        if self.journal:
            self.journal.write(
                "transmit", pn=d.pn, ts=d.ts, feeds=feeds,
                tx=[t.hash for t in d.transmits], agg=[t.aggregator for t in d.transmits],
                answer=[t.answer for t in d.transmits], price=[t.price for t in d.transmits],
                cands=d.n_cands, hf_min=round(d.hf_min, 6) if d.hf_min != float("inf") else None,
                hits=[[h.user, h.hf / H.WAD, h.hf_book / H.WAD, h.debt_base] for h in d.hits],
                ms_call=round(d.ms_call, 1), ms_total=round(d.ms_total, 1), err=d.err or None,
                mode=d.mode, ms_local=round(d.ms_local, 2) if d.mode == "local" else None,
                ref_block=d.ref_block or None, local_err=d.local_err, local_miss=d.local_miss or None,
                local_fp=d.local_fp or None, verify_err=d.verify_err or None, unpriced=len(d.unpriced) or None)
