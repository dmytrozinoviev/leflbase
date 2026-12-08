#!/usr/bin/env python3
"""DPR (13.11): сутки le-base одним сообщением в TG — деньги рынка, что взяли мы по каждому пути, газ, полосы.

Зачем: решения по раскладке капитала и путям — по факту за сутки, а не по разборам по запросу (ревью 13.11).
Источник — журнал le-base (journalctl), балансы полос — цепь (публичные узлы). Только stdlib.

Разделы:
  • Morpho: премия за сутки, Atlas / вне Atlas (MORPHO_MISSED), крупнейшие взявшие вне Atlas;
  • наши пути: LEFT (остатки сверх потолка Atlas — планы, поставлено, легло), V6 (сводки раундов: взято, профит),
    Moonwell (наши ликвидации, выстрелы, пропуски по причинам), MVT (статус за сутки);
  • полосы: баланс сейчас и Δ к прошлому отчёту (state-файл), здоровье сервиса (рестарты, Traceback).

cron (сервер, 06:00 UTC = 09:00 TR):
  0 6 * * * cd /opt/le-base && venv/bin/python scripts/daily_pour_report.py >> ~/probes/daily_report/cron.log 2>&1
usage: daily_pour_report.py [--hours 24] [--dry] [--log FILE]   (--log — разбор сохранённого `journalctl -o cat`)
"""
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone

ENV = os.environ.get("DPR_ENV", "/opt/le-base/.env")
STATE = os.path.expanduser(os.environ.get("DPR_STATE", "~/probes/daily_report/state.json"))
RPCS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com", "https://base.drpc.org")
ETH_USD_FEED = "0x71041dddad3595F9CEd3DcCFBe3D1F4b0a16Bb70"     # Chainlink ETH/USD (Base), latestAnswer 8 знаков

RX_MISSED = re.compile(r"MORPHO_MISSED\] (\S+) \S+ repaid≈\$[\d,]+ premium≈\$([\d,.]+) by (\S+)( 🏛ATLAS)?")
RX_SUMMARY = re.compile(r"\[V6\] summary (\S+) round=(\d+) .*landed=(\d+) batches=(\d+) liquidated=(\d+) "
                        r"profit_raw=(\d+)")
RX_MISS = re.compile(r"\[V6\] MISS \S+ round=\d+ вне Atlas ≈\$([\d,]+)")
RX_LEFT_PLAN = re.compile(r"\[V6\] vt left plan \S+ round=(\d+) .*целей (\d+) \$([\d,.]+)")
RX_LEFT_PLACED = re.compile(r"\[V6\] vt placed .*lane=0x(\w{8})")
RX_VT_RESULT = re.compile(r"\[V6\] vt result \S+ round=\d+ landed=(\[.*?\]) .*lane=0x(\w{8})")
RX_MW_LIQ = re.compile(r"\[MW_TG\] liquidation (OURS|foreign) \S+ (\S+) repay=\$([\d,]+) prem≈\$([\d,]+).*?why=(.*)$")
RX_MW_FIRE = re.compile(r"\[MW_SHOT\] FIRE (\w+)")
RX_ATLAS_BLK = re.compile(r"MORPHO_MISSED\] \S+ \S+ repaid≈\$[\d,]+ premium≈\$([\d,.]+) by \S+ 🏛ATLAS solver=(\S+) "
                          r"block=(\d+)")
ATLAS_EP = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"   # Atlas EntryPoint (Base)
SOLVER_TX_RESULT = "0x94e79da3"                           # topic0-префикс: word1 — ставка, word3 — успех
RX_MVT = re.compile(r"\[MVT\] status placed=(\d+) .*landed=(\d+) won=(\d+) .*day gas=\$([\d.]+) profit=\$([\d.]+)")


def _env(key: str) -> str:
    try:
        for line in open(ENV, encoding="utf-8"):
            if line.startswith(key + "="):
                return re.sub(r"\s+#.*$", "", line.split("=", 1)[1].strip()).strip("\"'")
    except OSError:
        pass
    return ""


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def _rpc(method: str, params: list):
    for i in range(6):
        try:
            req = urllib.request.Request(RPCS[i % len(RPCS)], json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                {"content-type": "application/json", "user-agent": "curl/8"})
            r = json.loads(urllib.request.urlopen(req, timeout=15).read())
            if r.get("result") is not None:
                return r["result"]
        except Exception:                                 # noqa: BLE001 — публичные узлы: следующий
            pass
        time.sleep(1 + i)
    return None


def eth_usd() -> float:
    r = _rpc("eth_call", [{"to": ETH_USD_FEED, "data": "0x50d25bcd"}, "latest"])
    return int(r, 16) / 1e8 if r else 0.0


def lanes() -> dict:
    """Полосы из .env: имя → адрес (lower)."""
    out = {}
    for name, key in (("V6", "V6_LANE"), ("LEFT", "V6_VT_LEFT_LANE"), ("MVT", "MW_VT_LANE")):
        a = _env(key).lower()
        if a:
            out[name] = a
    for i, a in enumerate(x.strip().lower() for x in _env("MOONWELL_OWN_LANES").split(",") if x.strip()):
        out[f"MW{'' if i == 0 else i + 1}"] = a
    return out


def balances(ls: dict) -> dict:
    out = {}
    for name, a in ls.items():
        r = _rpc("eth_getBalance", [a, "latest"])
        out[name] = int(r, 16) / 1e18 if r else None
    return out


def journal(hours: float, path: str | None) -> list:
    if path:
        return open(path, encoding="utf-8", errors="replace").read().splitlines()
    out = subprocess.run(["sudo", "journalctl", "-u", "le-base", "--since", f"-{int(hours * 60)}min", "-o", "cat"],
                         capture_output=True, text=True, timeout=300).stdout
    return out.splitlines()


def health() -> str:
    try:
        r = subprocess.run(["systemctl", "show", "le-base", "-p", "NRestarts,ActiveState,ActiveEnterTimestamp"],
                           capture_output=True, text=True, timeout=20).stdout
        d = dict(x.split("=", 1) for x in r.split() if "=" in x)
        return f"{d.get('ActiveState', '?')}, рестартов {d.get('NRestarts', '?')}"
    except Exception as e:                                # noqa: BLE001
        return f"? ({type(e).__name__})"


def parse(lines: list, left_lane: str) -> dict:
    s = {"atlas": 0.0, "out": 0.0, "n_atlas": 0, "n_out": 0, "takers": Counter(), "out_pairs": Counter(),
         "v6_rounds": 0, "v6_landed_rounds": 0, "v6_liq": 0, "v6_profit_raw": 0, "miss": 0.0, "n_miss": 0,
         "left_plans": 0, "left_prize": 0.0, "left_placed": 0, "left_landed": 0, "left_tx_landed": 0,
         "mw_ours": 0.0, "n_mw_ours": 0, "mw_foreign": 0.0, "mw_why": defaultdict(float), "mw_fire": Counter(),
         "mvt": None, "traceback": 0, "atlas_blk": defaultdict(float)}
    lp = left_lane[2:10].lower() if left_lane else ""
    for ln in lines:
        if "Traceback" in ln:
            s["traceback"] += 1
        m = RX_MISSED.search(ln)
        if m:
            p = _f(m.group(2))
            if m.group(4):
                s["atlas"] += p
                s["n_atlas"] += 1
                mb = RX_ATLAS_BLK.search(ln)
                if mb:
                    s["atlas_blk"][int(mb.group(3))] += p
            else:
                s["out"] += p
                s["n_out"] += 1
                s["takers"][m.group(3)[:10]] += p
                s["out_pairs"][m.group(1)] += p
            continue
        m = RX_SUMMARY.search(ln)
        if m:
            s["v6_rounds"] += 1
            if int(m.group(5)) > 0:
                s["v6_landed_rounds"] += 1
                s["v6_liq"] += int(m.group(5))
                s["v6_profit_raw"] += int(m.group(6))
            continue
        m = RX_MISS.search(ln)
        if m:
            s["miss"] += _f(m.group(1))
            s["n_miss"] += 1
            continue
        m = RX_LEFT_PLAN.search(ln)
        if m:
            s["left_plans"] += 1
            s["left_prize"] += _f(m.group(3))
            continue
        m = RX_LEFT_PLACED.search(ln)
        if m and lp and m.group(1).lower() == lp:
            s["left_placed"] += 1
            continue
        m = RX_VT_RESULT.search(ln)
        if m and lp and m.group(2).lower() == lp:
            n = m.group(1).count("(")
            if n:
                s["left_landed"] += 1
                s["left_tx_landed"] += n
            continue
        m = RX_MW_LIQ.search(ln)
        if m:
            p = _f(m.group(4))
            if m.group(1) == "OURS":
                s["mw_ours"] += p
                s["n_mw_ours"] += 1
            else:
                s["mw_foreign"] += p
                why = m.group(5)
                k = ("нет кошелька" if "no_operator" in why else "не кандидат" if "не кандидат" in why
                     else "проиграли выстрел" if "стреляли" in why else "мелочь/прочее")
                s["mw_why"][k] += p
            continue
        m = RX_MW_FIRE.search(ln)
        if m:
            s["mw_fire"][m.group(1)] += 1
            continue
        m = RX_MVT.search(ln)
        if m:
            s["mvt"] = tuple(m.groups())
    return s


def render(s: dict, bal: dict, prev: dict, eth: float, hours: float) -> str:
    tot = s["atlas"] + s["out"]
    share = 100 * s["atlas"] / tot if tot else 0.0
    L = [f"📊 le-base за {hours:.0f} ч ({datetime.now(timezone.utc):%d.%m %H:%M} UTC)", ""]
    L.append(f"Morpho рынок: ${tot:,.0f} — Atlas ${s['atlas']:,.0f} ({share:.1f}%), вне ${s['out']:,.0f}")
    if s["takers"]:
        L.append("  вне Atlas взяли: " + ", ".join(f"{a} ${v:,.0f}" for a, v in s["takers"].most_common(3)))
    L.append("")
    L.append(f"LEFT (остатки >30): раундов {s['left_plans']} (${s['left_prize']:,.0f} в плане), поставлено "
             f"{s['left_placed']}, легло раундов {s['left_landed']} ({s['left_tx_landed']} tx)")
    v6_usd = s["v6_profit_raw"] / 1e6                     # профит контракта V6/V7 — в токене долга (почти всегда USDC)
    L.append(f"V6/LEFT сводки: раундов {s['v6_rounds']}, со взятием {s['v6_landed_rounds']}, ликвидаций {s['v6_liq']}, "
             f"профит ≈${v6_usd:,.2f}" + (f"; MISS ×{s['n_miss']} ≈${s['miss']:,.0f} вне Atlas" if s["n_miss"] else ""))
    fires = ", ".join(f"{k} {v}" for k, v in s["mw_fire"].most_common()) or "0"
    L.append(f"Moonwell: наши ×{s['n_mw_ours']} ${s['mw_ours']:,.0f}; выстрелов {fires}; чужие ${s['mw_foreign']:,.0f}"
             + (" (" + ", ".join(f"{k} ${v:,.0f}" for k, v in sorted(s["mw_why"].items(), key=lambda kv: -kv[1])
                     if v >= 1) + ")" if s["mw_why"] else ""))
    if s["mvt"]:
        placed, landed, won, gas, prof = s["mvt"]
        L.append(f"MVT (сутки): выставлено {placed}, легло {landed}, выиграно {won}, газ ${gas}, профит ${prof}")
    L.append("")
    parts = []
    for name, b in bal.items():
        if b is None:
            parts.append(f"{name} ?")
            continue
        d = b - prev[name] if isinstance(prev.get(name), (int, float)) else None
        parts.append(f"{name} {b:.4f}" + (f" ({d:+.4f})" if d is not None and abs(d) >= 0.00005 else ""))
    tot_eth = sum(b for b in bal.values() if b is not None)
    L.append("Полосы ETH: " + " · ".join(parts) + (f" = {tot_eth:.4f} (≈${tot_eth * eth:,.0f})" if eth else ""))
    L.append(f"Сервис: {health()}, Traceback {s['traceback']}")
    return "\n".join(L)


def atlas_solvers(s: dict, eth: float) -> list:
    """ASV (20.11): солвер выключен — сколько Atlas отдаёт солверам (то, что мы без капитала не покрываем).
    Раунд = блок metacall с ликвидациями Morpho; премия — наши строки MORPHO_MISSED 🏛ATLAS; ставка победителя и газ —
    логи EntryPoint и квитанция metacall (≈2 запроса на раунд, холодные узлы). Солверу = премия − ставка − газ×1.1
    (до проскальзывания продажи залога). Курс ETH — на момент отчёта."""
    blks = s.get("atlas_blk") or {}
    if not blks or not eth:
        return []
    prem = bid = gas = 0.0
    n_ok, by = 0, defaultdict(lambda: [0, 0.0])
    for b, p in sorted(blks.items()):
        logs = _rpc("eth_getLogs", [{"address": ATLAS_EP, "fromBlock": hex(b), "toBlock": hex(b)}]) or []
        win = None
        for lg in logs:
            if not lg["topics"][0].startswith(SOLVER_TX_RESULT):
                continue
            d = lg["data"][2:]
            w = [int(d[i:i + 64], 16) for i in range(0, len(d), 64)]
            if len(w) > 3 and w[3]:
                win = (w[1] / 1e18, "0x" + lg["topics"][1][-40:], lg["transactionHash"])
        if not win:
            continue
        rc = _rpc("eth_getTransactionReceipt", [win[2]]) or {}
        g = int(rc.get("gasUsed", "0x0"), 16) * int(rc.get("effectiveGasPrice", "0x0"), 16) * 1.1 / 1e18
        n_ok += 1
        prem += p
        bid += win[0] * eth
        gas += g * eth
        keep = p - win[0] * eth - g * eth
        by[win[1][:10]][0] += 1
        by[win[1][:10]][1] += keep
    if not n_ok:
        return [f"Atlas солверы: раундов {len(blks)}, ставки не прочитаны (RPC)"]
    keep = prem - bid - gas
    top = sorted(by.items(), key=lambda kv: -kv[1][1])[:3]
    return [f"Atlas — солверам (мы выкл. с 20.11): раундов {n_ok}/{len(blks)}, премия ${prem:,.0f} → протоколу ставками "
            f"${bid:,.0f} ({100 * bid / prem:.0f}%), газ ${gas:,.0f}, солверам ${keep:,.0f} ({100 * keep / prem:.1f}%, "
            f"до проскальзывания)",
            "  солверы: " + ", ".join(f"{a} ${v[1]:,.0f} ({v[0]} р.)" for a, v in top)]


def tg(text: str) -> bool:
    tok, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        print("TG: нет токена/чата")
        return False
    orig = socket.getaddrinfo

    def v4(host, port, family=0, *a, **k):                # IPv6 к Telegram теряет ~8% connect (память 22.10)
        return orig(host, port, socket.AF_INET, *a, **k)

    socket.getaddrinfo = v4
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900],
                                       "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=20)
        return True
    except Exception as e:                                # noqa: BLE001
        print(f"TG error: {type(e).__name__}")
        return False
    finally:
        socket.getaddrinfo = orig


def main() -> int:
    args = sys.argv[1:]
    hours = float(args[args.index("--hours") + 1]) if "--hours" in args else 24.0
    log = args[args.index("--log") + 1] if "--log" in args else None
    dry = "--dry" in args
    ls = lanes()
    s = parse(journal(hours, log), ls.get("LEFT", ""))
    bal = balances(ls)
    try:
        prev = json.load(open(STATE, encoding="utf-8"))
    except (OSError, ValueError):
        prev = {}
    eth = eth_usd()
    text = render(s, bal, prev, eth, hours)
    try:
        extra = atlas_solvers(s, eth)
    except Exception as e:                                # noqa: BLE001 — отчёт важнее блока солверов
        extra = [f"Atlas солверы: ошибка {type(e).__name__}"]
    if extra:
        head, sep, tail = text.partition("\n\nLEFT")
        text = head + "\n" + "\n".join(extra) + sep + tail if sep else text + "\n" + "\n".join(extra)
    print(text)
    if dry:
        return 0
    tg(text)
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    json.dump({k: v for k, v in bal.items() if v is not None}, open(STATE, "w", encoding="utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
