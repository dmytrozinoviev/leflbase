#!/usr/bin/env bash
# R2 W1 С3 — раннер проб на Ohio/Virginia (копия ~/research/bin/run_probe.sh Hetzner; TG по IPv4 — на le-base IPv6 к TG теряется).
#   c3_run.sh <имя> <команда…>     @DIR@ → каталог прогона ~/probes/c3/runs/<имя>_<UTC>/ (report.txt, probe.log, cmd.txt, DONE)
# Не перезаливать, пока идёт прогон (bash дочитывает скрипт с диска): pgrep -af c3_run пусто.
set -u
NAME="$1"; shift
C3="$HOME/probes/c3"
DIR="$C3/runs/${NAME}_$(date -u +%Y%m%d_%H%M)"
mkdir -p "$DIR"
args=(); for a in "$@"; do args+=("${a//@DIR@/$DIR}"); done
echo "start $(date -u +%FT%TZ) ${args[*]}" > "$DIR/cmd.txt"
nice -n "${PROBE_NICE:-10}" "${args[@]}" > "$DIR/report.txt" 2> "$DIR/probe.log"; rc=$?
echo "end $(date -u +%FT%TZ) rc=$rc" >> "$DIR/cmd.txt"
TOKEN=""; CHAT=""
[ -f "$C3/.tg" ] && . "$C3/.tg"
if [ "$rc" = 0 ]; then
  MSG="🔬 [c3] ${NAME} готов: ${DIR}/report.txt"$'\n'"$(head -c 3200 "$DIR/report.txt")"
else
  MSG="🔴 [c3] ${NAME} упал (rc=${rc}): ${DIR}/probe.log"$'\n'"$(tail -c 1500 "$DIR/probe.log")"
fi
[ -n "$TOKEN" ] && [ -n "$CHAT" ] && curl -4 -s -m 20 "https://api.telegram.org/bot${TOKEN}/sendMessage" \
  --data-urlencode "chat_id=${CHAT}" --data-urlencode "text=${MSG}" > /dev/null
echo "rc=$rc" > "$DIR/DONE"
exit "$rc"
