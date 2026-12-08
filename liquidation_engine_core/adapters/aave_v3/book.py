"""Книга заёмщиков Aave V3 (S2, 15.10.2026; ← research _p2/scripts/g4_book.py, переписано под ядро).

Кто может стать ликвидируемым — каждый, кто хоть раз брал в долг: `Borrow.onBehalfOf` с блока развёртывания пула
(долг без события Borrow не возникает: vDebt не переводится, флеш-режим 2 тоже эмитит Borrow).

    синхронизация  Borrow окнами `logs_window` (сбой окна → дробим на 10, ответ ≥ 10 000 логов — тоже дробим:
                   узел мог обрезать) → множество заёмщиков → getUserAccountData всем → полное состояние тем,
                   у кого долг ≥ min_debt → снимок data/book.json.gz (заёмщики + блок; позиции на старте
                   перечитываются — они стареют).
    каждый блок    заголовок по номеру → parentHash = наш прошлый хеш (иначе реорг: Borrow за 16 блоков + полный
                   пересчёт) → getLogs {blockHash, адреса пула/конфигуратора/aToken/vDebt} → адреса из topics →
                   «грязные» заёмщики → их полное состояние на этом блоке. Пустой ответ при совпадении logsBloom
                   с нашими адресами — не верим одному узлу (feedback «RPC без ошибки ≠ полный ответ»): спрашиваем
                   все узлы логов. Блок не обработан → не продвигаемся (пропусков нет по построению; счётчик
                   `skipped` это проверяет).
    раз в 5 мин    полный пересчёт (проценты и цены двигают HF без событий пула).
    раз в час      конфиг резервов и e-mode; сразу — по любому логу PoolConfigurator.

Кандидаты (HF < watch_hf, долг ≥ min_debt) → триггер S3 пересчитывает их HF под override агрегатора.
"""
from __future__ import annotations

import argparse
import gzip
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from eth_abi import decode
from eth_utils import keccak

from adapters.aave_v3 import hf as H
from core import config
from core.journal import Journal
from core.multicall import aggregate
from core.rpc import Pool

BORROW = "0x" + keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)").hex()
LOG_CAP = 10_000          # ответ такого размера — возможно обрезан узлом: дробим окно
REORG_DEPTH = 16
SNAP_VERSION = 1


def topic_addr(t: str) -> str | None:
    """topic → адрес, если это адрес (12 нулевых байт слева)."""
    return "0x" + t[26:].lower() if len(t) == 66 and t[2:26] == "0" * 24 and t[26:] != "0" * 40 else None


def bloom_has(bloom_hex: str, addr: str) -> bool:
    """Адрес в logsBloom заголовка (3 бита из keccak(addr), 2048-битный фильтр)."""
    bloom = bytes.fromhex(bloom_hex[2:])
    h = keccak(bytes.fromhex(addr[2:]))
    for i in (0, 2, 4):
        bit = ((h[i] << 8) | h[i + 1]) & 2047
        if not bloom[255 - bit // 8] >> (bit % 8) & 1:
            return False
    return True


_NF_RETRIES = 2
_NF_SLEEP_S = 0.15


class BookError(RuntimeError):
    pass


class Book:
    def __init__(self, net: config.Net, read: Pool | None = None, logs: Pool | None = None,
                 journal: Journal | None = None, snap_path: Path | None = None, log=print):
        self.net = net
        self.read = read or Pool(net.rpc_read, "read", timeout=15, spread=True)     # RL: фон — по кругу
        self.logs = logs or Pool(net.rpc_logs, "logs", timeout=30, spread=True)
        self.journal = journal
        self.snap_path = Path(snap_path) if snap_path else config.ROOT / "data" / "book.json.gz"
        self.log = log
        b = net.book
        self.watch_hf = int(float(b.get("watch_hf", 1.25)) * H.WAD)
        self.min_debt_usd = float(b.get("min_debt_usd", 20))
        self.full_refresh_s = float(b.get("full_refresh_s", 300))
        self.reserves_refresh_s = float(b.get("reserves_refresh_s", 3600))
        self.logs_window = int(b.get("logs_window", 200_000))
        self.max_follow_gap = int(b.get("max_follow_gap", 60))     # отстали больше — догоняем окном Borrow + полный
        self.pool_addr = net.aave_pool
        self.mc = net.multicall3
        self._lock = threading.RLock()
        # состояние
        self.reserves: dict[str, H.Reserve] = {}       # asset (lower) → Reserve
        self.emodes: dict[int, H.EMode] = {}
        self.prices: dict[str, int] = {}               # asset → цена оракула на блоке последнего пересчёта
        self.base_unit = 10 ** 8
        self.configurator = ""
        self.borrowers: set[str] = set()
        self.positions: dict[str, H.Position] = {}     # только долг ≥ min_debt
        self.block = 0                                 # последний обработанный блок
        self.hash = ""
        self._watch_addrs: list[str] = []
        self._t_full = self._t_reserves = 0.0
        self.stats = {"followed": 0, "covered": 0, "range_scanned": 0, "reorgs": 0, "dirty_refreshed": 0,
                      "bloom_rechecks": 0, "bloom_recovered": 0, "full_refreshes": 0, "block_ms_max": 0.0, "first_block": 0,
                      "unpriced_refreshes": 0}
        # 17.10: отказ цены одного резерва (29–30.09.2026 AaveOracle.getAssetPrice(GNO) ревертил 12–18 ч) не валит
        # книгу: цена — прошлая, резерв помечен; getUserAccountData заёмщика ревертит — позиция прежняя, помечена
        self.unpriced: set[str] = set()                # резервы без цены на последнем чтении
        self.stale_users: set[str] = set()             # getUserAccountData ревертит (пул не может посчитать HF)
        self.on_price = None                           # (резервы_пропали, резервы_вернулись) → TG (Engine)

    # ── конфиг резервов ─────────────────────────────────────────────────────────────────────────
    def load_reserves(self, block: int) -> None:
        r = self.read.eth_call(self.pool_addr, H.enc_reserves_list(), block)
        assets = [a.lower() for a in decode(["address[]"], r.unwrap())[0]]
        provider = "0x" + self.read.eth_call(self.pool_addr, H.enc_provider(), block).unwrap()[12:32].hex()
        calls = [(provider, H.enc_configurator()), (self.net.aave_oracle, H.enc_base_unit())]
        for a in assets:
            calls += [(self.pool_addr, H.enc_reserve_data(a)), (a, H.enc_symbol())]
        out = aggregate(self.read, self.mc, calls, block, parallel=False)
        configurator = "0x" + out[0][12:32].hex()
        base_unit = H.u256(out[1]) or 10 ** 8
        reserves = {}
        for i, a in enumerate(assets):
            rd = H.parse_reserve_data(out[2 + 2 * i])
            c = H.parse_reserve_config(rd["config"])
            tok = self.net.token_by_addr(a)
            try:
                sym = tok.symbol if tok else decode(["string"], out[3 + 2 * i])[0]
            except Exception:                                   # noqa: BLE001 — symbol() bytes32 / нет
                sym = a[:10]
            reserves[a] = H.Reserve(a, sym, rd["id"], rd["a_token"], rd["v_debt"], c["decimals"], c["ltv"], c["lt"],
                                    c["bonus"], c["active"], c["frozen"], c["paused"], c["borrowing"],
                                    c["liq_fee"])
        # e-mode: категории 1..255, пустая категория (lt=0) — конец списка с запасом 4 пустых подряд
        emodes, empty = {}, 0
        for cid in range(1, 256):
            o = aggregate(self.read, self.mc, [(self.pool_addr, H.enc_emode_cfg(cid)),
                                               (self.pool_addr, H.enc_emode_coll(cid)),
                                               (self.pool_addr, H.enc_emode_borr(cid))], block, parallel=False)
            ltv, lt, bonus = decode(["uint16", "uint16", "uint16"], o[0][:96]) if o[0] else (0, 0, 0)
            if lt == 0:
                empty += 1
                if empty >= 4:
                    break
                continue
            empty = 0
            emodes[cid] = H.EMode(cid, ltv, lt, bonus, H.u256(o[1]), H.u256(o[2]))
        with self._lock:
            self.reserves, self.emodes, self.base_unit, self.configurator = reserves, emodes, base_unit, configurator
            self._watch_addrs = sorted({self.pool_addr.lower(), configurator}
                                       | {r.a_token for r in reserves.values()} | {r.v_debt for r in reserves.values()})
        self._t_reserves = time.monotonic()
        self.log(f"резервы @ {block:,}: {len(reserves)} ({', '.join(r.symbol for r in reserves.values())}), "
                 f"e-mode {sorted(emodes)}, конфигуратор {configurator[:10]}, база {base_unit:.0e}")

    # ── заёмщики по Borrow ──────────────────────────────────────────────────────────────────────
    def scan_borrowers(self, lo: int, hi: int, workers: int = 3) -> set[str]:
        """Borrow.onBehalfOf в [lo, hi]. Окно, которое не отдал ни один узел, — исключение (книга с дырой хуже,
        чем книга, которая не стартовала)."""
        def window(a: int, b: int) -> list[dict]:
            flt = {"fromBlock": hex(a), "toBlock": hex(b), "address": self.pool_addr, "topics": [BORROW]}
            r = self.logs.call("eth_getLogs", [flt])
            if r.ok and len(r.value) < LOG_CAP:
                return r.value
            if b - a < 10:
                raise BookError(f"getLogs Borrow {a:,}–{b:,}: {r.status} {r.error[:120] or len(r.value)}")
            step = max(1, (b - a + 1) // 10)
            out = []
            for x in range(a, b + 1, step):
                out += window(x, min(b, x + step - 1))
            return out

        rng = [(x, min(hi, x + self.logs_window - 1)) for x in range(lo, hi + 1, self.logs_window)]
        users: set[str] = set()
        with ThreadPoolExecutor(workers) as ex:
            for lg in ex.map(lambda ab: window(*ab), rng):
                for x in lg:
                    users.add(topic_addr(x["topics"][2]) or "")
        users.discard("")
        self.stats["range_scanned"] += hi - lo + 1
        return users

    # ── состояние позиций ──────────────────────────────────────────────────────────────────────
    def _prices(self, block: int) -> dict[str, int]:
        """Сбой RPC — исключение; реверт getAssetPrice одного резерва — прошлая цена (если была) и пометка."""
        assets = list(self.reserves)
        out = aggregate(self.read, self.mc, [(self.net.aave_oracle, H.enc_price(a)) for a in assets], block,
                        parallel=False)
        res, bad = {}, set()
        for a, o in zip(assets, out):
            v = H.u256(o) if o is not None else 0
            if v:
                res[a] = v
            else:
                bad.add(a)
                if self.prices.get(a):
                    res[a] = self.prices[a]
        if len(bad) == len(assets):
            raise BookError(f"getAssetPrice упал у всех резервов @ {block}")
        self._mark_unpriced(bad, block)
        return res

    def _mark_unpriced(self, bad: set[str], block: int) -> None:
        gone, back = bad - self.unpriced, self.unpriced - bad
        self.unpriced = set(bad)
        if gone or back:
            sym = lambda xs: ", ".join(sorted(self.reserves[a].symbol if a in self.reserves else a[:10] for a in xs))  # noqa: E731
            self.log(f"цены @ {block:,}: " + (f"НЕТ цены {sym(gone)} (прошлая, позиции с ним — без пересчёта) "
                                               if gone else "") + (f"вернулась {sym(back)}" if back else ""))
            if self.journal:
                self.journal.write("unpriced", block=block, gone=sorted(gone), back=sorted(back), now=sorted(bad))
            if self.on_price:
                self.on_price(sym(gone) if gone else "", sym(back) if back else "")

    def refresh(self, users, block: int, prices: dict[str, int] | None = None) -> int:
        """getUserAccountData → полное состояние тем, у кого долг ≥ min_debt; остальные — вон из позиций."""
        users = sorted(users)
        if not users:
            return 0
        acc = aggregate(self.read, self.mc, [(self.pool_addr, H.enc_account(u)) for u in users], block, batch=80)
        min_base = int(self.min_debt_usd * self.base_unit)
        big, gone = [], []
        failed = {u for u, a in zip(users, acc) if a is None}
        if failed and len(failed) == len(users) and len(users) > 1:
            raise BookError(f"getUserAccountData упал у всех {len(users)} @ {block}")
        if failed:                                      # пул ревертит (цена резерва недоступна) — позиция прежняя
            self.stats["unpriced_refreshes"] += 1
        with self._lock:
            self.stale_users = (self.stale_users - set(users)) | failed
        for u, a in zip(users, acc):
            if a is None:
                continue
            t = H.decode_account(a)
            (big if t[1] >= min_base else gone).append((u, t))
        res = list(self.reserves.values())
        calls = []
        for u, _ in big:
            calls += [(self.pool_addr, H.enc_user_cfg(u)), (self.pool_addr, H.enc_user_emode(u))]
            for r in res:
                calls += [(r.a_token, H.enc_balance(u)), (r.v_debt, H.enc_balance(u))]
        out = aggregate(self.read, self.mc, calls, block, batch=300) if calls else []
        per = 2 + 2 * len(res)
        new = {}
        for j, (u, t) in enumerate(big):
            o = out[j * per:(j + 1) * per]
            ucfg, em = H.u256(o[0]), H.u256(o[1])
            p = H.Position(u, block, t[5], t[0], t[1], ucfg, em)
            for i, r in enumerate(res):
                ab, db = H.u256(o[2 + 2 * i]), H.u256(o[3 + 2 * i])
                if ab and H.is_collateral(ucfg, r.id):
                    p.coll[r.asset] = ab
                if db:
                    p.debt[r.asset] = db
            new[u] = p
        with self._lock:
            for u, _ in gone:
                self.positions.pop(u, None)
            self.positions.update(new)
            if prices is not None:
                self.prices = prices
        return len(big)

    def full_refresh(self, block: int) -> None:
        t0 = time.perf_counter()
        prices = self._prices(block)
        n = self.refresh(self.borrowers, block, prices)
        ms = (time.perf_counter() - t0) * 1000
        self._t_full = time.monotonic()
        self.stats["full_refreshes"] += 1
        c = self.candidates()
        hf_min = min((p.hf_f for p in self.positions.values()), default=float("inf"))
        self.log(f"полный пересчёт @ {block:,}: заёмщиков {len(self.borrowers):,}, с долгом ≥ ${self.min_debt_usd:g} "
                 f"{n}, кандидатов {len(c)}, HF_min {hf_min:.4f}, {ms:.0f} мс")
        if self.journal:
            self.journal.write("book", block=block, borrowers=len(self.borrowers), positions=n, cands=len(c),
                               hf_min=round(hf_min, 6), ms=round(ms), skipped=self.skipped(),
                               **{k: v for k, v in self.stats.items() if k != "block_ms_max"})

    # ── старт ───────────────────────────────────────────────────────────────────────────────────
    def sync(self) -> None:
        """Снимок (если тот же пул и сеть) + догон Borrow до головы; иначе — вся история. Затем полный пересчёт."""
        hd = self.read.block_number().unwrap()
        head = self.read.get_block(hd).unwrap()
        snap = self._load_snapshot()
        if snap:
            lo, self.borrowers = snap["block"] + 1, set(snap["borrowers"])
            self.log(f"снимок: {len(self.borrowers):,} заёмщиков @ {snap['block']:,}, догон {hd - lo + 1:,} блоков")
        else:
            lo = self.net.aave_deploy_block or 1
            self.log(f"снимка нет: Borrow с развёртывания {lo:,} до {hd:,}")
        t0 = time.time()
        if lo <= hd:
            self.borrowers |= self.scan_borrowers(lo, hd)
        self.log(f"заёмщиков в истории: {len(self.borrowers):,} ({time.time() - t0:.0f} с)")
        self.load_reserves(hd)
        self.block, self.hash = hd, head["hash"]
        self.stats["first_block"] = self.stats["first_block"] or hd
        self.full_refresh(hd)
        self.save_snapshot()

    # ── инкремент ───────────────────────────────────────────────────────────────────────────────
    def _block_logs(self, hdr: dict) -> list[dict]:
        flt = {"blockHash": hdr["hash"], "address": self._watch_addrs}
        r = self.logs.call("eth_getLogs", [flt])
        # NF (24.10): заголовок из пула read пришёл раньше, чем блок увидели узлы пула logs — «block not found»
        # у всех (2 139 блоков/сутки, 12%; через 1 с все три узла отдают логи). Короткий повтор вместо шага цикла.
        for _ in range(_NF_RETRIES):
            if r.ok or "not found" not in (r.error or "").lower():
                break
            self.stats["logs_nf_retry"] = self.stats.get("logs_nf_retry", 0) + 1
            time.sleep(_NF_SLEEP_S)
            r = self.logs.call("eth_getLogs", [flt])
        if not r.ok:
            raise BookError(f"getLogs блока {int(hdr['number'], 16):,}: {r.status} {r.error[:120]}")
        if r.value or not any(bloom_has(hdr["logsBloom"], a) for a in self._watch_addrs):
            return r.value
        # блум говорит «наши логи могут быть», узел ответил пусто — спрашиваем всех (ложное срабатывание блума
        # тоже бывает: принимаем пустоту, только если ни один узел не дал логов)
        self.stats["bloom_rechecks"] += 1
        alls = self.logs.call_all("eth_getLogs", [flt])
        oks = [x for x in alls if x.ok]
        if not oks:
            raise BookError(f"getLogs блока {int(hdr['number'], 16):,}: все узлы сбой при блуме")
        best = max(oks, key=lambda x: len(x.value)).value
        if best:
            self.stats["bloom_recovered"] += 1      # первый узел промолчал, другой дал логи — настоящая тихая потеря
        return best

    def follow_block(self, n: int) -> bool:
        """Обработать блок n (= self.block + 1). False — не вышло (повторим на следующем шаге)."""
        t0 = time.perf_counter()
        r = self.read.get_block(n)
        if not r.ok or not r.value:
            r = self.logs.get_block(n)
            if not r.ok or not r.value:
                return False
        hdr = r.value
        if hdr["parentHash"] != self.hash:
            self._reorg(n)
            return True
        logs = self._block_logs(hdr)
        reload_res = any(x["address"].lower() == self.configurator for x in logs)
        dirty, new = set(), set()
        for x in logs:
            if x["address"].lower() == self.pool_addr.lower() and x["topics"][0] == BORROW:
                u = topic_addr(x["topics"][2])
                if u and u not in self.borrowers:
                    new.add(u)
            for t in x["topics"][1:]:
                a = topic_addr(t)
                if a:
                    dirty.add(a)
        if reload_res:
            self.log(f"блок {n:,}: лог конфигуратора — перечитываю резервы")
            self.load_reserves(n)
        with self._lock:
            self.borrowers |= new
        dirty = (dirty & self.borrowers) | new
        if dirty:
            self.refresh(dirty, n)
            self.stats["dirty_refreshed"] += len(dirty)
        with self._lock:
            self.block, self.hash = n, hdr["hash"]
        self.stats["followed"] += 1
        self.stats["covered"] += 1
        self.stats["block_ms_max"] = max(self.stats["block_ms_max"], (time.perf_counter() - t0) * 1000)
        return True

    def _reorg(self, n: int) -> None:
        self.stats["reorgs"] += 1
        lo = max(1, self.block - REORG_DEPTH)
        self.log(f"реорг у блока {n:,}: parentHash ≠ наш {self.hash[:10]} — Borrow с {lo:,} + полный пересчёт")
        if self.journal:
            self.journal.write("book_reorg", block=n, from_block=lo)
        hdr = self.read.get_block(n).unwrap()
        self.borrowers |= self.scan_borrowers(lo, n)
        self.stats["covered"] += n - self.block
        self.block, self.hash = n, hdr["hash"]
        self.full_refresh(n)

    def step(self) -> int:
        """Догнать голову. Возвращает число обработанных блоков."""
        hr = self.read.block_number()
        if not hr.ok:
            return 0
        hd = hr.value
        if hd - self.block > self.max_follow_gap:
            self.log(f"отстали на {hd - self.block} блоков — догон окном Borrow {self.block + 1:,}–{hd:,} + полный")
            self.borrowers |= self.scan_borrowers(self.block + 1, hd)
            self.stats["covered"] += hd - self.block
            self.block, self.hash = hd, self.read.get_block(hd).unwrap()["hash"]
            self.full_refresh(hd)
            return 1
        done = 0
        while self.block < hd:
            try:
                ok = self.follow_block(self.block + 1)
            except Exception as e:                              # noqa: BLE001 — блок не обработан: повтор, не пропуск
                self.log(f"блок {self.block + 1:,}: {type(e).__name__}: {str(e)[:160]}")
                ok = False
            if not ok:
                break
            done += 1
        now = time.monotonic()
        if now - self._t_reserves >= self.reserves_refresh_s:
            self.load_reserves(self.block)
        if now - self._t_full >= self.full_refresh_s:
            self.full_refresh(self.block)
            self.save_snapshot()
        return done

    def run(self, stop: threading.Event, poll_s: float = 1.0) -> None:
        while not stop.is_set():
            try:
                self.step()
            except Exception as e:                              # noqa: BLE001 — шаг упал целиком: следующий шаг повторит
                self.log(f"книга: шаг {type(e).__name__}: {str(e)[:200]}")
            stop.wait(poll_s)

    # ── выход ───────────────────────────────────────────────────────────────────────────────────
    def candidates(self, watch_hf: int | None = None) -> list[H.Position]:
        lim = self.watch_hf if watch_hf is None else watch_hf
        with self._lock:
            return sorted((p for p in self.positions.values() if p.hf < lim), key=lambda p: p.hf)

    def usd(self, base: int) -> float:
        return base / self.base_unit

    def skipped(self) -> int:
        """Блоки после старта, не покрытые ни слежением, ни окном Borrow (по построению 0 — счётчик это проверяет)."""
        return (self.block - self.stats["first_block"]) - self.stats["covered"] if self.stats["first_block"] else 0

    # ── снимок ──────────────────────────────────────────────────────────────────────────────────
    def save_snapshot(self) -> None:
        with self._lock:
            d = {"v": SNAP_VERSION, "chain": self.net.chain_id, "pool": self.pool_addr.lower(), "block": self.block,
                 "hash": self.hash, "borrowers": sorted(self.borrowers), "saved": time.strftime("%F %T UTC", time.gmtime())}
        self.snap_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.snap_path.with_suffix(".tmp")
        with gzip.open(tmp, "wt") as f:
            json.dump(d, f)
        tmp.replace(self.snap_path)

    def _load_snapshot(self) -> dict | None:
        try:
            with gzip.open(self.snap_path, "rt") as f:
                d = json.load(f)
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        if d.get("v") != SNAP_VERSION or d.get("chain") != self.net.chain_id or d.get("pool") != self.pool_addr.lower():
            self.log(f"снимок {self.snap_path} не от этого пула/сети — игнорирую")
            return None
        return d


# ── CLI приёмки S2 ──────────────────────────────────────────────────────────────────────────────
def _report(b: Book) -> dict:
    pos = list(b.positions.values())
    usd = b.usd
    D = sum(usd(p.debt_base) for p in pos)

    def band(x):
        s = [p for p in pos if p.hf_f < x]
        return len(s), sum(usd(p.debt_base) for p in s)
    r = {"block": b.block, "borrowers": len(b.borrowers), "positions": len(pos), "debt_usd": round(D),
         "hf<1.05": band(1.05), "hf<1.1": band(1.1), "hf<1.2": band(1.2), "cands": len(b.candidates())}
    print(f"книга @ {b.block:,}: заёмщиков в истории {r['borrowers']:,}; позиций с долгом ≥ ${b.min_debt_usd:g}: "
          f"{r['positions']}, долг ${D:,.0f}")
    for k in ("hf<1.05", "hf<1.1", "hf<1.2"):
        print(f"  {k}: {r[k][0]} позиций, ${r[k][1]:,.0f}")
    print(f"  кандидатов (HF < {b.watch_hf / H.WAD:g}): {r['cands']}")
    return r


def _verify(b: Book) -> dict:
    """HF книги (локально из балансов × цен × LT, e-mode) против getUserAccountData того же блока."""
    worst, bad, n = 0.0, [], 0
    for p in b.positions.values():
        if not p.debt:
            continue
        coll, debt, hf = H.local_account(p, b.reserves, b.emodes, b.prices)
        rel = abs(hf - p.hf) / p.hf if p.hf else 0.0
        n += 1
        worst = max(worst, rel)
        if rel > 1e-9:
            bad.append((p.user, p.hf / H.WAD, hf / H.WAD, rel, coll - p.coll_base, debt - p.debt_base))
    print(f"сверка HF @ {b.block:,}: позиций {n}, max |Δ|/HF = {worst:.2e}, > 1e-9: {len(bad)}")
    for x in sorted(bad, key=lambda x: -x[3])[:10]:
        print(f"  {x[0]} HF пул {x[1]:.12f} книга {x[2]:.12f} Δ {x[3]:.1e} (Δколл {x[4]}, Δдолг {x[5]} ед. базы)")
    return {"n": n, "max_rel": worst, "bad": len(bad)}


def main():
    ap = argparse.ArgumentParser(description="Книга Aave V3: sync / verify / follow (приёмка S2)")
    ap.add_argument("cmd", choices=["sync", "verify", "follow"])
    ap.add_argument("--network", default="gnosis")
    ap.add_argument("--env")
    ap.add_argument("--seconds", type=float, default=3600)
    ap.add_argument("--snap")
    ap.add_argument("--journal")
    a = ap.parse_args()
    net = config.load(a.network, a.env)
    jr = Journal(a.journal or config.ROOT / "data" / "journal.jsonl")

    def log(m):
        print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", flush=True)
    b = Book(net, journal=jr, snap_path=Path(a.snap) if a.snap else None, log=log)
    b.sync()
    _report(b)
    if a.cmd in ("verify", "follow"):
        _verify(b)
    if a.cmd == "follow":
        start, t_end = b.block, time.time() + a.seconds
        while time.time() < t_end:
            b.step()
            time.sleep(1.0)
        st = b.stats
        print(f"\nслежение {a.seconds:.0f} с: блоки {start:,}→{b.block:,} = {b.block - start}, по одному "
              f"{st['followed']}, реоргов {st['reorgs']}, перепроверок блума {st['bloom_rechecks']} (второй узел дал логи {st['bloom_recovered']}), грязных "
              f"перечитано {st['dirty_refreshed']}, полных пересчётов {st['full_refreshes']}, блок max "
              f"{st['block_ms_max']:.0f} мс")
        print(f"блоков пропущено: {b.skipped()}")
        jr.write("book_follow", start=start, end=b.block, skipped=b.skipped(), **st)
        r, v = _report(b), _verify(b)
        if net.tg_token:
            from core.tg import TG
            TG(net.tg_token, net.tg_chat, tag=net.tag, server=net.server_name).send_now(
                f"📗 S2 книга: слежение {a.seconds / 60:.0f} мин, блоки {start:,}→{b.block:,}, по одному "
                f"{st['followed']}, пропущено {b.skipped()}, реоргов {st['reorgs']}, блум-перепроверок "
                f"{st['bloom_rechecks']}, блок max {st['block_ms_max']:.0f} мс\n"
                f"позиций ≥ ${b.min_debt_usd:g}: {r['positions']}, долг ${r['debt_usd']:,}; HF<1.1: {r['hf<1.1'][0]}; "
                f"кандидатов {r['cands']}\nсверка HF: {v['n']} позиций, max Δ {v['max_rel']:.1e}, > 1e-9: {v['bad']}")

if __name__ == "__main__":
    main()
