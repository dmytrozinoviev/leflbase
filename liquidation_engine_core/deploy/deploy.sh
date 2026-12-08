#!/usr/bin/env bash
# deploy.sh — единственный способ выкатить ядро lec на Hetzner pylnist (S6, 16.10.2026; по образцу v3 deploy.sh).
#
#   bash deploy/deploy.sh                       сухой прогон: что поедет (rsync -n), тесты не гоняются
#   bash deploy/deploy.sh --go                  pytest локально → rsync → pytest на сервере → смоук → рестарт сервиса
#   bash deploy/deploy.sh --go --install        + установить / обновить юнит systemd (первый раз)
#   bash deploy/deploy.sh --go --tag S6         + git-тег lec-YYYY-MM-DD-S6 (откат: git checkout тег → --go)
#
# Exclude — только то, что на сервере авторитетнее локального: .env* (ключ оператора, TG), data/ (книга, журнал,
# STOP), logs/, venv/. 🔴 Без --delete: на сервере есть лишнее (.pytest_cache, старые логи) — деплой ничего не удаляет.
set -euo pipefail
readonly SRC="$(cd "$(dirname "$0")/.." && pwd)"
readonly HOST="pylnist"
readonly DEST="/opt/lec/"
readonly SERVICE="lec-gnosis"
readonly EXCLUDES=('.env*' 'data/' 'logs/' 'venv/' '__pycache__/' '*.pyc' '.pytest_cache/' '.DS_Store'
                   'contracts/out_forge/' 'contracts/cache_forge/' 'contracts/lib/' 'contracts/foundry/cache/')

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
echo "== lec deploy: $SRC → $HOST:$DEST  (HEAD $HEAD, незакоммиченных файлов $DIRTY)"

if [ $GO -eq 0 ]; then
  rsync -azn -i "${EX[@]}" ./ "$HOST:$DEST" | grep -v '^\.d' || true
  echo "== сухой прогон. --go — выкатить"
  exit 0
fi

echo "== pytest локально"
venv/bin/python -m pytest -q tests 2>&1 | tail -2
rsync -az -i "${EX[@]}" ./ "$HOST:$DEST" | grep -v '^\.d' || true
ssh "$HOST" "echo '$HEAD dirty=$DIRTY $(date -u +%FT%TZ)' > ${DEST}.DEPLOYED_FROM"
echo "== сервер: зависимости, pytest, смоук"
ssh "$HOST" "cd $DEST && ~/.local/bin/uv pip install -q --python venv/bin/python -r requirements.txt || true; \
  venv/bin/python -m pytest -q tests 2>&1 | tail -2 && venv/bin/python -m core.smoke --network gnosis --no-tg 2>&1 | tail -3"
if [ $INSTALL -eq 1 ]; then
  scp deploy/$SERVICE.service "$HOST:/tmp/$SERVICE.service"
  ssh "$HOST" "sudo install -m 644 /tmp/$SERVICE.service /etc/systemd/system/$SERVICE.service && sudo systemctl daemon-reload && sudo systemctl enable $SERVICE"
fi
ssh "$HOST" "sudo systemctl restart $SERVICE && sleep 8 && systemctl is-active $SERVICE"
if [ -n "$TAG" ]; then
  T="lec-$(date -u +%F)-$TAG"; git tag -f "$T" HEAD && echo "== тег $T"
fi
echo "== готово; проверка: bash deploy/healthcheck.sh"
