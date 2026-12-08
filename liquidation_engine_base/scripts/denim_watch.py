#!/usr/bin/env python3
"""Сторож перехода Base mainnet на Denim (200-мс канонические блоки вместо флешблоков) → пуши в Telegram.

Зачем: пути 1/2 Morpho (разлок Atlas, transmit) и FT/RG/FU Moonwell живут на потоке флешблоков
`wss://mainnet.flashblocks.base.org/ws` и `eth_getLogs(pending)`. После Denim потока нет — движок слепнет,
пока не переведён на `newHeads`/`logs` (docs.base.org/upgrades/denim/migrate-from-flashblocks).

27.10.2026: релиз клиента base/base v1.5.1 (22.10) — «Denim support on Base Mainnet, activating November 5 at
18:00:00 UTC»; docs.base.org пока «Mainnet | Planning | November 2026».

Источники (каждый запуск — цепь; документация и GitHub — не чаще раза в DOCS_EVERY_SEC):
  1. цепь — блоков в секунду по eth_blockNumber между запусками: сейчас ≈0.5, после Denim ≈5 → 🔴 пуш (2 замера подряд);
  2. GitHub base/base — новый релиз, строки про Denim/Mainnet; дата «activating <Month> <d> at HH:MM:SS UTC» — перенос → пуш;
  3. docs.base.org/upgrades/denim/overview.md — строка «| Mainnet |» изменилась → пуш;
  4. отсчёт до активации: за 4 дня, 1 день, 1 час и +15 мин после — пуш с чек-листом; +15 мин — ещё и
     переключился ли движок (строка `[DENIM] 🔴 … подтверждён цепью` в journalctl -u le-base, С4e 31.10).
Сбой источника 3 запуска подряд — пуш «сторож слеп». Только stdlib; токен TG — из /opt/le-base/.env.

    */2 * * * * python3 ~/probes/bin/denim_watch.py >> ~/probes/denim_watch/cron.log 2>&1
    python3 ~/probes/bin/denim_watch.py --remind "текст"     # разовое напоминание (cron на дату)
    python3 ~/probes/bin/denim_watch.py --status              # печать состояния, без пушей
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ENV = os.environ.get("DENIM_ENV", "/opt/le-base/.env")
STATE = os.path.expanduser(os.environ.get("DENIM_STATE", "~/probes/denim_watch/state.json"))
RPCS = ("https://mainnet.base.org", "https://base-rpc.publicnode.com")
GH = "https://api.github.com/repos/base/base/releases?per_page=5"
DOCS = "https://docs.base.org/upgrades/denim/overview.md"
DOCS_EVERY_SEC = 1800
RATE_DENIM = 1.5                 # блоков/с: Base до Denim 0.5, после ≈5
DEFAULT_ACT = "2026-11-05T18:00:00+00:00"   # base/base v1.5.1
COUNTDOWN = ((4 * 86400, "за 4 дня"), (86400, "за сутки"), (3600, "за час"), (-900, "+15 мин после"))
CHECKLIST = ("le-base переключается сам, по цепи (С4d): ждать пуши движка «🔴 Denim подтверждён цепью» и "
             "«📊 Denim +5 мин»; состояние — /denim в боте. Нет пушей — journalctl -u le-base | grep DENIM; "
             "откат — DENIM_MODE=old. Чек-лист — new_directions/r2_windows/w1_denim/reports/s04c_… §6 п.8–11.")
UA = {"user-agent": "Mozilla/5.0 (denim-watch)"}


def _env(key: str) -> str:
    try:
        for line in open(ENV):
            if line.startswith(key + "="):
                v = line.split("=", 1)[1].strip()
                return re.sub(r"\s+#.*$", "", v).strip("\"'")
    except OSError:
        pass
    return ""


def tg(text: str) -> bool:
    tok, chat = _env("TELEGRAM_BOT_TOKEN"), _env("TELEGRAM_CHAT_ID")
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} TG: {text[:300]}")
    if not tok or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900], "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=20)
        return True
    except Exception as e:                              # noqa: BLE001 — без пуша, но с журналом
        print(f"TG error: {type(e).__name__}")
        return False


def _get(url: str, timeout: int = 20) -> str:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read().decode()


def _rpc_block() -> int:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()
    for url in RPCS:
        try:
            req = urllib.request.Request(url, body, {"content-type": "application/json", **UA})
            return int(json.loads(urllib.request.urlopen(req, timeout=15).read())["result"], 16)
        except Exception:                               # noqa: BLE001 — следующий узел
            continue
    raise RuntimeError("все RPC молчат")


def load() -> dict:
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def _fail(st: dict, src: str, err: Exception) -> None:
    f = st.setdefault("fails", {})
    f[src] = f.get(src, 0) + 1
    print(f"{src} error: {type(err).__name__}: {str(err)[:120]}")
    if f[src] == 3:
        tg(f"⚠️ Denim-сторож: источник «{src}» не отвечает 3 раза подряд ({type(err).__name__}) — слежка частично слепа")


def _ok(st: dict, src: str) -> None:
    f = st.setdefault("fails", {})
    if f.get(src, 0) >= 3:
        tg(f"✅ Denim-сторож: источник «{src}» снова отвечает")
    f[src] = 0


def check_chain(st: dict, now: float) -> None:
    try:
        b = _rpc_block()
    except Exception as e:                              # noqa: BLE001
        _fail(st, "цепь", e)
        return
    _ok(st, "цепь")
    prev = st.get("chain")
    st["chain"] = {"block": b, "t": now}
    if not prev or now - prev["t"] < 20:
        return
    rate = (b - prev["block"]) / (now - prev["t"])
    st["rate"] = round(rate, 3)
    hits = st.get("rate_hits", 0) + 1 if rate > RATE_DENIM else 0
    st["rate_hits"] = hits
    if hits >= 2 and not st.get("denim_detected"):
        st["denim_detected"] = now
        tg(f"🔴 DENIM В ЦЕПИ: Base mainnet {rate:.2f} блока/с (было ≈0.5) — 200-мс блоки, флешблоков больше нет.\n"
           + CHECKLIST)


def _parse_act(text: str) -> str | None:
    m = re.search(r"Denim[^\n]*?Mainnet[^\n]*?activating\s+([A-Z][a-z]+)\s+(\d{1,2})\s+at\s+(\d{1,2}:\d{2}:\d{2})\s*UTC",
                  text) or re.search(r"Mainnet[^\n]*?Denim[^\n]*?([A-Z][a-z]+)\s+(\d{1,2})\s+at\s+(\d{1,2}:\d{2}:\d{2})\s*UTC",
                                     text)
    if not m:
        return None
    try:
        d = datetime.strptime(f"{m.group(1)} {m.group(2)} 2026 {m.group(3)}", "%B %d %Y %H:%M:%S")
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc).isoformat()


def check_github(st: dict) -> None:
    try:
        rel = json.loads(_get(GH))
    except Exception as e:                              # noqa: BLE001
        _fail(st, "GitHub base/base", e)
        return
    _ok(st, "GitHub base/base")
    seen = set(st.get("gh_seen", []))
    first = not seen
    for r in reversed(rel):
        tag, body = r.get("tag_name", ""), r.get("body") or ""
        act = _parse_act(body)
        if act and act != st.get("activation"):
            old = st.get("activation")
            st["activation"] = act
            st["countdown_sent"] = []
            if old:
                tg(f"⚠️ Denim mainnet: дата активации изменилась {old} → {act} (base/base {tag})\n{r.get('html_url')}")
        if tag in seen:
            continue
        seen.add(tag)
        if first:
            continue
        lines = [l.strip() for l in body.splitlines() if re.search(r"(?i)denim|mainnet|hardfork|activat", l)]
        if lines:
            tg(f"🆕 base/base {tag}: " + " | ".join(lines[:4])[:900] + f"\n{r.get('html_url')}")
    st["gh_seen"] = sorted(seen)[-30:]


def check_docs(st: dict) -> None:
    try:
        md = _get(DOCS)
    except Exception as e:                              # noqa: BLE001
        _fail(st, "docs.base.org", e)
        return
    _ok(st, "docs.base.org")
    row = next((l.strip() for l in md.splitlines() if l.strip().lower().startswith("| mainnet")), "")
    if not row:
        return
    old = st.get("docs_row")
    st["docs_row"] = row
    if old and old != row:
        tg(f"🆕 docs.base.org Denim: «{old}» → «{row}»\n{DOCS.removesuffix('.md')}")


def _engine_switched() -> bool | None:
    """Строка движка «[DENIM] 🔴 … подтверждён цепью» в журнале за 40 мин (None — журнал не прочитан)."""
    import subprocess
    try:
        out = subprocess.run(["journalctl", "-u", "le-base", "--since", "-40 min", "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return None
    if not out:
        return None
    return "[DENIM] 🔴" in out and "подтверждён цепью" in out


def check_countdown(st: dict, now: float) -> None:
    act = st.get("activation") or DEFAULT_ACT
    t = datetime.fromisoformat(act).timestamp()
    sent = set(st.get("countdown_sent", []))
    for lead, label in COUNTDOWN:
        if label in sent or now < t - lead:
            continue
        if now > t - lead + 6 * 3600:                  # пропустили окно (сторож стоял) — молча отметить
            sent.add(label)
            continue
        sent.add(label)
        if lead > 0:
            tg(f"⏰ Denim mainnet {label}: активация {act.replace('+00:00', ' UTC')}.\n{CHECKLIST}")
        else:
            seen = "уже видна в цепи ✅" if st.get("denim_detected") else f"в цепи пока НЕ видна (блоков/с {st.get('rate')})"
            eng = {True: "движок переключился ✅", False: "движок НЕ переключился 🔴 (строки [DENIM] 🔴 нет)",
                   None: "журнал движка не прочитан"}[_engine_switched()]
            tg(f"⏰ Denim mainnet {label} активации: смена {seen}; {eng}.\n{CHECKLIST}")
    st["countdown_sent"] = sorted(sent)


def main() -> None:
    st = load()
    now = time.time()
    if "--status" in sys.argv:
        print(json.dumps(st, ensure_ascii=False, indent=1))
        return
    if "--remind" in sys.argv:
        i = sys.argv.index("--remind")
        msg = sys.argv[i + 1] if len(sys.argv) > i + 1 else "проверить переход Base на Denim"
        act = (st.get("activation") or DEFAULT_ACT).replace("+00:00", " UTC")
        tg(f"⏰ Напоминание: {msg}\nАктивация Denim mainnet: {act}; блоков/с сейчас {st.get('rate')}; "
           f"в цепи {'✅ видна' if st.get('denim_detected') else 'не видна'}.\n{CHECKLIST}")
        return
    started = bool(st)
    check_chain(st, now)
    if now - st.get("docs_t", 0) >= DOCS_EVERY_SEC:
        st["docs_t"] = now
        check_github(st)
        check_docs(st)
    if not started:
        st.setdefault("activation", DEFAULT_ACT)
        tg(f"👁 Denim-сторож запущен (le-base, cron 2 мин): цепь (блоков/с), релизы base/base, docs.base.org. "
           f"Активация mainnet: {st['activation'].replace('+00:00', ' UTC')}; docs: «{st.get('docs_row', '?')}».")
    check_countdown(st, now)
    save(st)


if __name__ == "__main__":
    main()
