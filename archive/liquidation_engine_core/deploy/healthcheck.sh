#!/usr/bin/env bash
# healthcheck.sh — состояние ядра lec на pylnist (S6): сервис, рестарты, sha кода против локального, последний
# heartbeat / старт из журнала, Traceback в journald, STOP-файл. Только чтение.
set -uo pipefail
SRC="$(cd "$(dirname "$0")/.." && pwd)"
HOST=pylnist; SERVICE=lec-gnosis
cd "$SRC"
export LC_ALL=C
LOCAL=$(cat main.py commands.py core/*.py adapters/aave_v3/*.py triggers/chainlink_ocr/*.py networks/gnosis/network.toml | shasum | cut -c1-12)
ssh "$HOST" "export LC_ALL=C; cd /opt/lec; \
  echo \"сервис: \$(systemctl is-active $SERVICE), рестартов: \$(systemctl show -p NRestarts --value $SERVICE), с \$(systemctl show -p ActiveEnterTimestamp --value $SERVICE)\"; \
  echo \"код сервера: \$(cat main.py commands.py core/*.py adapters/aave_v3/*.py triggers/chainlink_ocr/*.py networks/gnosis/network.toml | sha1sum | cut -c1-12) (локально $LOCAL); \$(cat .DEPLOYED_FROM 2>/dev/null)\"; \
  echo \"Traceback за 24ч: \$(journalctl -u $SERVICE --since '-24h' --no-pager | grep -c Traceback)\"; \
  [ -f data/STOP ] && echo '⏸ data/STOP лежит'; \
  echo \"память: \$(systemctl show -p MemoryCurrent --value $SERVICE | awk '{printf \"%.0f МБ\", \$1/1048576}')\"; \
  grep -E '\"k\":\"(start|heartbeat|watchdog)\"' data/journal.jsonl | tail -3 | cut -c1-400; \
  journalctl -u $SERVICE -n 8 --no-pager -o cat"
