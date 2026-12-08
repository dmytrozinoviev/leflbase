#!/usr/bin/env bash
# Раннер пробников на проде le-base (BR2a+): замер идёт ТОЛЬКО на сервере, локальная машина не ждёт.
#
#   prod_probe_run.sh <имя> <пробник.py> <разбор.py> [аргументы пробника…]
#
# Что делает (на сервере, в фоне, под nice 10, из /opt/le-base — env прода через config/load_dotenv):
#   1. каталог ~/probes/<имя>_<UTC-время>/: probe.jsonl, probe.log, report.txt;
#   2. пробник → по завершении разбор `разбор.py probe.jsonl` → report.txt;
#   3. Telegram (бот и чат из .env движка): «<имя> готов: путь, события, первые строки отчёта» или «упал: код».
# Только чтение RPC; в .env, код и сервис движка не пишет. Ключи и URL не печатает.
#
# Запуск с локальной машины (одна команда, сразу возвращается):
#   K=~/.ssh/id_ed25519_le_base_lightsail; H=ubuntu@100.60.101.139
#   scp -i $K scripts/prod_probe_run.sh scripts/br2a_confirm_state_probe.py scripts/br2a_report.py $H:probes/bin/
#   ssh -i $K $H 'nohup bash probes/bin/prod_probe_run.sh br2a probes/bin/br2a_confirm_state_probe.py \
#        probes/bin/br2a_report.py --min 150 </dev/null >/dev/null 2>&1 &'
# Забрать результат:  ssh -i $K $H 'ls -t ~/probes | head; cat ~/probes/<каталог>/report.txt'
#
# PROBE_NICE=0 — без nice (замеры задержки/ёмкости, BR2a-2: nice 10 на 2 vCPU сам даёт задержку).
# Ожидание уже запущенного процесса (без перезапуска): PROBE_WAIT_PID=<pid> PROBE_JSONL=<файл> prod_probe_run.sh …
set -u
NAME="$1"; PROBE="$(readlink -f "$2")"; REPORT="$(readlink -f "$3")"; shift 3
DIR="$HOME/probes/${NAME}_$(date -u +%Y%m%d_%H%M)"
mkdir -p "$DIR"
cd /opt/le-base || exit 1

if [ -n "${PROBE_WAIT_PID:-}" ]; then
  while kill -0 "$PROBE_WAIT_PID" 2>/dev/null; do sleep 30; done
  cp "${PROBE_JSONL}" "$DIR/probe.jsonl"; rc=0
else
  nice -n "${PROBE_NICE:-10}" venv/bin/python3 -u "$PROBE" --out "$DIR/probe.jsonl" "$@" > "$DIR/probe.log" 2>&1; rc=$?
fi
python3 "$REPORT" "$DIR/probe.jsonl" > "$DIR/report.txt" 2>&1

tg_val() { grep -E "^$1=" .env | head -1 | cut -d= -f2- | sed -E 's/[[:space:]]+#.*$//; s/^["'\'']//; s/["'\'']$//'; }
TOKEN="$(tg_val TELEGRAM_BOT_TOKEN)"; CHAT="$(tg_val TELEGRAM_CHAT_ID)"
if [ "$rc" = 0 ]; then
  MSG="🔬 [le-base] пробник ${NAME} готов: ${DIR}/report.txt"$'\n'"$(head -c 3000 "$DIR/report.txt")"
else
  MSG="🔴 [le-base] пробник ${NAME} упал (rc=${rc}): ${DIR}/probe.log"$'\n'"$(tail -c 1500 "$DIR/probe.log")"
fi
[ -n "$TOKEN" ] && [ -n "$CHAT" ] && curl -s -m 20 "https://api.telegram.org/bot${TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=${MSG}" > /dev/null
echo "done rc=$rc dir=$DIR" > "$DIR/DONE"
