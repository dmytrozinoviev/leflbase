#!/usr/bin/env bash
# MW-R4 перезапуск (12.10.2026): ветка C пакета mw_r_pack.sh на быстром скане логов (mw_common.get_logs: ровный темп
# 0.3 с на узел Tenderly, 429 → пауза 1–3 с; 6 потоков; было 0.5 окна/с из-за 30-секундного выключения узла в Chain.rpc).
# Скан продолжает чекпоинт mw_r4_borrow_logs.jsonl.gz.part. R4 книга → R5 --neighbors (добивание).
#   запуск:  setsid nohup bash mw_r4b_pack.sh </dev/null >mw_r4b_pack.log 2>&1 &
# Не править этот файл, пока он идёт.
set -u
cd "$HOME/research/ms/mw" || exit 1
export PROBE_CWD=$HOME/research/ms/mw
PY=/home/ubuntu/research/venv/bin/python
RUN=../run_probe.sh
echo "$(date -u +%T) R4 (быстрый скан)"
bash $RUN mw_r4_book $PY mw_r4_book.py
ls -d "$HOME"/research/runs/mw_r4_book_*/ | tail -1 | xargs -I{} grep -q "rc=0" {}DONE || { echo "$(date -u +%T) R4 упал — добивание не запускаю"; exit 1; }
bash $RUN mw_r5_neighbors $PY mw_r5_paid.py --neighbors
echo "$(date -u +%T) ветка C готова"
