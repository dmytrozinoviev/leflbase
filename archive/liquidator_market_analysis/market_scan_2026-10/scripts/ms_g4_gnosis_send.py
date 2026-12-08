#!/usr/bin/env python3
"""G4 (14.10): Gnosis — тест отправки: встаёт ли наша tx в тот же блок вплотную за transmit Chainlink (README §8, §8.2).

Триггер — transmit Aave-фида в блоке `pending` (rpc.gnosischain.com, gateway.fm; G1: 94% tx видны так заранее).
Transmit на Gnosis — legacy-tx через forwarder `forward(address,bytes)` 0x6fadcf72 (arg0 = агрегатор), цена
gasPrice ≈ 1.5 gwei + base. На него — пустая tx себе (21000 газа, type 2, maxFee = maxPrio = цена цели − δ):
    δ = 1 wei — как бэкраннер 0x378b159c (место под потолком);
    δ = 0     — вровень с transmit (порядок при равной ставке решает клиент валидатора: время прихода / хеш).
Плечи δ по кругу. Контроль — то же к случайной tx из `pending` (не transmit): даёт много точек «равная / −1 wei
ставка → встали ли сразу за целью» без ожидания transmit (≈ 2 в час). В полёте одна tx (nonce без дыр); триггер во
время полёта пропускается и считается.

Мера: блок и индекс нашей tx против блока и индекса цели (rel = наш idx − idx цели; 1 = вплотную), кто встал между,
клиент блока (extraData), задержка «увидели цель → отправка» и момент отправки от начала слота блока цели.

    python ms_g4_gnosis_send.py --dry --minutes 3                     # без ключа и отправки (смоук триггеров)
    python ms_g4_gnosis_send.py --keyfile ~/research/ms/.env.gnosis_probe --minutes 1440 --out @DIR@/g4.json.gz
"""
import argparse, gzip, http.client, json, os, random, sys, threading, time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

CHAIN_ID = 100
AGG = {  # Aave V3 Gnosis → AccessControlledOCR2Aggregator (G0 14.10)
    "0x89baf01d6e78b1f76922096f711430db2defbba2": "ETH/USD",
    "0xe2cd6230a5168932a7908a97e0a84a5e76ac6854": "GNO/USD",
    "0xd24b7ab13ae7cd8871806f0a1b1ae66c0a225ac2": "USDC/USD",
    "0xe034125d3c8cccaff97f498f166ff98cd839ee4c": "DAI/USD",
    "0x0593d34ecb0b490551b8104f93735084b3e1fa49": "EUR/USD",
}
FORWARD = "0x6fadcf72"
BACKRUNNER = "0x378b159c2e710e8bc40c9207d72913e70c622d82"
PENDING = {"gnosischain": "https://rpc.gnosischain.com", "gateway": "https://rpc.gnosis.gateway.fm"}
SEND = {"gnosischain": "https://rpc.gnosischain.com", "gateway": "https://rpc.gnosis.gateway.fm",
        "drpc": "https://gnosis.drpc.org"}      # publicnode: sendRaw — таймауты и 429 (смоук 14.10)
MAIN = "https://rpc.gnosischain.com"
GWEI = 10 ** 9

recs = []
skipped = Counter()
errs = Counter()
seen = {}                       # hash → (t, источник) первого появления в pending
trig = set()                    # хеши целей, на которые уже стреляли / решали
snap = {"txs": [], "base": 0, "n": 0}
lock = threading.Lock()


def log(m):
    print(f"[{time.strftime('%H:%M:%S', time.gmtime())}Z] {m}", file=sys.stderr, flush=True)


class Node:
    """Постоянное HTTPS-соединение (keep-alive), переподключение при ошибке. Одно соединение — один поток."""

    def __init__(self, url):
        u = urlparse(url)
        self.host, self.path = u.netloc, u.path or "/"
        self.c = None
        self.lk = threading.Lock()

    def call(self, m, p, timeout=10):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p})
        with self.lk:
            for attempt in (0, 1):
                try:
                    if self.c is None:
                        self.c = http.client.HTTPSConnection(self.host, timeout=timeout)
                    self.c.timeout = timeout
                    self.c.request("POST", self.path, body, {"Content-Type": "application/json", "User-Agent": "g4/1"})
                    r = json.loads(self.c.getresponse().read())
                    break
                except Exception:                       # noqa: BLE001
                    self.c = None
                    if attempt:
                        raise
        if "error" in r:
            raise RuntimeError(str(r["error"])[:160])
        return r["result"]


main_node = Node(MAIN)


def rpc(m, p, timeout=10):
    return main_node.call(m, p, timeout)


def price(tx, base):
    """Эффективная цена газа tx при base (на неё сортирует валидатор: tip = price − base)."""
    if tx.get("maxFeePerGas") and int(tx.get("type", "0x0"), 16) >= 2:
        return min(int(tx["maxFeePerGas"], 16), base + int(tx["maxPriorityFeePerGas"], 16))
    return int(tx["gasPrice"], 16)


def feed_of(tx):
    to = (tx.get("to") or "").lower()
    if to in AGG:
        return AGG[to]
    inp = tx.get("input") or ""
    if inp.startswith(FORWARD) and len(inp) >= 74:
        return AGG.get("0x" + inp[34:74].lower())
    return None


def loadkey(path):
    for ln in open(os.path.expanduser(path)):
        if ln.startswith("GNOSIS_PROBE_KEY="):
            return ln.split("=", 1)[1].strip()
    sys.exit(f"нет GNOSIS_PROBE_KEY в {path}")


class Sender:
    def __init__(self, a):
        self.a = a
        self.dry = a.dry
        self.busy = False
        self.deltas = [int(x) for x in a.deltas.split(",")]
        self.rr = Counter()
        self.n = 0
        self.spent = 0
        self.nodes = {k: Node(u) for k, u in SEND.items()}
        self.pool = ThreadPoolExecutor(len(SEND))
        if not self.dry:
            from eth_account import Account
            self.acct = Account.from_key(loadkey(a.keyfile))
            self.addr = self.acct.address.lower()
        else:
            self.addr = "0x" + "0" * 40

    def init(self):
        cid = int(rpc("eth_chainId", []), 16)
        assert cid == CHAIN_ID, cid
        if self.dry:
            return
        self.nonce = int(rpc("eth_getTransactionCount", [self.addr, "latest"]), 16)
        pend = int(rpc("eth_getTransactionCount", [self.addr, "pending"]), 16)
        bal = int(rpc("eth_getBalance", [self.addr, "latest"]), 16)
        per = 21000 * int(1.5 * GWEI)
        log(f"адрес {self.addr}, nonce {self.nonce} (pending {pend}), баланс {bal / 1e18:.4f} xDAI, ≈ {per / 1e18:.6f} xDAI "
            f"на tx при 1.5 gwei, хватит на {bal // per} tx")
        if pend != self.nonce:
            sys.exit("в пуле висит наша tx (nonce pending ≠ latest) — дождись или замени")
        if bal < per * 50:
            sys.exit("баланса меньше чем на 50 tx — пополни адрес")

    def sign(self, p):
        tx = {"type": 2, "chainId": CHAIN_ID, "nonce": self.nonce, "to": self.acct.address, "value": 0, "gas": 21000,
              "data": b"", "maxPriorityFeePerGas": p, "maxFeePerGas": p}
        s = self.acct.sign_transaction(tx)
        raw = getattr(s, "raw_transaction", None) or s.rawTransaction
        return "0x" + raw.hex().removeprefix("0x"), "0x" + s.hash.hex().removeprefix("0x")

    def fire(self, kind, tgt, base, pend_n, t_seen, src):
        with lock:
            if self.busy:
                skipped[kind] += 1
                return
            if self.n >= self.a.max_tx:
                skipped["max_tx " + kind] += 1
                return
            self.busy = True
        t0 = time.time()
        d = self.deltas[self.rr[kind] % len(self.deltas)]
        self.rr[kind] += 1
        tp = price(tgt, base)
        p = tp - d
        rec = {"kind": kind, "delta": d, "target": tgt["hash"].lower(), "feed": feed_of(tgt), "t_from": tgt["from"].lower(),
               "t_to": (tgt.get("to") or "").lower(), "t_type": int(tgt.get("type", "0x0"), 16), "t_price": tp,
               "base": base, "pend_n": pend_n, "t_seen": t_seen, "src": src, "price": p}
        if p > self.a.max_gwei * GWEI or p <= base:
            rec["skip"] = "цена вне коридора"
            skipped["цена " + kind] += 1
            recs.append(rec)
            self.busy = False
            return
        if self.dry:
            rec["dry"] = True
            rec["t_send"] = time.time()
            recs.append(rec)
            self.busy = False
            return
        raw, h = self.sign(p)
        rec["t_send"] = t_send = time.time()
        rec["sign_ms"] = (t_send - t0) * 1000
        rec["tx"], rec["nonce"] = h, self.nonce
        self.n += 1

        def one(k):
            try:
                self.nodes[k].call("eth_sendRawTransaction", [raw], 4)
                return k, (time.time() - t_send) * 1000, ""
            except Exception as e:                      # noqa: BLE001
                return k, (time.time() - t_send) * 1000, str(e)[:120]

        res = list(self.pool.map(one, SEND))
        rec["acks"] = {k: [ms, e] for k, ms, e in res}
        recs.append(rec)
        # «already known» / «nonce too low» от второго узла — норма: tx уже разошлась по p2p
        if all(e and "known" not in e.lower() for _, _, e in res):
            rec["not_sent"] = True
            self.n -= 1
            self.busy = False
            return
        threading.Thread(target=self.track, args=(rec,), daemon=True).start()

    def track(self, rec):
        t_end = time.time() + 90
        r = None
        while time.time() < t_end:
            time.sleep(0.5)
            try:
                r = rpc("eth_getTransactionReceipt", [rec["tx"]])
            except Exception as e:                      # noqa: BLE001
                errs["receipt"] += 1
            if r:
                break
        if r:
            rec["t_receipt"] = time.time()
            rec["blk"] = int(r["blockNumber"], 16)
            rec["idx"] = int(r["transactionIndex"], 16)
            self.spent += int(r["gasUsed"], 16) * int(r.get("effectiveGasPrice", "0x0"), 16)
            self.nonce += 1
            try:
                self.locate(rec)
            except Exception as e:                      # noqa: BLE001
                errs["locate"] += 1
                log(f"locate: {str(e)[:100]}")
        else:
            rec["lost"] = True
            log(f"tx {rec['tx']} не включена за 90 с — пересинхронизирую nonce")
            try:
                self.nonce = int(rpc("eth_getTransactionCount", [self.addr, "latest"]), 16)
                if int(rpc("eth_getTransactionCount", [self.addr, "pending"]), 16) != self.nonce:
                    log("наша tx висит в пуле — останов (ставка ниже рынка?)")
                    finish(self.a, self)
            except Exception as e:                      # noqa: BLE001
                log(f"nonce: {str(e)[:80]} — останов")
                finish(self.a, self)
        self.busy = False

    def locate(self, rec):
        b = rpc("eth_getBlockByNumber", [hex(rec["blk"]), True], 15)
        txs = b["transactions"]
        rec["ntx"] = len(txs)
        rec["ts"] = int(b["timestamp"], 16)
        rec["client"] = bytes.fromhex(b["extraData"][2:]).decode("latin1").split("/")[0].split(" v")[0][:24]
        rec["miner"] = b["miner"].lower()
        hs = [t["hash"].lower() for t in txs]
        if rec["target"] in hs:
            ti = hs.index(rec["target"])
            rec["t_blk"], rec["t_idx"] = rec["blk"], ti
            lo, hi = sorted((ti, rec["idx"]))
            rec["between"] = [[(t.get("to") or "").lower(), price(t, int(b["baseFeePerGas"], 16))] for t in txs[lo + 1:hi]]
        else:
            tr = rpc("eth_getTransactionReceipt", [rec["target"]])
            if tr:
                rec["t_blk"], rec["t_idx"] = int(tr["blockNumber"], 16), int(tr["transactionIndex"], 16)
        rec["br_idx"] = [i for i, t in enumerate(txs) if (t.get("to") or "").lower() == BACKRUNNER]


def poll_pending(name, url, stop, every, sender, offset):
    node = Node(url)
    time.sleep(offset)
    while time.time() < stop:
        t0 = time.time()
        try:
            b = node.call("eth_getBlockByNumber", ["pending", True], 5)
            t = time.time()
            base = int(b.get("baseFeePerGas") or "0x0", 16)
            pn = int(b["number"], 16) if b.get("number") else None
            txs = b.get("transactions") or []
            fire = []
            with lock:
                if name == "gnosischain" or not snap["txs"]:
                    snap.update(txs=txs, base=base, n=pn)
                for tx in txs:
                    h = tx["hash"].lower()
                    if h not in seen:
                        seen[h] = (t, name)
                        if feed_of(tx) and h not in trig:
                            trig.add(h)
                            fire.append(tx)
            for tx in fire:
                log(f"transmit {feed_of(tx)} в pending {pn} ({name}), цена {price(tx, base)} wei")
                sender.fire("T", tx, base, pn, t, name)
        except Exception as e:                          # noqa: BLE001
            errs["pending " + name] += 1
            if errs["pending " + name] % 50 == 1:
                log(f"pending {name}: {str(e)[:90]}")
        time.sleep(max(0.0, every - (time.time() - t0)))


def control(stop, sender, lo, hi):
    time.sleep(10)
    while time.time() < stop:
        time.sleep(random.uniform(lo, hi))
        with lock:
            base, pn = snap["base"], snap["n"]
            cand = [t for t in snap["txs"] if not feed_of(t) and (t.get("from") or "").lower() != sender.addr
                    and t["hash"].lower() not in trig and GWEI <= price(t, base) <= sender.a.max_gwei * GWEI
                    and time.time() - seen.get(t["hash"].lower(), (0,))[0] < 3]     # свежие: старые в pending — застрявшие
        if not cand:
            skipped["C нет кандидата"] += 1
            continue
        tx = random.choice(cand)
        h = tx["hash"].lower()
        trig.add(h)
        sender.fire("C", tx, base, pn, seen.get(h, (None,))[0], "ctl")


def q(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else float("nan")


def report(a, s):
    done = [r for r in recs if "blk" in r]
    print(f"G4 Gnosis, {a.minutes:.0f} мин{' (DRY)' if a.dry else ''}: целей T {s.rr['T']} / C {s.rr['C']}, отправлено {s.n}, "
          f"включено {len(done)}, потеряно {sum(1 for r in recs if r.get('lost'))}, не приняты узлами "
          f"{sum(1 for r in recs if r.get('not_sent'))}, пропуски {dict(skipped)}, ошибки {dict(errs)}")
    if not a.dry:
        print(f"потрачено {s.spent / 1e18:.6f} xDAI; плечи δ = {a.deltas} wei; адрес {s.addr}")
    T = [r for r in recs if r["kind"] == "T"]
    if T:
        print("transmit-цели: " + ", ".join(f"{k} {v}" for k, v in Counter(r["feed"] for r in T).items()) +
              "; первым увидел: " + ", ".join(f"{k} {v}" for k, v in Counter(r["src"] for r in T).items()))
    lat = [(r["t_send"] - r["t_seen"]) * 1000 for r in T if r.get("t_send") and r.get("t_seen")]
    if lat:
        print(f"увидели transmit → отправка, мс: p50 {q(lat, .5):.1f} p90 {q(lat, .9):.1f}")
    sg = [r["sign_ms"] for r in recs if "sign_ms" in r]
    if sg:
        print(f"подпись, мс: p50 {q(sg, .5):.1f} p90 {q(sg, .9):.1f}")

    for kind, title in (("T", "ТРИГГЕР (transmit в pending)"), ("C", "КОНТРОЛЬ (случайная tx из pending)")):
        rs = [r for r in done if r["kind"] == kind]
        if not rs:
            continue
        print(f"\n{title}: n={len(rs)}")
        for d in sorted({r["delta"] for r in rs}) + ["ВСЕ"]:
            sub = rs if d == "ВСЕ" else [r for r in rs if r["delta"] == d]
            same = [r for r in sub if r.get("t_blk") == r["blk"]]
            rel = Counter(max(-1, min(3, r["idx"] - r["t_idx"])) for r in same)
            db = Counter(r["blk"] - r["t_blk"] for r in sub if r.get("t_blk") is not None and r["blk"] != r["t_blk"])
            lbl = f"δ={d}" if d != "ВСЕ" else "ВСЕ"
            print(f"  {lbl:<5} n={len(sub):<4} в блоке цели {len(same) / len(sub):4.0%}; там: вплотную {rel.get(1, 0) / max(1, len(same)):4.0%}, "
                  f"через 1+ tx {sum(v for k, v in rel.items() if k >= 2) / max(1, len(same)):4.0%}, ДО цели {rel.get(-1, 0) / max(1, len(same)):4.0%}"
                  f"; другой блок (наш − цели): {dict(sorted(db.items()))}; цель не найдена {sum(1 for r in sub if r.get('t_blk') is None)}")
        same = [r for r in rs if r.get("t_blk") == r["blk"]]
        if same:
            print("  по клиенту блока (в блоке цели): вплотную / до цели / n")
            for c in sorted({r["client"] for r in same}):
                for d in sorted({r["delta"] for r in same}):
                    sub = [r for r in same if r["client"] == c and r["delta"] == d]
                    if sub:
                        print(f"    {c:<14} δ={d}  {sum(1 for r in sub if r['idx'] - r['t_idx'] == 1) / len(sub):4.0%}  "
                              f"{sum(1 for r in sub if r['idx'] < r['t_idx']) / len(sub):4.0%}  n={len(sub)}")
            btw = Counter(t for r in same for t, _ in r.get("between", []))
            if btw:
                print("  кто встал между целью и нами (to): " + ", ".join(f"{k[:10]} {v}" for k, v in btw.most_common(6)))
        slot = [((r["t_send"] - r["ts"]) * 1000, r.get("t_blk") == r["blk"]) for r in rs if r.get("t_blk") is not None]
        if slot:
            print("  отправка от начала слота блока цели, мс → доля в блоке цели:")
            bk = defaultdict(list)
            for x, ok in slot:
                bk[max(-5000, min(1000, int(x // 1000) * 1000))].append(ok)
            for k in sorted(bk):
                print(f"    {k:>6}…{k + 1000:<6} n={len(bk[k]):<4} {sum(bk[k]) / len(bk[k]):.0%}")
        if kind == "T":
            br = [r for r in same if r.get("br_idx")]
            if br:
                pos = Counter(("мы выше" if r["idx"] < min(r["br_idx"]) else "бот выше") + f" δ={r['delta']}" for r in br)
                print(f"  бэкраннер {BACKRUNNER[:10]} в блоке цели: {len(br)} из {len(same)}; {dict(pos)}")
    acks, aerr = defaultdict(list), Counter()
    for r in recs:
        for k, (ms, e) in (r.get("acks") or {}).items():
            if e:
                aerr[(k, e[:50])] += 1
            else:
                acks[k].append(ms)
    for k, l in sorted(acks.items()):
        print(f"ответ узла {k:<12}: p50 {q(l, .5):.0f} p90 {q(l, .9):.0f} мс (n={len(l)})")
    if aerr:
        print(f"ошибки отправки: {dict(aerr)}")


_fin = threading.Lock()


def finish(a, s, code=2):
    if not _fin.acquire(blocking=False):
        return
    if a.out:
        json.dump({"recs": recs, "errs": errs, "skipped": skipped}, gzip.open(a.out, "wt"))
    report(a, s)
    sys.stdout.flush()
    os._exit(code)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--keyfile", default="~/research/ms/.env.gnosis_probe")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--minutes", type=float, default=1440)
    ap.add_argument("--poll", type=float, default=0.4, help="опрос pending каждого узла, с")
    ap.add_argument("--deltas", default="1,0", help="ставка ниже цены цели на δ wei, по кругу")
    ap.add_argument("--ctl", default="60,180", help="интервал контрольных tx, с (равномерно); 0,0 — без контроля")
    ap.add_argument("--max-gwei", type=float, default=5.0, help="потолок нашей цены; контроль берёт цели 1…max gwei")
    ap.add_argument("--max-tx", type=int, default=1500)
    ap.add_argument("--out", default="")
    a = ap.parse_args()
    s = Sender(a)
    s.init()
    stop = time.time() + a.minutes * 60
    th = [threading.Thread(target=poll_pending, args=(k, u, stop, a.poll, s, i * a.poll / len(PENDING)), daemon=True)
          for i, (k, u) in enumerate(PENDING.items())]
    lo, hi = map(float, a.ctl.split(","))
    if hi > 0:
        th.append(threading.Thread(target=control, args=(stop, s, lo, hi), daemon=True))
    for t in th:
        t.start()
    last = time.time()
    while time.time() < stop:
        time.sleep(5)
        if time.time() - last > 3600:
            last = time.time()
            log(f"час: целей T {s.rr['T']} / C {s.rr['C']}, отправлено {s.n}, включено {sum(1 for r in recs if 'blk' in r)}, "
                f"потрачено {s.spent / 1e18:.5f} xDAI, ошибки {dict(errs)}")
    t_end = time.time() + 95                            # дождаться квитанции последней tx
    while s.busy and time.time() < t_end:
        time.sleep(0.5)
    finish(a, s, 0)


if __name__ == "__main__":
    main()
