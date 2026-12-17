"""Стоящая validity tx: постановка → перекат → решение по цепи → квитанция. Единственный исполнитель движка.

В v1 этот шаблон был написан пять раз (v6_batch, vt2_transmit, mw_vt, mw_cash_vt, msv) со своей подписью, nonce,
settle и заменой. Здесь он один; стратегия отдаёт `Plan` (цель, calldata, газ, tip, предикаты) и больше ничего не
трогает — ни nonce, ни подпись, ни отправку.

Жизненный цикл (одна цель — один EOA — одна tx):
  place   — аренда кошелька роли, nonce = счётчик цепи, ub = текущий блок + window, предикаты плана + `block ≤ ub`,
            maxFee = base × mult + tip, проверка gas × maxFee + L1 fee ≤ баланс − резерв; подпись; отправка.
            Полы (G10): tip ≥ порога пула (живой замер `vpool_probe`, иначе параметр; проба порога — без пола),
            maxFee ≥ пола (MF 22.11: пул вытесняет по maxFee; R0 15.12: ниже порога tip стоящая tx не встаёт).
  roll    — после ub: счётчик nonce на блоке ub. Не вырос → tx истекла → тот же nonce ставится заново на новое окно
            (если план ещё нужен: `keep(head)`). Продление ДО истечения заменой не делаем: ×1.2 к tip каждые 13 с
            съедало баланс (mw_vt, MW_VT_RENEW). Цена — «дыра» от ub до новой постановки (≈2–3 блока из 65).
  landed  — счётчик вырос: ищем квитанцию по своим хешам (новые первыми) → журнал (блок, idx, статус, газ, цена).
            Своего хеша нет — nonce съела чужая tx с этого ключа → кошелёк на паузу (урок 12), тревога.
  replace — смена плана той же цели (новый раунд, новая ставка): тот же nonce, tip и maxFee ≥ ×bump.
  drop    — план больше не нужен: не перекатываем, tx истекает сама (≤ 15 с), кошелёк освобождается после ub.
  round   — постановка заранее (G11, v1 VT2/MVT): план стоит на answer(R+1) агрегатора (`Plan.round`). Пришёл
            AnswerUpdated ≥ R+1 → решает стратегия (`Plan.on_round(раунд, answer)`): «keep» — ответ пересёк порог,
            ждём разлока (Dual); новые предикаты — замена тем же nonce на следующий раунд с tip ×bump; None — снять.
            Замена выше `Plan.max_tip` не ставится — план снимается (ворота считались под эту ставку); исход замены
            стратегия узнаёт через `Plan.on_rearm(раунд, встала)`. Надбавка ×bump живёт только до конца окна: перекат ставит базовый tip плана (v1 VT2: 702 замены за ночь
            05.11 — ставка не должна копиться от раунда к раунду). Если наша уже легла — замена получит nonce_low,
            посадку решит обычная проверка по счётчику.
Режим shadow: всё то же, кроме отправки — по цепи такая tx всегда «истекает».
"""
from __future__ import annotations

import asyncio
import dataclasses
import time
from dataclasses import dataclass, field
from typing import Callable

from chain.base_time import BaseClock
from chain.gas import Gas, fits, max_fee_wei
from chain.rpc import Pool
from exec.validity import SendResult, ValiditySender, classify, pred_block
from exec.wallet_fleet import Wallet, WalletFleet

KEEP = "keep"                       # ответ on_round: план в силе (ответ пересёк порог — ждём разлока)
L1_FALLBACK_WEI = 10**14            # оракул L1 fee не ответил — берём с запасом (0.0001 ETH)
SETTLE_STUCK_BLOCKS = 50            # счётчик на ub не читается дольше (10 с) — тревога
RECEIPT_GRACE_BLOCKS = 25           # счётчик вырос, квитанции нет: ждём узлы ≤ 5 с, потом «чужой nonce»
RETRY_KINDS = ("net", "err:underpriced", "err:other")   # перекат не встал по этим причинам — повтор на следующей голове
MAX_FAIL_STREAK = 5                 # подряд неудачных постановок — цель снимается (постоянная ошибка не крутится вечно)


@dataclass
class Plan:
    key: str                                       # цель, уникально по движку (например «s1:cbBTC:0xabc…»)
    role: str                                      # роль кошелька во флоте
    to: str
    data: bytes
    gas_limit: int
    tip_wei: int
    preds: Callable[[int], list[dict]]             # ub → предикаты стратегии (block ≤ ub lane добавит сам)
    value: int = 0
    keep: Callable[[int], bool] = lambda head: True    # перекатывать ли дальше (голова → да/нет)
    max_rolls: int = 10_000
    meta: dict = field(default_factory=dict)
    on_done: Callable[[str, dict], None] | None = None   # исход: ("landed", запись) | ("expired", запись)
    tip_floor: bool = True                         # False — только проба порога пула (мерит ниже пола)
    round: tuple[str, int] | None = None           # (агрегатор, R+1) — на какой раунд стоит план (G11)
    on_round: Callable[[int, int], "Callable[[int], list[dict]] | str | None"] | None = None
    #                                                (раунд, answer) → новые preds(ub) | KEEP | None (снять)
    on_rearm: Callable[[int, bool], None] | None = None  # (раунд, встала ли замена) — стратегия фиксирует раунд
    max_tip: int = 0                               # потолок tip замены на новом раунде (под него считались ворота); 0 — нет
    min_balance: int = 0                           # баланс EOA, под который считалась ставка (аренда — наименьший ≥ него)


@dataclass
class Standing:
    plan: Plan
    wallet: Wallet
    nonce: int
    ub: int = 0
    tip: int = 0
    max_fee: int = 0
    hashes: list[str] = field(default_factory=list)
    placed_block: int = 0
    rolls: int = 0
    last_check: int = 0
    dropped: bool = False
    stuck_reported: bool = False
    landed_seen: int = 0                 # голова, на которой счётчик впервые показал «легла» (ждём квитанцию)
    last_err: str = ""                   # исход последней неудачной постановки
    fail_streak: int = 0                 # неудачных постановок подряд
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)     # замена и перекат одной tx — не одновременно


class VtLane:
    def __init__(self, *, fleet: WalletFleet, sender: ValiditySender, clock: BaseClock, gas: Gas, pool: Pool,
                 window_blocks: int, basefee_mult: float, replace_bump: float, reserve_pct: float,
                 nonce_poll_blocks: int, journal: Callable[..., dict], mode: str = "shadow",
                 paused: Callable[[], str] = lambda: "", tip_floor_wei: int = 0, max_fee_floor_wei: int = 0,
                 live_tip_floor: Callable[[], int | None] = lambda: None):
        self.fleet, self.sender, self.clock, self.gas, self.pool = fleet, sender, clock, gas, pool
        self.window = window_blocks
        self.mult, self.bump, self.reserve = basefee_mult, replace_bump, reserve_pct
        self.poll = max(1, nonce_poll_blocks)
        self.j = journal
        self.mode = mode
        self.paused = paused
        self.tip_floor_wei, self.max_fee_floor_wei = int(tip_floor_wei), int(max_fee_floor_wei)
        self.live_tip_floor = live_tip_floor
        self.standing: dict[str, Standing] = {}
        self._busy = False
        self._tasks: set[asyncio.Task] = set()
        self.stats = {"placed": 0, "rolled": 0, "landed": 0, "expired": 0, "replaced": 0, "send_err": 0,
                      "no_funds": 0, "no_wallet": 0, "foreign_nonce": 0, "rearmed": 0}

    def tip_floor(self) -> int:
        """Пол tip (G10): max(параметр, живой порог `vpool_probe`). Живой — «последний tip, при котором проба легла»:
        одна точка, может устареть и уйти вниз; опустить пол ниже параметра — решение владельца (параметр), не замер.
        Стратегия читает пол ДО расчёта выгоды: план с tip ниже пола ядро не ставит (не поднимает молча)."""
        return max(self.tip_floor_wei, int(self.live_tip_floor() or 0))

    # ── вход стратегий ─────────────────────────────────────────────────────────────────────────────
    async def submit(self, plan: Plan) -> Standing | None:
        if plan.key in self.standing:
            return self.standing[plan.key]
        why = self.paused()
        if why:
            self.j("vt_skip", key=plan.key, why=f"пауза: {why}")
            return None
        w = await self.fleet.lease(plan.role, plan.key, plan.min_balance)
        if w is None:
            self.stats["no_wallet"] += 1
            self.j("vt_skip", key=plan.key, why=f"нет свободного кошелька роли {plan.role}")
            return None
        if plan.key in self.standing:                  # параллельный submit той же цели успел раньше
            await self.fleet.release(w)
            return self.standing[plan.key]
        st = Standing(plan, w, w.nonce.next())
        self.standing[plan.key] = st
        if not await self._place(st, floor_fee=0, prev_tip=0):
            await self._release(st)
            return None
        return st

    async def replace(self, key: str, *, tip_wei: int | None = None, data: bytes | None = None,
                      preds: Callable[[int], list[dict]] | None = None, gas_limit: int | None = None) -> bool:
        """Новый план той же цели тем же nonce: tip и maxFee не ниже прежних × bump (иначе underpriced)."""
        st = self.standing.get(key)
        if st is None or st.dropped:
            return False
        async with st.lock:
            if self.standing.get(key) is not st:       # пока ждали замок, судьба tx решилась
                return False
            p = st.plan
            new_tip = max(int(tip_wei if tip_wei is not None else p.tip_wei), int(st.tip * self.bump) + 1)
            st.plan = dataclasses.replace(p, data=data if data is not None else p.data,
                                          gas_limit=gas_limit or p.gas_limit, tip_wei=new_tip, preds=preds or p.preds)
            ok = await self._place(st, floor_fee=int(st.max_fee * self.bump) + 1, prev_tip=st.tip)
            if ok:
                self.stats["replaced"] += 1
            else:
                st.plan = p                            # в пуле осталась прежняя tx — и план прежний
            return ok

    def on_round(self, agg: str, round_id: int, answer: int) -> None:
        """AnswerUpdated агрегатора (поток логов): планы, стоящие на раунд ≤ round_id, решает их стратегия (G11)."""
        agg = agg.lower()
        for st in list(self.standing.values()):
            r = st.plan.round
            if st.dropped or st.plan.on_round is None or r is None or r[0] != agg or round_id < r[1]:
                continue
            t = asyncio.get_running_loop().create_task(self._rearm(st, round_id, answer))
            self._tasks.add(t)
            t.add_done_callback(self._tasks.discard)

    async def _rearm(self, st: Standing, round_id: int, answer: int) -> None:
        async with st.lock:
            p = st.plan
            if self.standing.get(p.key) is not st or st.dropped or p.round is None or round_id < p.round[1] \
                    or st.landed_seen:
                return                                 # судьба решилась, уже переставлены или легла (ждём квитанцию)
            try:
                res = p.on_round(round_id, answer)
                if res == KEEP:
                    self.j("vt_round_keep", key=p.key, round=round_id, answer=answer)
                    return
                if res is None:
                    self.drop(p.key, f"раунд {round_id}: стратегия сняла цель")
                    return
                if not callable(res):
                    raise TypeError(f"on_round вернул {type(res).__name__}, ждали preds(ub) | KEEP | None")
                why = self.paused() or ("кошелёк на паузе" if st.wallet.paused else "")
                if why:                                # стоп-кран: замен не шлём, tx истечёт, перекат не пойдёт
                    self.j("vt_skip", key=p.key, why=f"раунд {round_id}: пауза: {why}")
                    self._rearmed(p, round_id, False)
                    return
                st.plan = dataclasses.replace(p, preds=res, round=(p.round[0], round_id + 1))
                if self.clock.block_at_ms(time.time() * 1000) > st.ub:
                    ok = True                          # окно прошло: новый план поставит перекат (keep, max_rolls)
                else:
                    tip = max(int(p.tip_wei), int(st.tip * self.bump) + 1)
                    if p.max_tip and tip > p.max_tip:  # выше ставки, под которую считались ворота, — не ставим
                        st.plan = p
                        self.drop(p.key, f"раунд {round_id}: tip замены {tip} > потолка {p.max_tip}")
                        self._rearmed(p, round_id, False)
                        return
                    ok = await self._place(st, floor_fee=int(st.max_fee * self.bump) + 1, prev_tip=st.tip, tip=tip)
            except Exception as e:                     # noqa: BLE001 — сбой стратегии или preds: план прежний
                st.plan = p
                self.j("vt_round_error", key=p.key, round=round_id, err=f"{type(e).__name__}: {e}"[:200])
                self._rearmed(p, round_id, False)
                return
            if ok:
                self.stats["rearmed"] += 1
            else:
                st.plan = p                            # в пуле прежняя tx на прежний раунд (или уже легла)
            self.j("vt_rearm", key=p.key, round=round_id, next=round_id + 1, ok=ok, tip=st.tip, why=st.last_err)
            self._rearmed(p, round_id, ok)

    def _rearmed(self, p: Plan, round_id: int, ok: bool) -> None:
        """Сообщить стратегии, встала ли замена: свой раунд она фиксирует только после удачной (ревью 15.12 п.4)."""
        if p.on_rearm is not None:
            try:
                p.on_rearm(round_id, ok)
            except Exception as e:                     # noqa: BLE001 — сбой стратегии не роняет исполнителя
                self.j("vt_round_error", key=p.key, round=round_id, err=f"on_rearm: {type(e).__name__}: {e}"[:200])

    def drop(self, key: str, why: str = "") -> None:
        st = self.standing.get(key)
        if st is not None and not st.dropped:
            st.dropped = True
            self.j("vt_drop", key=key, nonce=st.nonce, ub=st.ub, why=why)

    # ── постановка ─────────────────────────────────────────────────────────────────────────────────
    async def _place(self, st: Standing, floor_fee: int, prev_tip: int, tip: int | None = None) -> bool:
        p, w = st.plan, st.wallet
        if self.gas.base_wei <= 0:                     # головы ещё не было: maxFee = tip может не пройти
            st.last_err = "no_base_fee"
            self.j("vt_skip", key=p.key, why="base fee неизвестен (нет головы)")
            return False
        cur = self.clock.block_at_ms(time.time() * 1000)
        ub = cur + self.window
        tip = int(p.tip_wei if tip is None else tip)
        if p.tip_floor and tip < self.tip_floor():   # ниже порога пула не встанет (R0) — и не поднимаем молча
            st.last_err = "tip_below_floor"
            self.j("vt_skip", key=p.key, why="tip ниже пола", tip=tip, floor=self.tip_floor())
            return False
        floor_fee = max(int(floor_fee), self.max_fee_floor_wei)
        # G12: +номер переката в wei — новый хеш без перебора (условия validity в хеш не входят); цикл ниже — страховка
        max_fee = max_fee_wei(self.gas.base_wei, tip, self.mult, floor_fee) + (st.rolls if not prev_tip else 0)
        raw, h = w.signer.sign(to=p.to, nonce=st.nonce, gas=p.gas_limit, max_fee=max_fee, max_prio=tip,
                               data=p.data, value=p.value)
        while h in st.hashes:
            # тот же хеш секвенсер узнаёт как «known» и может держать прежнюю копию со старым ub (+1 wei на цену не влияет)
            max_fee += 1
            raw, h = w.signer.sign(to=p.to, nonce=st.nonce, gas=p.gas_limit, max_fee=max_fee, max_prio=tip,
                                   data=p.data, value=p.value)
        l1 = await self.gas.l1_fee(len(raw))
        l1 = L1_FALLBACK_WEI if l1 is None else l1
        if not fits(w.balance - p.value, p.gas_limit, max_fee, l1, self.reserve):
            st.last_err = "no_funds"
            self.stats["no_funds"] += 1
            self.j("vt_no_funds", key=p.key, wallet=w.name, bal=w.balance, gas=p.gas_limit, max_fee=max_fee, l1=l1)
            return False
        preds = [*p.preds(ub), pred_block("<=", ub)]
        if self.mode != "live":
            res = SendResult(True, h, "shadow", "", "shadow", 0.0)
        else:
            res = await self.sender.send(raw, preds)
        kind = "vt_replace" if prev_tip else ("vt_roll" if st.rolls else "vt_place")
        self.j(kind, key=p.key, wallet=w.name, nonce=st.nonce, ub=ub, cur=cur, tip=tip, max_fee=max_fee,
               gas=p.gas_limit, l1=l1, hash=h, ok=res.ok, res=res.kind, err=res.error[:160], via=res.via,
               ms=round(res.ms, 1))
        if not res.ok:
            st.last_err = res.kind
            st.fail_streak += 1
            self.stats["send_err"] += 1
            if res.kind == "err:nonce_low":           # счётчик ушёл вперёд: решит ближайший settle по цепи
                await w.nonce.sync(self.pool)
            if res.kind == "net":                      # ответ потерян, а секвенсер мог принять: ищем и её квитанцию,
                st.hashes.append(h)                    # и следующая попытка пойдёт другим хешем (G12)
                if prev_tip:                           # замена могла встать: не перекатываться ниже её цены и не
                    st.ub = max(st.ub, ub)             # освобождать кошелёк до её ub
                    st.max_fee, st.tip = max(st.max_fee, max_fee), max(st.tip, tip)
            return False
        st.ub, st.tip, st.max_fee = ub, tip, max_fee
        st.hashes.append(h)
        st.fail_streak = 0
        st.placed_block = cur
        st.last_check = cur
        if not prev_tip:                               # замены считает replace()
            self.stats["rolled" if st.rolls else "placed"] += 1
        return True

    # ── голова ─────────────────────────────────────────────────────────────────────────────────────
    def on_head(self, n: int) -> None:
        """Колбэк потока голов: один проход за раз, без вложенных ожиданий (урок 28)."""
        if self.standing and not self._busy:
            self._busy = True
            asyncio.get_running_loop().create_task(self._tick_guarded(n))

    async def _tick_guarded(self, n: int) -> None:
        try:
            await self.tick(n)
        except Exception as e:                         # noqa: BLE001 — исполнитель не имеет права умереть
            self.j("vt_tick_error", err=f"{type(e).__name__}: {e}"[:300])
        finally:
            self._busy = False

    async def tick(self, head: int) -> None:
        await asyncio.gather(*(self._check(st, head) for st in list(self.standing.values())))

    async def _check(self, st: Standing, head: int) -> None:
        if st.lock.locked():                           # идёт замена — решим на следующей голове
            return
        async with st.lock:
            if self.standing.get(st.plan.key) is st:
                await self._check_locked(st, head)

    async def _check_locked(self, st: Standing, head: int) -> None:
        if st.landed_seen:                             # легла, ждём квитанцию у отставших узлов
            await self._landed(st, st.wallet.nonce.chain, head)
            return
        if head > st.ub:
            cnt = await st.wallet.nonce.at_block(self.pool, st.ub)
            if cnt is None:
                if head - st.ub > SETTLE_STUCK_BLOCKS and not st.stuck_reported:
                    st.stuck_reported = True
                    self.j("vt_settle_stuck", key=st.plan.key, nonce=st.nonce, ub=st.ub, head=head)
                return
            if cnt > st.nonce:
                await self._landed(st, cnt, head)
            else:
                await self._expired(st, head)
            return
        if head - st.last_check >= self.poll:
            st.last_check = head
            cnt = await st.wallet.nonce.sync(self.pool)
            if cnt is not None and cnt > st.nonce:
                await self._landed(st, cnt, head)

    async def _expired(self, st: Standing, head: int) -> None:
        p = st.plan
        again = not st.dropped and not self.paused() and st.rolls < p.max_rolls and p.keep(head)
        if again:
            st.rolls += 1
            if await self._place(st, floor_fee=0, prev_tip=0):
                return
            if st.last_err in RETRY_KINDS and st.rolls < p.max_rolls and st.fail_streak < MAX_FAIL_STREAK:
                return                                 # ub прежний → на следующей голове снова «истекла» → повтор
        self.stats["expired"] += 1
        rec = self.j("vt_expired", key=p.key, wallet=st.wallet.name, nonce=st.nonce, ub=st.ub, rolls=st.rolls,
                     why="drop" if st.dropped else ("пауза" if self.paused() else
                                                    ("стоп плана" if not again else "сбой постановки")))
        await self._release(st)
        self._done(p, "expired", rec)

    async def _landed(self, st: Standing, cnt: int, head: int) -> None:
        rc = None
        for h in reversed(st.hashes):
            r = await self.pool.receipt(h)
            if r.ok and r.value:
                rc = r.value
                break
        p, w = st.plan, st.wallet
        if rc is None:
            if self.mode == "live" and not st.landed_seen:
                st.landed_seen = head                  # узлы бывают позади по квитанциям — подождём
                return
            if self.mode == "live" and head - st.landed_seen < RECEIPT_GRACE_BLOCKS:
                return
            rec = {"k": "shadow_nonce_moved"}
            if self.mode == "live":
                # счётчик вырос, а своей квитанции нет и через 5 с: nonce съела чужая tx с этого ключа (урок 12)
                self.stats["foreign_nonce"] += 1
                w.paused = True
                rec = self.j("vt_foreign_nonce", key=p.key, wallet=w.name, nonce=st.nonce, count=cnt,
                             hashes=st.hashes)
            await self._release(st)
            self._done(p, "foreign", rec)
            return
        gas_used = int(rc["gasUsed"], 16)
        price = int(rc.get("effectiveGasPrice") or "0x0", 16)
        l1 = int(rc.get("l1Fee") or "0x0", 16)
        self.stats["landed"] += 1
        rec = self.j("vt_landed", key=p.key, wallet=w.name, nonce=st.nonce, hash=rc["transactionHash"],
               block=int(rc["blockNumber"], 16), idx=int(rc["transactionIndex"], 16), status=int(rc["status"], 16),
               gas_used=gas_used, price=price, l1=l1, cost_wei=gas_used * price + l1, tip=st.tip, rolls=st.rolls,
               meta=p.meta)
        w.balance -= gas_used * price + l1
        if rec.get("status") == 0:                     # откат: газ по ставке заплачен — тревога в TG (ядро, 17.12)
            self.j("vt_revert", key=p.key, wallet=w.name, hash=rc["transactionHash"], cost_eth=round(
                (gas_used * price + l1) / 1e18, 5), gas_used=gas_used, limit=p.gas_limit, oog=gas_used >= p.gas_limit * 0.98)
        await self._release(st)
        self._done(p, "landed", rec)

    def _done(self, p: Plan, outcome: str, rec: dict) -> None:
        if p.on_done is not None:
            try:
                p.on_done(outcome, rec)
            except Exception as e:                     # noqa: BLE001
                self.j("vt_on_done_error", key=p.key, err=f"{type(e).__name__}: {e}"[:200])

    async def _release(self, st: Standing) -> None:
        self.standing.pop(st.plan.key, None)
        await self.fleet.release(st.wallet)

    def summary(self) -> dict:
        return {**self.stats, "standing": len(self.standing)}
