"""🌡 «Зона» (17.12, решение владельца): цена пулов DEX ушла от цены оракула рынка так, что следующий раунд фида
откроет ликвидации на премию ≥ `[tg] zone_min_usd` в периметре движка — пуш за минуты до пролива.

Считает движок Morpho (у него живые пулы и книга рынков с Dual) раз в 30 с (`bot.state.ZONE_EVERY`): по каждому рынку цена залога в
токене займа по пулам (через WETH, самый глубокий пул токена — `wei_per`) против `oracle.price()`; пулы ниже — какие
позиции станут ликвидируемыми, если оракул догонит пулы (`MorphoBook.targets` по цене пулов, без уже ликвидируемых
по нынешней цене). Сумма — по фиду Dual рынка. Это оценка по пулам (комиссии и спред — шум ≈0.1–0.3%), не вердикт:
ставки движок считает сам по раунду. Разрыв меряем сверх обычного для рынка (медленное среднее за ≈6 ч): курс
обмена LST в оракуле и комиссии пулов дают постоянный сдвиг, он зоной не считается. Пуш по фиду — не чаще ZONE_EVERY_S, повтор раньше — если премия выросла ×2."""
from __future__ import annotations

import time

ZONE_EVERY_S = 900.0
MIN_GAP = 0.001           # пулы ниже оракула меньше чем на 0.1% (сверх обычного разрыва рынка) — шум, не считаем
BASE_TAU_S = 6 * 3600.0   # обычный разрыв рынка (курс обмена LST в оракуле, комиссии пулов) — медленное среднее


class Zone:
    def __init__(self, e, min_usd: float):
        self.e, self.min_usd = e, min_usd
        self.last: list[dict] = []
        self.sent: dict[str, tuple[float, float]] = {}    # фид → (когда, премия $)
        self.base: dict[str, float] = {}                  # рынок → обычный разрыв пулы/оракул (медленное среднее)
        self.t_tick = 0.0

    def tick(self) -> None:
        e = self.e
        px = e.eth_usd()
        if not px or e.feed.head is None:
            self.last = []
            return
        ts = int(time.time())
        dt = min(3600.0, ts - self.t_tick) if self.t_tick else 30.0     # шаг среднего — по факту между тиками
        self.t_tick = ts
        by: dict[str, dict] = {}
        for m in e.morpho.markets.values():
            if not m.price or not m.order:
                continue
            wc, wl = e.wei_per(m.coll), e.wei_per(m.loan)
            if not wc or not wl:
                continue
            raw = 1 - wc / wl * 10 ** 36 / m.price
            b = self.base.setdefault(m.id, raw)
            self.base[m.id] = b + (raw - b) * min(1.0, dt / BASE_TAU_S)
            gap = raw - b                               # сверх обычного: структурный разрыв (LST, комиссии) — не зона
            if gap < MIN_GAP:
                continue
            dex = int(m.price * (1 - gap))
            now = {t["borrower"] for t in e.morpho.targets(m, m.price, ts)}
            new = [t for t in e.morpho.targets(m, dex, ts) if t["borrower"] not in now]
            if not new:
                continue
            prem = sum(t["bonus"] for t in new) * wl / 1e18 * px
            feed = next((p for p, _x in m.feeds if (f := e.feeds.by_proxy.get(p)) and f.kind == "dual"), "")
            f = e.feeds.by_proxy.get(feed)
            z = by.setdefault(feed, {"feed": feed, "desc": f.desc if f else "?", "usd": 0.0, "n": 0, "gap": 0.0,
                                     "markets": []})
            z["usd"] += prem
            z["n"] += len(new)
            z["gap"] = max(z["gap"], gap)
            z["markets"].append({"id": m.id, "pair": f"{m.coll_sym}/{m.loan_sym}", "usd": round(prem, 2),
                                 "n": len(new), "gap": round(gap, 5)})
        self.last = sorted(by.values(), key=lambda z: -z["usd"])
        for z in self.last:
            if z["usd"] >= self.min_usd:
                self._push(z)

    def _push(self, z: dict) -> None:
        t0, usd0 = self.sent.get(z["feed"], (0.0, 0.0))
        if time.time() - t0 < ZONE_EVERY_S and z["usd"] < 2 * usd0:
            return
        self.sent[z["feed"]] = (time.time(), z["usd"])
        top = sorted(z["markets"], key=lambda x: -x["usd"])[:4]
        lines = "\n".join(f"• {x['pair']}: {x['n']} поз., ≈${x['usd']:,.0f}, пулы ниже обычного на {x['gap'] * 100:.2f}%"
                          for x in top)
        self.e.j("zone", feed=z["feed"], desc=z["desc"], usd=round(z["usd"], 2), n=z["n"], gap=round(z["gap"], 5))
        mode = "👻 тень" if self.e.m1_virtual else "🔴 бой"
        self.e.tg.send(f"🌡 Зона: фид {z['desc']} — если оракул догонит пулы DEX, станут ликвидируемы {z['n']} поз. "
                       f"на ≈${z['usd']:,.0f} премии (наш периметр, {mode})\n{lines}\n"
                       f"👉 Что сделать: ничего — движок поставит планы сам на раунде; смотреть /m1 и /near. "
                       f"Оценка по пулам (шум ±0.2%), повтор — не чаще 15 мин или при росте ×2", level="g")
