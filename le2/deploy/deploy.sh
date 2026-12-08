#!/usr/bin/env bash
# deploy.sh — единственный способ выкатить le2 (по образцу lec deploy.sh; урок 25).
#
#   LE2_HOST=<ssh-хост> bash deploy/deploy.sh                 сухой прогон: что поедет (rsync -n), ничего не меняет
#   LE2_HOST=<ssh-хост> bash deploy/deploy.sh --go            pytest локально → rsync → venv+pytest+смоук на сервере
#                                                             → рестарт сервиса
#   … --go --install                                          + установить юнит systemd (первый раз)
#   … --go --tag P1                                           + git-тег le2-ГГГГ-ММ-ДД-P1 (откат: checkout тега → --go)
#
# 🔴 Без --delete (rsync --delete сносил серверные backups/ и data/). Exclude — то, что на сервере авторитетнее:
# .env* (ключи), data/ (журнал, STOP), logs/, .venv/. Код едет только из чистого дерева git (незакоммиченное — отказ).
# В пролив — никаких рестартов: решает человек, скрипт не проверяет рынок.
set -euo pipefail
readonly SRC="$(cd "$(dirname "$0")/.." && pwd)"
readonly HOST="${LE2_HOST:?LE2_HOST — ssh-хост сервера}"
readonly DEST="/opt/le2/"
readonly SERVICE="le2-base"
readonly EXCLUDES=('.env*' 'data/' 'logs/' '.venv/' '__pycache__/' '*.pyc' '.pytest_cache/' '.DS_Store')

GO=0; INSTALL=0; TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --install) INSTALL=1 ;;
    --tag) TAG=${2:?--tag нужно имя}; shift ;;
    *) echo "неизвестный аргумент: $1"; exit 1 ;;
  esac
  shift
done
EX=(); for e in "${EXCLUDES[@]}"; do EX+=(--exclude "$e"); done
cd "$SRC"
HEAD=$(git rev-parse --short HEAD); DIRTY=$(git status --porcelain -- . | wc -l | tr -d ' ')
echo "== le2 deploy: $SRC → $HOST:$DEST  (HEAD $HEAD, незакоммиченных файлов $DIRTY)"

if [ $GO -eq 0 ]; then
  rsync -azn -i "${EX[@]}" ./ "$HOST:$DEST" | grep -v '^\.d' || true
  echo "== сухой прогон. --go — выкатить"
  exit 0
fi
if [ "$DIRTY" != "0" ]; then echo "== отказ: есть незакоммиченные файлы в le2/"; exit 1; fi

echo "== pytest локально"
.venv/bin/python -m pytest -q 2>&1 | tail -2
rsync -az -i "${EX[@]}" ./ "$HOST:$DEST" | grep -v '^\.d' || true
ssh "$HOST" "echo '$HEAD $(date -u +%FT%TZ)' > ${DEST}.DEPLOYED_FROM"
echo "== сервер: venv, зависимости, pytest, смоук"
ssh "$HOST" "cd $DEST && { [ -x .venv/bin/python ] || python3.12 -m venv .venv; } && \
  .venv/bin/pip install -q -r requirements.lock.txt && .venv/bin/python -m pytest -q 2>&1 | tail -2 && \
  .venv/bin/python main.py --smoke 2>&1 | tail -5"
if [ $INSTALL -eq 1 ]; then
  scp deploy/$SERVICE.service "$HOST:/tmp/$SERVICE.service"
  ssh "$HOST" "sudo install -m 644 /tmp/$SERVICE.service /etc/systemd/system/$SERVICE.service && sudo systemctl daemon-reload && sudo systemctl enable $SERVICE"
fi
ssh "$HOST" "sudo systemctl restart $SERVICE && sleep 8 && systemctl is-active $SERVICE"
if [ -n "$TAG" ]; then
  T="le2-$(date -u +%F)-$TAG"; git tag -f "$T" HEAD && echo "== тег $T"
fi
echo "== готово"
