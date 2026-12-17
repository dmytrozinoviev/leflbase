#!/usr/bin/env bash
# deploy.sh — единственный способ выкатить le2 (по образцу lec deploy.sh; урок 25).
#
#   LE2_HOST=<ssh-хост> bash deploy/deploy.sh                 сухой прогон: что поедет (rsync -n), ничего не меняет
#   LE2_HOST=<ssh-хост> bash deploy/deploy.sh --go            pytest локально → rsync → venv+pytest+смоук на сервере
#                                                             → рестарт сервиса
#   … --go --install                                          + установить юнит наблюдателя le2-base (первый раз)
#   … --go --install-morpho                                   + установить и запустить юнит движка le2-morpho
#                                                             (только с согласия владельца: горячий процесс, ключи)
#   … --go --tag P1                                           + git-тег le2-ГГГГ-ММ-ДД-P1 (откат: checkout тега → --go)
#
# Процессы (разрезка 3а 16.12): le2-base — наблюдатель (рестарт всегда); le2-morpho — движок Morpho (рестарт, только
# если он уже запущен на сервере). Смоук — обоих; при запущенном le2-morpho его смоук (LOCK занят) заменён рестартом с
# проверкой «посев прошёл (запись books), тот же InvocationID, active» — сломанный новый код движка встанет без отката.
#
# 🔴 Без --delete (rsync --delete сносил серверные backups/ и data/). Exclude — то, что на сервере авторитетнее:
# .env* (ключи), data/ (журнал, STOP), logs/, .venv/. Код едет только из чистого дерева git (незакоммиченное — отказ).
# В пролив — никаких рестартов: решает человек, скрипт не проверяет рынок.
set -euo pipefail
readonly SRC="$(cd "$(dirname "$0")/.." && pwd)"
readonly HOST="${LE2_HOST:?LE2_HOST — ssh-хост сервера}"
readonly DEST="/opt/le2/"
readonly SERVICE="le2-base"
readonly ENGINE="le2-morpho"
readonly EXCLUDES=('.env*' 'data/' 'logs/' '.venv/' '__pycache__/' '*.pyc' '.pytest_cache/' '.DS_Store'
                   'contracts/out/' 'contracts/cache/')

GO=0; INSTALL=0; INSTALL_ENGINE=0; TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --install) INSTALL=1 ;;
    --install-morpho) INSTALL_ENGINE=1 ;;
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
# смоук движка берёт data/morpho/LOCK — при запущенном le2-morpho он откажет (17.12): тогда смоук движка — его рестарт
# ниже с проверкой «жив и без новых перезапусков»
ACT0=$(ssh "$HOST" "systemctl is-active $ENGINE || true")
ESMOKE=".venv/bin/python main.py --engine morpho --smoke 2>&1 | tail -5"
[ "$ACT0" = "active" ] && ESMOKE="echo '== смоук движка пропущен: $ENGINE запущен (LOCK занят) — проверка после рестарта'"
ssh "$HOST" "set -o pipefail; cd $DEST && { [ -x .venv/bin/python ] || python3.12 -m venv .venv; } && \
  .venv/bin/pip install -q -r requirements.lock.txt && .venv/bin/python -m pytest -q 2>&1 | tail -2 && \
  .venv/bin/python main.py --smoke 2>&1 | tail -5 && $ESMOKE"
if [ $INSTALL -eq 1 ]; then
  scp deploy/$SERVICE.service "$HOST:/tmp/$SERVICE.service"
  ssh "$HOST" "sudo install -m 644 /tmp/$SERVICE.service /etc/systemd/system/$SERVICE.service && sudo systemctl daemon-reload && sudo systemctl enable $SERVICE"
fi
if [ $INSTALL_ENGINE -eq 1 ]; then
  scp deploy/$ENGINE.service "$HOST:/tmp/$ENGINE.service"
  ssh "$HOST" "sudo install -m 644 /tmp/$ENGINE.service /etc/systemd/system/$ENGINE.service && sudo systemctl daemon-reload && sudo systemctl enable $ENGINE"
fi
ssh "$HOST" "sudo systemctl restart $SERVICE && sleep 8 && systemctl is-active $SERVICE"
ACT=$(ssh "$HOST" "systemctl is-active $ENGINE || true")    # сбой ssh → set -e останавливает скрипт
if [ $INSTALL_ENGINE -eq 1 ] || [ "$ACT" = "active" ]; then
  # смоук движка — его рестарт: ждём запись `books` (посев закончен, дальше стартуют поток и задачи) новее рестарта, ещё
  # 15 с — и тот же InvocationID (не перезапускался) и active; таймаут посева 600 с (холодный посев 17.12 — 5 мин)
  ssh "$HOST" "T0=\$(date +%s); sudo systemctl restart $ENGINE || { echo '== рестарт $ENGINE не прошёл'; exit 1; }
    INV=\$(systemctl show $ENGINE -p InvocationID --value); OK=0
    for i in \$(seq 120); do sleep 5
      [ \"\$(systemctl show $ENGINE -p InvocationID --value)\" = \"\$INV\" ] || break
      TB=\$(cat $DEST/data/morpho/journal/journal-*.jsonl 2>/dev/null | grep '\"k\":\"books\"' | tail -n 1 | grep -o '^{\"t\":[0-9]*' | grep -o '[0-9]*\$')
      if [ -n \"\$TB\" ] && [ \"\$TB\" -ge \"\$T0\" ]; then OK=1; break; fi
    done
    sleep 15
    if [ \$OK = 1 ] && [ \"\$(systemctl show $ENGINE -p InvocationID --value)\" = \"\$INV\" ] && systemctl is-active $ENGINE; then
      echo \"== $ENGINE: посев за \$(( \$(date +%s) - T0 - 15 )) с, не перезапускался\"
    else echo '== $ENGINE: нет посева за 600 с или перезапуск — смотреть journalctl -u $ENGINE и data/morpho/journal'; exit 1; fi"
else
  echo "== $ENGINE не запущен — не трогаю (запуск — --install-morpho, с согласия владельца)"
fi
if [ -n "$TAG" ]; then
  T="le2-$(date -u +%F)-$TAG"; git tag -f "$T" HEAD && echo "== тег $T"
fi
echo "== готово"
