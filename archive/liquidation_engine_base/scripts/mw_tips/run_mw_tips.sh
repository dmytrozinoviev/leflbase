#!/usr/bin/env bash
# MW-TIPS 13.11: история чаевых победителей Moonwell — сбор 7 сут (публичные узлы, не ключи движка) → отчёт → TG.
set -u
cd "$(dirname "$0")"
DAYS=${1:-7}
tg() { /opt/le-base/venv/bin/python - "$1" <<'P'
import json, socket, sys, urllib.parse, urllib.request
_g = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: [x for x in _g(*a, **k) if x[0] == socket.AF_INET]   # TG только v4
env = dict(l.split("=", 1) for l in open("/opt/le-base/.env").read().splitlines() if "=" in l and not l.startswith("#"))
tok, chat = env["TELEGRAM_BOT_TOKEN"].split()[0], env["TELEGRAM_CHAT_ID"].split()[0]
txt = sys.argv[1][:3900]
urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage",
                       urllib.parse.urlencode({"chat_id": chat, "text": txt}).encode(), timeout=20)
P
}
tg "🔎 MW-TIPS старт: история чаевых победителей Moonwell за ${DAYS} сут (сбор ~30–60 мин, публичные узлы). Итог придёт сюда."
T0=$(date +%s)
if nice -n 19 python3 -I mw_tips_fetch.py "$DAYS" data.json > fetch.log 2>&1 && \
   python3 -I mw_tips_report.py data.json report.md > /dev/null 2>> fetch.log; then
  tg "✅ MW-TIPS готово за $(( ($(date +%s)-T0)/60 )) мин — ~/probes/mw_tips_20261113/report.md
$(head -c 3500 report.md)"
else
  tg "🔴 MW-TIPS упал через $(( ($(date +%s)-T0)/60 )) мин: $(tail -c 600 fetch.log)"
fi
