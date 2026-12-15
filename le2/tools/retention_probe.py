"""Проба удержания R0 (сессия 1, G0): доживает ли стоящая validity tx в пуле секвенсера до момента, когда её условие
станет истинным, и встаёт ли тогда в блок триггера.

Сценарий — Radar `research/s7/retention_probe.py` (22.11) с ловушками `research/q1/validity_floor_probe.py` (02.12):
  P — кошелёк роли probe (из .env). На каждую пару — СВЕЖИЙ кошелёк B (иначе «already known»), P доливает ему ровно
      на одну tx, после пары остаток возвращается на P;
  B — validity tx «перевод себе 0 ETH», условия: WETH.balanceOf[P] (слот хранилища) > текущего И block ≤ дедлайн;
      чаевые τ, maxFee = max(base×4 + τ, 1.3 gwei) — пол G10 (проба MF 22.11: maxFee 0.75 → 0/4, ≥1.0 → 16/16);
  A — триггер: P делает WETH.deposit(1 wei) обычной tx через `delay` секунд после постановки B.
Исход пары: «за триггером» (тот же блок, idx больше) / «позже» (+k блоков) / «раньше» (условие было истинно до A —
пара не в счёт) / «не легла». Порог плана (§0 п.7 документа сессий): < 80% «за триггером» — пересмотр плана.

Один EOA — один исполнитель: пробу не запускать одновременно с `tools.vt_probe` и с движком при [probe] enabled.
Ключи свежих B пишутся в data/retention/keys_<время>.json (chmod 600) ДО долива — остатки можно собрать вручную.

    python -m tools.retention_probe                       сухо: кошелёк, пары, худший расход
    python -m tools.retention_probe --go                  отправить → data/retention/<время>.jsonl + итог в TG
    python -m tools.retention_probe --tips 2,5 --delays 2,6,12 --reps 3 --extra-tips 20
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import os
import time
from pathlib import Path

from eth_account import Account
from eth_utils import keccak

from chain import rpc
from chain.gas import Gas
from chain.signer import Signer, require_coincurve
from exec.validity import ValiditySender, pred_block, pred_storage
from ops import config as cfgmod
from ops.tg import TG, tr_time

GWEI = 10**9
WETH = "0x4200000000000000000000000000000000000006"
DEPOSIT = bytes.fromhex("d0e30db0")
WETH_BAL_SLOT = 3                      # WETH9: mapping balanceOf — слот 3 (проба 05.11, 23/23)
MAXFEE_FLOOR = int(1.3 * GWEI)         # G10
TIP_A = GWEI // 100                    # триггер: 0.01 gwei, обычная tx
GAS_B, GAS_A, GAS_X = 21000, 60000, 21000
WINDOW = 70                            # дедлайн B — голова + 70 блоков (секвенсер mainnet: ≤ 75 = 15 с)


def bal_slot(holder: str) -> int:
    return int.from_bytes(keccak(bytes(12) + bytes.fromhex(holder[2:]) + WETH_BAL_SLOT.to_bytes(32, "big")), "big")


def trials(tips: list[float], delays: list[float], reps: int, extra: list[float]) -> list[tuple[float, float]]:
    out = [(t, d) for _, d, t in itertools.product(range(reps), delays, tips)]
    return out + [(t, d) for t in extra for d in delays]


def worst_cost_wei(plan: list[tuple[float, float]], base: int, l1: int) -> int:
    """Худший расход: каждая B ложится по своей цене, A и два перевода — по низкой; L1 на каждую tx."""
    b = sum(GAS_B * (base + int(t * GWEI)) for t, _ in plan)
    small = len(plan) * (GAS_A * (base + TIP_A) + 2 * GAS_X * (base + TIP_A))
    return b + small + len(plan) * 4 * l1


class Rejected(rpc.RpcError):
    """Явный отказ узла (NEG): tx точно не принята."""


class Probe:
    def __init__(self, cfg: cfgmod.Config, out: Path, keys_path: Path):
        self.cfg = cfg
        # холодный пул: только бесключевые — config.load() без keyed; ключи у движка, пробы квоты не жгут (владелец 15.12)
        self.read = rpc.Pool(cfg.read_urls, "read", cfg.rpc.timeout_s, spread=True)
        self.seq = rpc.Node(cfg.rpc.sequencer, cfg.rpc.timeout_s, "seq")
        self.sender = ValiditySender(cfg.rpc.sequencer, cfg.rpc.vt_fallback, cfg.vt.hedge_ms, cfg.vt.send_timeout_s)
        self.gas = Gas(self.read, cfg.chain.gas_oracle)
        key = cfg.keys.get("probe")
        if not key:
            raise SystemExit("нет LE2_KEY_PROBE в .env и probe в [fleet.wallets]")
        self.p = Signer(key, cfg.chain.id)
        self.out, self.keys_path = out, keys_path
        self.nonce_p = 0

    async def close(self) -> None:
        await asyncio.gather(self.read.close(), self.seq.close(), self.sender.close(), return_exceptions=True)

    async def head(self) -> int:
        """Голова — максимум по узлам: бесплатный узел бывает позади (ловушка Q1)."""
        rs = await self.read.call_all("eth_blockNumber", [])
        ns = [int(r.value, 16) for r in rs if r.ok]
        if not ns:
            raise rpc.RpcError("голова не прочитана")
        return max(ns)

    async def chain_nonce(self, addr: str) -> int:
        """Счётчик nonce на latest — максимум по узлам (отставший узел не должен решать «не легла»)."""
        rs = await self.read.call_all("eth_getTransactionCount", [addr, "latest"])
        ns = [int(r.value, 16) for r in rs if r.ok]
        if not ns:
            raise rpc.RpcError("nonce не прочитан")
        return max(ns)

    async def chain_balance(self, addr: str) -> int:
        rs = await self.read.call_all("eth_getBalance", [addr, "latest"])
        vs = [int(r.value, 16) for r in rs if r.ok]
        if not vs:
            raise rpc.RpcError("баланс не прочитан")
        return max(vs)            # отставший узел видит баланс до долива; лишнее — отказ сбора (виден), не потеря

    async def sync_nonce_p(self, wait_s: float = 30.0) -> None:
        """После сбоя: ждём, пока цепь догонит локальный счётчик P (tx могла быть принята без ответа); не догнала за
        wait_s — tx не легла, берём счётчик цепи. Сбой чтения — счётчик не трогаем."""
        t_end = time.time() + wait_s
        while True:
            try:
                n = await self.chain_nonce(self.p.address)
            except rpc.RpcError:
                n = None
            if n is not None and (n >= self.nonce_p or time.time() > t_end):
                self.nonce_p = n
                return
            if time.time() > t_end:
                return
            await asyncio.sleep(1)

    async def send_p(self, raw: bytes) -> None:
        """Обычная tx с P: nonce считаем занятым ДО отправки; откат — только при явном отказе секвенсера (NEG)."""
        self.nonce_p += 1
        try:
            await self.send_plain(raw)
        except Rejected:
            self.nonce_p -= 1
            raise

    async def base_fee(self) -> int:
        return int((await self.read.get_block("latest")).unwrap()["baseFeePerGas"], 16)

    async def send_plain(self, raw: bytes) -> str:
        r = await self.seq.call("eth_sendRawTransaction", ["0x" + raw.hex()])
        if r.status == rpc.NEG:
            raise Rejected(f"eth_sendRawTransaction отказ: {r.error[:160]}")
        if not r.ok:                                    # транспорт: tx могла уйти — судит счётчик nonce
            raise rpc.RpcError(f"eth_sendRawTransaction: {r.error[:160]}")
        return r.value

    async def receipt(self, h: str, timeout_s: float) -> dict | None:
        t_end = time.time() + timeout_s
        while time.time() < t_end:
            r = await self.read.receipt(h)
            if r.ok and r.value:
                return r.value
            await asyncio.sleep(0.4)
        return None

    def save_key(self, acct) -> None:
        keys = json.loads(self.keys_path.read_text()) if self.keys_path.exists() else []
        keys.append({"address": acct.address, "key": acct.key.hex()})
        tmp = self.keys_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(keys))
        tmp.replace(self.keys_path)

    async def pair(self, i: int, tip_gwei: float, delay: float) -> dict:
        rec: dict = {"i": i, "tip": tip_gwei, "delay": delay, "outcome": "error"}
        b: Signer | None = None
        base = 0
        try:
            base = await self.base_fee()
            tip = int(tip_gwei * GWEI)
            mf_b = max(base * 4 + tip, MAXFEE_FLOOR)
            mf_x = base * 4 + TIP_A
            l1 = await self.gas.l1_fee(200) or 10**12
            b_acct = Account.create()
            self.save_key(b_acct)                       # ключ — до долива: остаток можно собрать вручную
            b = Signer(b_acct.key.hex(), self.cfg.chain.id)
            rec["b"] = b.address
            await self._pair(rec, b, base, tip, mf_b, mf_x, l1, delay)
        except Exception as e:                          # noqa: BLE001 — пара не валит пробу; остаток B соберём ниже
            rec["err"] = f"{type(e).__name__}: {e}"[:200]
            await self.sync_nonce_p()
        finally:
            if b is not None:
                await self.sweep(b, base, rec)
        return rec

    async def _pair(self, rec: dict, b: Signer, base: int, tip: int, mf_b: int, mf_x: int, l1: int,
                    delay: float) -> None:
        # долив B: ровно на одну B (gas × maxFee + L1) — проверка баланса секвенсера
        need = GAS_B * mf_b + 2 * l1
        raw, h = self.p.sign(to=b.address, nonce=self.nonce_p, gas=GAS_X, max_fee=mf_x, max_prio=TIP_A, value=need)
        rec["fund"] = h
        await self.send_p(raw)
        if await self.receipt(h, 20) is None:
            rec["outcome"] = "fund_fail"
            await self.sync_nonce_p()
            return
        # условие B: баланс WETH у P вырастет после триггера
        slot = bal_slot(self.p.address)
        v = (await self.read.storage(WETH, slot)).unwrap()
        cur = await self.head()
        dl = cur + WINDOW
        raw_b, h_b = b.sign(to=b.address, nonce=0, gas=GAS_B, max_fee=mf_b, max_prio=tip)
        t_b = time.time()
        res = await self.sender.send(raw_b, [pred_storage(WETH, slot, ">", v), pred_block("<=", dl)])
        rec.update(max_fee_gwei=mf_b / GWEI, base_gwei=base / GWEI, head=cur, dl=dl, b_hash=h_b, send=res.kind,
                   send_err=res.error[:120], send_ms=round(res.ms, 1))
        if not res.ok:
            rec["outcome"] = "send_fail"
            return
        await asyncio.sleep(max(0.0, delay - (time.time() - t_b)))      # задержка — от постановки B
        raw_a, h_a = self.p.sign(to=WETH, nonce=self.nonce_p, gas=GAS_A, max_fee=mf_x, max_prio=TIP_A,
                                 data=DEPOSIT, value=1)
        rec["a_after_s"] = round(time.time() - t_b, 2)
        await self.send_p(raw_a)
        ra = await self.receipt(h_a, 20)
        if ra is None:
            await self.sync_nonce_p()
        t_cap = t_b + WINDOW * self.cfg.chain.block_ms / 1000 + 30      # потолок ожидания дедлайна
        while await self.head() <= dl + 2:              # B может лечь до самого дедлайна
            if time.time() > t_cap:
                rec["outcome"] = "head_stuck"
                return
            await asyncio.sleep(1)
        rb = await self.receipt(h_b, 3)
        if rb is None and await self.chain_nonce(b.address) > 0:      # квитанции у узла нет, а nonce B занят
            rb = await self.receipt(h_b, 10)
            if rb is None:
                rec["b_nonce_moved"] = True
        rec.update(a_hash=h_a, a_block=int(ra["blockNumber"], 16) if ra else None,
                   a_idx=int(ra["transactionIndex"], 16) if ra else None,
                   b_block=int(rb["blockNumber"], 16) if rb else None,
                   b_idx=int(rb["transactionIndex"], 16) if rb else None,
                   b_status=int(rb["status"], 16) if rb else None)
        rec["outcome"] = outcome(rec["a_block"], rec["a_idx"], rec["b_block"], rec["b_idx"], dl,
                                 rec.get("b_nonce_moved", False))
        if rec["outcome"] == "later":
            rec["lag_blocks"] = rec["b_block"] - rec["a_block"]

    async def sweep(self, b: Signer, base: int, rec: dict) -> None:
        """Остаток B → P обычной tx. Если B могла встать в пул (принята или ответ потерян) — сначала ждём её дедлайн,
        иначе обычная tx того же nonce конфликтует со стоящей B. Итог — в rec["sweep"]."""
        try:
            if rec.get("dl") and rec.get("send") in ("ok", "known", "net"):
                t_cap = time.time() + WINDOW * self.cfg.chain.block_ms / 1000 + 30
                while await self.head() <= rec["dl"] + 2 and time.time() < t_cap:
                    await asyncio.sleep(1)
            base = base or await self.base_fee()
            bal = await self.chain_balance(b.address)
            n = await self.chain_nonce(b.address)
            mf = base * 4 + TIP_A
            l1 = await self.gas.l1_fee(200) or 10**12
            v = bal - GAS_X * mf - l1
            if v <= 0:
                # B потратилась (nonce > 0) — норма; nonce 0 и пусто — долив ещё не виден: деньги могут прийти позже
                rec["sweep"] = f"нечего: баланс {bal}" if n > 0 else f"пусто: долив не виден, ключ в {self.keys_path.name}"
                return
            raw, h = b.sign(to=self.p.address, nonce=n, gas=GAS_X, max_fee=mf, max_prio=TIP_A, value=v)
            await self.send_plain(raw)
            rc = await self.receipt(h, 20)
            rec["sweep"] = f"ok {v}" if rc and int(rc["status"], 16) == 1 else f"нет квитанции {h}"
        except Exception as e:                          # noqa: BLE001 — ключ B в keys_*.json: соберём вручную
            rec["sweep"] = f"сбой: {type(e).__name__}: {e}"[:160]


def outcome(a_block: int | None, a_idx: int | None, b_block: int | None, b_idx: int | None, dl: int,
            b_nonce_moved: bool = False) -> str:
    """Исход пары. В счёт R0 идут same_block / later / not_landed; остальное — сбой пробы, а не пула."""
    if a_block is None or a_block > dl:
        return "trigger_late"                           # условие B к дедлайну не стало истинным — не вердикт
    if b_block is None:
        return "b_unknown" if b_nonce_moved else "not_landed"
    if (b_block, b_idx) < (a_block, a_idx):
        return "early"                                  # условие было истинно до триггера (устаревшее чтение)
    return "same_block" if b_block == a_block else "later"


COUNTED = ("same_block", "later", "not_landed")


def sweep_ok(rec: dict) -> bool:
    """Сбор с B прошёл или собирать было нечего, потому что B потратилась; «пусто» при nonce 0 и сбой — не норма."""
    return str(rec.get("sweep", "ok")).startswith(("ok", "нечего"))


def summary(recs: list[dict]) -> str:
    counted = [r for r in recs if r["outcome"] in COUNTED]
    same = sum(1 for r in counted if r["outcome"] == "same_block")
    lines = []
    for (t, d), grp in itertools.groupby(sorted(counted, key=lambda r: (r["tip"], r["delay"])),
                                         key=lambda r: (r["tip"], r["delay"])):
        g = list(grp)
        lines.append(f"tip {t:g} / {d:g} с: {sum(1 for r in g if r['outcome'] == 'same_block')}/{len(g)}")
    other: dict[str, int] = {}
    for r in recs:
        if r["outcome"] not in COUNTED:
            other[r["outcome"]] = other.get(r["outcome"], 0) + 1
    bad_sweep = sum(1 for r in recs if not sweep_ok(r))
    pct = 100 * same / len(counted) if counted else 0
    verdict = "✅ ≥ 80%" if pct >= 80 else "⛔ < 80% — план стоящих tx пересматриваем"
    return (f"🧪 R0 удержание {tr_time()}: в блок триггера {same}/{len(counted)} ({pct:.0f}%) {verdict}\n"
            + "; ".join(lines) + f"\nне в счёт: {other or 'нет'}; сбор с B не прошёл: {bad_sweep}")


async def run(a: argparse.Namespace) -> int:
    cfg = cfgmod.load(a.network, a.env)
    require_coincurve()
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    d = cfg.data_dir / "retention"
    d.mkdir(parents=True, exist_ok=True)
    pr = Probe(cfg, d / f"{a.tag + '_' if a.tag else ''}{stamp}.jsonl", d / f"keys_{stamp}.json")
    try:
        plan = trials([float(x) for x in a.tips.split(",")], [float(x) for x in a.delays.split(",")], a.reps,
                      [float(x) for x in a.extra_tips.split(",") if x])
        base = await pr.base_fee()
        l1 = await pr.gas.l1_fee(200) or 10**12
        bal = await pr.chain_balance(pr.p.address)
        worst = worst_cost_wei(plan, base, l1)
        peak = GAS_B * max(base * 4 + int(max(t for t, _ in plan) * GWEI), MAXFEE_FLOOR) + 2 * l1
        print(f"P {pr.p.address}: баланс {bal / 1e18:.6f} ETH; base {base / GWEI:.4f} gwei, L1 ≈{l1 / 1e18:.8f} ETH/tx")
        print(f"пар {len(plan)}: {plan}")
        print(f"худший расход {worst / 1e18:.6f} ETH; в моменте на B до {peak / 1e18:.6f} ETH; "
              f"нужно на P ≥ {(worst + peak) / 1e18:.6f} ETH")
        if not a.go:
            print("сухой прогон: --go — отправить")
            return 0
        if bal < worst + peak:
            print("мало денег на P — отказ")
            return 2
        pr.nonce_p = await pr.chain_nonce(pr.p.address)
        recs = []
        with pr.out.open("a") as f:
            for i, (t, dl) in enumerate(plan):
                try:
                    r = await pr.pair(i, t, dl)
                except Exception as e:                  # noqa: BLE001 — последний рубеж: прогон доходит до TG
                    r = {"i": i, "tip": t, "delay": dl, "outcome": "error", "err": f"{type(e).__name__}: {e}"[:200]}
                recs.append(r)
                f.write(json.dumps(r) + "\n")
                f.flush()
                print(r, flush=True)
        txt = summary(recs)
        bal2 = await pr.chain_balance(pr.p.address)          # сбор последней пары уже дождался квитанции
        txt += f"\nP {bal / 1e18:.6f} → {bal2 / 1e18:.6f} ETH; файл {pr.out.name}"
        print(txt)
        tg = TG(cfg.tg_token, cfg.tg_chat, prefix=f"[{cfg.server}] " if cfg.server else "")
        await tg.send_now(txt)
        await tg.close()
        return 0
    finally:
        await pr.close()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--network", default="base")
    ap.add_argument("--env", default=None)
    ap.add_argument("--go", action="store_true")
    ap.add_argument("--tips", default="2,5")
    ap.add_argument("--delays", default="2,6,12")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--extra-tips", default="20", help="по одной паре на каждую задержку")
    ap.add_argument("--tag", default="")
    raise SystemExit(asyncio.run(run(ap.parse_args())))


if __name__ == "__main__":
    main()
