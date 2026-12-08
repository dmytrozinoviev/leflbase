"""TG-команды (20.11.2026, владелец):

  /wallets          — баланс каждого кошелька (ETH и USDT по текущему курсу), общий итог, курс ETH, owner;
                      у каждого — роль: какой путь, где используется. Роли — из живого конфига (V6_LANE, VT2_LANE, …),
                      адреса — из ключей .env (сами ключи нигде не выводятся). Балансы — один batch eth_getBalance на
                      холодные бесключевые узлы (горячий путь движка не трогаем).
  /liqmap [BTC|ETH] — карта ликвидаций Morpho ниже текущей цены, шаг 0.25%: в каждом шаге — позиций, залог в монете,
                      долг $. Источник — вотчлист Morpho движка (HF < MORPHO_WATCHLIST_HF_THRESHOLD = 1.20, т.е. просадка
                      до ≈17%; позиции дальше в вотчлисте нет). Уровень позиции = liq_price (USD на момент чтения позиции)
                      против ТЕКУЩЕЙ цены её залога из кэша цен (Chainlink): просадка = 1 − liq_price / цена.
                      Только займы в долларовых стейблах: рынки с займом в WETH/cbBTC ликвидирует соотношение курсов,
                      а не падение цены монеты к доллару — их в карту не берём (счёт исключённых — в подвале).
"""
from __future__ import annotations

import json
import math
import os
import time
import urllib.request

import config

COLD_RPCS = ("https://mainnet.base.org", "https://base.drpc.org", "https://base-rpc.publicnode.com")
ETH_USD_FEED = "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70"     # Chainlink ETH/USD (Base), 8 знаков
BTC_USD_FEED = "0x64c911996D3c6aC71f9b455B1E8E7266BcbD848F"     # Chainlink BTC/USD (Base) — фид рынка cbBTC/USDC

USD_STABLES = {"USDC", "USDT", "USDS", "DAI", "USDBC", "GHO", "USDE", "USD0", "PYUSD", "LUSD", "FRXUSD", "USDT0"}
COINS = {
    "BTC": {"syms": {"CBBTC", "LBTC", "TBTC", "WBTC", "UNIBTC", "SOLVBTC", "CBTC"},
            "price_keys": ("cbBTC", "BTC", "WBTC"), "feed": BTC_USD_FEED, "dec": 4},
    "ETH": {"syms": {"WETH", "ETH", "CBETH", "WSTETH", "WEETH", "RETH", "WRSETH", "EZETH", "SUPEROETHB"},
            "price_keys": ("WETH", "ETH"), "feed": ETH_USD_FEED, "dec": 3},
}
STEP_PCT = 0.25
MAX_ROWS = 48


# ── RPC (холодные узлы) ────────────────────────────────────────────────────────

def _rpc_batch(calls: list) -> list:
    body = json.dumps([{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]).encode()
    err = None
    for u in COLD_RPCS:
        try:
            req = urllib.request.Request(u, data=body, headers={"Content-Type": "application/json", "User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=10) as r:
                res = json.load(r)
            if isinstance(res, list) and all("result" in x for x in res):
                return [x["result"] for x in sorted(res, key=lambda x: x["id"])]
            err = str(res)[:120]
        except Exception as e:                       # noqa: BLE001
            err = f"{type(e).__name__}: {str(e)[:80]}"
    raise RuntimeError(err or "rpc")


def _feed_usd(feed: str) -> float | None:
    try:
        return int(_rpc_batch([("eth_call", [{"to": feed, "data": "0x50d25bcd"}, "latest"])])[0], 16) / 1e8
    except Exception:
        return None


def _cache_price(keys) -> float | None:
    try:
        from cache import price_cache as _pc
        for k in keys:
            p = _pc.get_price(k)
            if p and p > 0:
                return float(p)
    except Exception:
        pass
    return None


def coin_price(coin: str) -> tuple[float | None, str]:
    c = COINS[coin]
    p = _cache_price(c["price_keys"])
    if p:
        return p, "кэш цен движка (Chainlink)"
    p = _feed_usd(c["feed"])
    return p, "Chainlink по RPC" if p else "нет цены"


# ── /wallets ─────────────────────────────────────────────────────────────────

def _addr_of(key: str) -> str | None:
    key = (key or "").strip()
    if not key:
        return None
    try:
        from eth_account import Account
        return Account.from_key(key).address
    except Exception:
        return None


def wallet_roles() -> list:
    """[(метка, адрес, роль)] — owner + все MORPHO_OPERATOR_KEY_N; роль — по живому конфигу."""
    low = lambda a: (a or "").strip().lower()                    # noqa: E731
    roles: dict = {}

    def put(addr, text):
        a = low(addr)
        if a:
            roles.setdefault(a, []).append(text)
    put(getattr(config, "V6_LANE", ""), "V6/VT6 — главная полоса Morpho: условные пачки за metacall Atlas "
                                        "(раунды ≥ $5k) + одиночки LITE")
    for a in getattr(config, "V6_VT_EXTRA_LANES", ()) or ():
        put(a, "VT6 доп. — Morpho, раунды Atlas &lt; $5k первыми")
    put(getattr(config, "V6_VT_LEFT_LANE", ""), "LEFT/LS1 — Morpho: остатки сверх потолка Atlas одиночками")
    put(getattr(config, "VT2_LANE", ""), "VT2G — гонка за обновлением цены Chainlink cbETH/AERO (Morpho без Atlas), "
                                         "стоящая условная tx на одну цель")
    mvt_assets = tuple(getattr(config, "MW_VT_LANE_ASSETS", ()) or ())
    put(getattr(config, "MW_VT_LANE", ""), "MVT — Moonwell: стоящие условные tx на платный разлок цены обёртки"
        + (f" ({'/'.join(mvt_assets)})" if mvt_assets else ""))
    if mvt_assets:
        put(getattr(config, "MW_VT_LANE2", ""), f"MVT-2 — Moonwell: платный разлок на всех рынках, кроме "
                                                f"{'/'.join(mvt_assets)} (VVV, WETH, AERO, cbBTC…)")
    for a in getattr(config, "MOONWELL_OWN_LANES", ()) or ():
        put(a, "Moonwell — свои выстрелы (реактивный, OCR2, governance)")
    try:
        from workers import mw_cash_vt as _mcv
        for a, syms in _mcv.parse_pinned(getattr(config, "MW_CV_PINNED", "") or ""):
            put(a, f"MCV — Moonwell, сухой рынок {'/'.join(sorted(syms))}: условные tx на пополнение кэша")
    except Exception:
        pass
    put(getattr(config, "MW_CV_LANE", ""), "MCV — Moonwell, плавающая полоса (прочие сухие рынки)")
    out = []
    owner = _addr_of(getattr(config, "PRIVATE_KEY", ""))
    if owner:
        out.append(("owner", owner, "владелец контрактов; сюда приходит прибыль ликвидаций (WETH/USDC), cron SWEEP "
                                    "разносит её по полосам. EIP-7702 — держать ≈0.0045 ETH на газ"))
    for n in range(1, 21):
        a = _addr_of(os.getenv(f"MORPHO_OPERATOR_KEY_{n}", ""))
        if not a:
            continue
        r = roles.get(a.lower())
        out.append((f"KEY_{n}", a, "; ".join(r) if r else "не назначена (резерв)"))
    return out


def _paused(addr: str) -> str:
    a = addr.lower()
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if a == (getattr(config, "VT2_LANE", "") or "").lower() and os.path.exists(os.path.join(root, "data", "vt2g_stop.json")):
            return " ⏸ пауза (data/vt2g_stop.json)"
    except Exception:
        pass
    return ""


def wallets_text() -> str:
    rows = wallet_roles()
    if not rows:
        return "💼 <b>Кошельки</b>\n\nКлючей в конфиге нет."
    try:
        bal = [int(x, 16) / 1e18 for x in _rpc_batch([("eth_getBalance", [a, "latest"]) for _, a, _ in rows])]
    except Exception as e:                           # noqa: BLE001
        return f"💼 <b>Кошельки</b>\n\n❌ балансы не прочитаны: {str(e)[:120]}"
    eth, src = coin_price("ETH")
    usd = lambda x: f"${x * eth:,.0f}" if eth else "—"            # noqa: E731
    lines = ["💼 <b>Кошельки le-base</b>",
             f"Курс ETH: <b>${eth:,.2f}</b> <i>({src})</i>" if eth else "Курс ETH: нет данных", ""]
    for (label, a, role), b in sorted(zip(rows, bal), key=lambda x: -x[1]):
        lines.append(f"<b>{label}</b> <code>{a[:6]}…{a[-4:]}</code> — <b>{b:.4f} ETH</b> ≈ {usd(b)} USDT{_paused(a)}")
        lines.append(f"  <i>{role}</i>")
    tot = sum(bal)
    lines += ["", f"<b>Итого: {tot:.4f} ETH ≈ {usd(tot)} USDT</b>"]
    try:
        bond = _atlas_bond([a for _, a, _ in rows])
        if bond > 0:
            lines.append(f"+ бонд Atlas (солвер): {bond:.4f} ETH ≈ {usd(bond)}")
    except Exception:
        pass
    return "\n".join(lines)


def _atlas_bond(addrs: list) -> float:
    atlas = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
    sel = "0x825ad607"                                # balanceOfBonded(address)
    res = _rpc_batch([("eth_call", [{"to": atlas, "data": sel + a[2:].lower().rjust(64, "0")}, "latest"]) for a in addrs])
    return sum(int(x, 16) for x in res) / 1e18


# ── /liqmap ──────────────────────────────────────────────────────────────────

def _positions(coin: str):
    """[(просадка %, монет, долг $, borrower)] позиций Morpho с залогом coin и займом в USD-стейбле; + счётчики."""
    from cache import morpho_watchlist as _mwl
    syms = COINS[coin]["syms"]
    coin_px, _ = coin_price(coin)
    out, skipped_loan, no_price, now_liq = [], 0, 0, []
    seen = set()
    for asset, bucket in _mwl.snapshot().items():
        if (asset or "").upper() not in syms:
            continue
        tok_px = _cache_price((asset,)) or None
        for borrower, pos in bucket.items():
            key = (borrower, getattr(pos, "collateral_asset", ""), getattr(pos, "debt_asset", ""))
            if key in seen:
                continue
            seen.add(key)
            if (getattr(pos, "debt_symbol", "") or "").upper() not in USD_STABLES:
                skipped_loan += 1
                continue
            liq = float(getattr(pos, "liq_price", 0.0) or 0.0)
            amt = float(getattr(pos, "collateral_amount", 0.0) or 0.0)
            debt = float(getattr(pos, "debt_amount", 0.0) or 0.0)
            hf = float(getattr(pos, "onchain_hf", 0.0) or 0.0)
            px = tok_px or (liq * hf if liq > 0 and hf > 0 else 0.0)
            if liq <= 0 or px <= 0 or amt <= 0:
                no_price += 1
                continue
            # монеты в «единицах coin»: LST/обёртки → по отношению их цены к цене монеты
            coins = amt * (px / coin_px) if coin_px else amt
            drop = (1.0 - liq / px) * 100.0
            if drop <= 0:
                now_liq.append((drop, coins, debt, borrower))
            else:
                out.append((drop, coins, debt, borrower))
    return out, now_liq, skipped_loan, no_price


def liqmap_text(coin: str) -> str:
    coin = coin.upper()
    if coin not in COINS:
        return "Формат: /liqmap BTC | /liqmap ETH"
    px, src = coin_price(coin)
    d = COINS[coin]["dec"]
    try:
        pos, now_liq, skipped_loan, no_price = _positions(coin)
    except Exception as e:                           # noqa: BLE001
        return f"📉 <b>Карта ликвидаций {coin}</b>\n\n❌ вотчлист Morpho не прочитан: {str(e)[:120]}"
    hdr = [f"📉 <b>Карта ликвидаций {coin}</b> — Morpho, шаг {STEP_PCT:g}%",
           f"Цена {coin}: <b>${px:,.0f}</b> <i>({src})</i>" if px else f"Цена {coin}: нет данных"]
    if now_liq:
        hdr.append(f"⚡ уже за чертой: {len(now_liq)} поз · {sum(c for _, c, _, _ in now_liq):,.{d}f} {coin} · "
                   f"долг ${sum(x for _, _, x, _ in now_liq):,.0f}")
    if not pos:
        return "\n".join(hdr + ["", "Позиций в вотчлисте нет (HF &lt; 1.20 — просадка до ≈17%)."])
    buckets: dict = {}
    for drop, coins, debt, _b in pos:
        k = int(math.floor(drop / STEP_PCT))
        b = buckets.setdefault(k, [0, 0.0, 0.0])
        b[0] += 1
        b[1] += coins
        b[2] += debt
    vols = sorted(v[1] for v in buckets.values())
    hot = vols[int(len(vols) * 0.8)] if len(vols) >= 5 else (vols[-1] if vols else 0)
    lines = hdr + ["", "<code>просадка    цена      поз  монет        долг</code>"]
    keys = sorted(buckets)
    shown = keys[:MAX_ROWS]
    for k in shown:
        n, coins, debt = buckets[k]
        lo = k * STEP_PCT
        level = px * (1 - (lo + STEP_PCT) / 100.0) if px else 0
        mark = "⚡" if coins >= hot and coins > 0 else "  "
        lines.append(f"<code>−{lo:5.2f}% ${level:>8,.0f} {n:4d} {coins:9.{d}f} ${debt / 1e3:7,.0f}k</code>{mark}")
    rest = keys[MAX_ROWS:]
    if rest:
        n = sum(buckets[k][0] for k in rest)
        c = sum(buckets[k][1] for k in rest)
        x = sum(buckets[k][2] for k in rest)
        lines.append(f"<code>ниже −{rest[0] * STEP_PCT:.2f}%: {n} поз · {c:,.{d}f} {coin} · ${x / 1e3:,.0f}k</code>")
    tot_n = len(pos)
    tot_c = sum(c for _, c, _, _ in pos)
    tot_d = sum(x for _, _, x, _ in pos)
    lines += ["", f"Всего ниже цены: {tot_n} поз · {tot_c:,.{d}f} {coin} · долг ${tot_d:,.0f}"]
    foot = (f"\n<i>Строка «−X%» — позиции, которые ликвидируются при падении от −X% до −(X+{STEP_PCT:g})%; «цена» — нижняя "
            f"граница шага. ⚡ — верхние 20% шагов по объёму. Вотчлист — HF &lt; 1.20 (≈−17%). Займы не в $-стейблах "
            f"исключены: {skipped_loan}; без цены: {no_price}. Moonwell не входит.</i>")
    return "\n".join(lines) + foot
