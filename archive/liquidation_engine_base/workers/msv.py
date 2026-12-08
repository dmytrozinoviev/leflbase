"""MSV (08.11, план `.claude/MORPHO_STANDING_R1_PLAN.md`): стоящая условная пачка Morpho на раунд R+1 — ТЕНЬ (P2).

Зачем: cbBTC 14506 (08.11) — разлок Atlas в блоке transmit+1 (0.2 с), реактивная VT6 (план после transmit) не успевает
никогда. Стоящая цепочка validity tx (условия: разлок R+1 ∧ answer(R+1) < порог куска ∧ block ≤ ub) ставится ДО transmit.
Реплей P1 по архиву: 14506 — лестница ≤64 целей ≈$13.4k, все ≈$23.5k (цели, взятые чужими в N+1/N+2).

Тень без фоновой нагрузки: на каждом раунде актива MSV_ASSETS лестница строится по ценам движка ДО раунда (её бы мы
держали заранее), затем проверяется, какие куски легли бы по цене R+1. Строка `[MSV] shadow …`; атрибуцию «кто взял»
дают `[SVR_SHOT] our_round/verify` того же раунда. Живой режим (P3) — отдельной выкладкой с полосой владельца.
"""
from __future__ import annotations

import threading
import time

import config

_lock = threading.Lock()
_stats = {"rounds": 0, "hit_rounds": 0, "hit_targets": 0, "hit_prize": 0.0}


def mode() -> str:
    return str(getattr(config, "MSV_MODE", "off") or "off").lower()


def assets() -> set:
    return {a.strip() for a in str(getattr(config, "MSV_ASSETS", "cbBTC") or "").split(",") if a.strip()}


def build_ladder(syms, price_fn) -> list:
    """Лестница: [(borrower, rec, hf_now, prize)] — залог = актив раунда, долг — стейбл, 1 ≤ HF ≤ 1+MSV_REACH,
    по возрастанию HF (ближайшие к ликвидации — первые), не больше MSV_LADDER_MAX."""
    from cache import morpho_asset_index as _aidx
    from cache import morpho_record_cache as _rec
    from services import hot_prep as _hot_prep
    from services.morpho_positions_fetcher import compute_live_hf_morpho
    from workers import svr_shot as _ss
    reach = float(getattr(config, "MSV_REACH", 0.02))
    n_max = int(getattr(config, "MSV_LADDER_MAX", 64) or 0)
    stables = set(getattr(config, "STABLECOINS", ()) or ())
    syms = set(syms)
    seen: set = set()
    out: list = []
    for sym in syms:
        for b in _aidx.borrowers_for(sym):
            if b in seen:
                continue
            seen.add(b)
            if not len(seen) & 255:
                _hot_prep.wait_if_hot(bg=True)
            rec = _rec.get(b)
            if not rec or rec.get("collateral_symbol") not in syms or rec.get("debt_symbol") not in stables:
                continue
            pf = _ss._prefilter_hf(rec, price_fn)
            if pf is not None and pf > 1.0 + 2 * reach:
                continue
            try:
                h = compute_live_hf_morpho(rec, price_fn)
            except Exception:
                continue
            if h is None or not (1.0 <= h <= 1.0 + reach):
                continue
            prize = float(rec.get("debt_usd", 0.0) or 0.0) * float(rec.get("liq_bonus", 0.0) or 0.0)
            out.append((b, rec, h, prize))
    out.sort(key=lambda x: x[2])
    return out[:n_max] if n_max > 0 else out


def chunks(ladder: list) -> list:
    """Куски по MSV_CHUNK; порог куска (доля текущей цены) = 1 / HF ближайшей позиции куска — tx валидна, если
    ликвидируема хотя бы одна её цель. Пороги по убыванию = nonce по возрастанию (как цепочка MVT)."""
    ch = max(1, int(getattr(config, "MSV_CHUNK", 8) or 8))
    out = []
    for i in range(0, len(ladder), ch):
        part = ladder[i:i + ch]
        out.append({"items": part, "thr_ratio": 1.0 / part[0][2], "prize": sum(x[3] for x in part)})
    return out


_last_price: dict = {}     # asset → (round_id, цена раунда, цена до) — «цена до раунда» для следующего


def prev_price(asset: str, round_id: int, round_price: float) -> float:
    """MSV2 (09.11 ревью): цена ДО раунда = цена предыдущего раунда этого актива (её держала бы стоящая лестница).
    Было: _engine_price_fn в голове раунда — а она отдаёт preconf-цену ЭТОГО раунда (транзмит уже виден) →
    ratio=1.00000 в 53/53 раундах ночи 08–09.11, тень слепая. 0 — предыдущего раунда нет (первый после старта)."""
    with _lock:
        cur = _last_price.get(asset)          # (round, цена раунда, цена до раунда)
        if cur is not None and int(round_id) == cur[0]:
            return cur[2]                     # дубль источника того же раунда
        if cur is not None and int(round_id) < cur[0]:
            return 0.0                        # запоздалый старый раунд
        before = cur[1] if cur is not None else 0.0
        _last_price[asset] = (int(round_id), float(round_price), before)
        return before


def shadow_eval(asset: str, syms, round_id: int, round_price: float, p_before: float = 0.0) -> dict | None:
    from workers.morpho_gate import _engine_price_fn
    p_now = float(p_before or 0.0)
    if p_now <= 0:
        print(f"[MSV] shadow {asset} round={round_id} — нет цены прошлого раунда (первый после старта), пропуск")
        return None
    if round_price <= 0:
        return None
    t0 = time.time()
    sset = set(syms)

    def fn(sym):                           # цены ДО раунда: лестница, которую держали бы заранее
        return p_now if sym in sset else _engine_price_fn(sym)
    lad = build_ladder(syms, fn)
    cs = chunks(lad)
    r = float(round_price) / float(p_now)
    hit_tx = [c for c in cs if r < c["thr_ratio"]]
    hit_t = [x for c in hit_tx for x in c["items"] if x[2] * r < 1.0]
    prize = sum(x[3] for x in hit_t)
    with _lock:
        _stats["rounds"] += 1
        if hit_t:
            _stats["hit_rounds"] += 1
            _stats["hit_targets"] += len(hit_t)
            _stats["hit_prize"] += prize
    print(f"[MSV] shadow {asset} round={round_id} ratio={r:.5f} лестница={len(lad)} цели/{len(cs)} tx "
          f"(HF {lad[0][2]:.4f}…{lad[-1][2]:.4f}) " if lad else
          f"[MSV] shadow {asset} round={round_id} ratio={r:.5f} лестница=0 ", end="")
    print(f"легли бы tx={len(hit_tx)} целей={len(hit_t)} приз≈${prize:,.0f} "
          f"(Atlas берёт верх — наши = остаток за metacall) t={(time.time() - t0) * 1000:.0f}мс "
          f"итого раундов={_stats['rounds']} с попаданием={_stats['hit_rounds']}")
    return {"ladder": lad, "chunks": cs, "hit_tx": hit_tx, "hit_targets": hit_t, "prize": prize, "ratio": r}


def on_round(shot: dict) -> None:
    """Из svr_shot._round_scan (после перебора): своим потоком, не держит svr_round."""
    if mode() not in ("shadow", "live") or shot.get("asset") not in assets():
        return

    p_before = prev_price(shot["asset"], int(shot["round"]), float(shot["price"]))   # до потока: порядок раундов

    def _run():
        try:
            shadow_eval(shot["asset"], shot.get("syms") or [shot["asset"]], int(shot["round"]), float(shot["price"]),
                        p_before)
        except Exception as e:
            print(f"[MSV] shadow error {shot.get('asset')}: {type(e).__name__}: {str(e)[:120]}")
    threading.Thread(target=_run, daemon=True, name="msv_shadow").start()
