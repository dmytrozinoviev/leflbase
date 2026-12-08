#!/usr/bin/env bash
# MW-R (12.10.2026): пакет пробников доп-ресёрча Moonwell на Hetzner (~/research/ms/mw), только чтение, без ключей.
# Ждёт окончания mw_logs (DONE в последнем ~/research/runs/mw_logs_*), затем три ветки:
#   A (eth_call, главное первым): R1 кэш → R6 свопы
#   B (Tenderly + eth_call):      mw_logs_aggs (история агрегаторов + AnswerUpdated прежних) → R2 правило N* → R3 гонка
#                                 → R5 платный путь (ждёт якоря R1)
#   C (Tenderly, часы):           после mw_logs_aggs — R4 книга заёмщиков с деплоя → R5 --neighbors (добивание)
# Каждый шаг — через ../run_probe.sh: ~/research/runs/<имя>_<UTC>/report.txt + TG по завершении.
#   запуск:  setsid nohup bash mw_r_pack.sh </dev/null >mw_r_pack.log 2>&1 &
# Не править этот файл, пока пакет идёт (bash дочитывает скрипт с диска): pgrep -af mw_r_pack пусто.
set -u
cd "$HOME/research/ms/mw" || exit 1
export PROBE_CWD=$HOME/research/ms/mw
PY=/home/ubuntu/research/venv/bin/python
RUN=../run_probe.sh
R=$HOME/research/runs
L=$(ls -d "$R"/mw_logs_* | tail -1)
echo "$(date -u +%T) жду $L/DONE"
until [ -f "$L/DONE" ]; do sleep 30; done
grep -q "rc=0" "$L/DONE" || { echo "mw_logs упал — пакет не запускаю"; exit 1; }
wait_done() { until ls "$R"/$1_*/DONE >/dev/null 2>&1; do sleep 60; done; }

(
  bash $RUN mw_r1_cash $PY mw_r1_cash.py
  bash $RUN mw_r6_routes $PY mw_r6_routes.py
  echo "$(date -u +%T) ветка A готова"
) &
(
  bash $RUN mw_logs_aggs $PY mw_logs_aggs.py
  bash $RUN mw_r2_nstar $PY mw_r2_nstar.py 40
  bash $RUN mw_r3_race $PY mw_r3_race.py
  wait_done mw_r1_cash
  bash $RUN mw_r5_paid $PY mw_r5_paid.py
  echo "$(date -u +%T) ветка B готова"
) &
(
  wait_done mw_logs_aggs
  bash $RUN mw_r4_book $PY mw_r4_book.py
  wait_done mw_r1_cash
  bash $RUN mw_r5_neighbors $PY mw_r5_paid.py --neighbors
  echo "$(date -u +%T) ветка C готова"
) &
wait
echo "$(date -u +%T) пакет MW-R готов"
