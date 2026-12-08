#!/usr/bin/env bash
# MW-R3b (12.10.2026): разбор записи флешблоков — промежуточный после суток записи, итоговый после конца регистратора.
#   запуск: setsid nohup bash mw_r3b_pack.sh </dev/null >mw_r3b_pack.log 2>&1 &
# Не править этот файл, пока он идёт (bash дочитывает скрипт с диска).
set -u
cd "$HOME/research/ms/mw" || exit 1
export PROBE_CWD=$HOME/research/ms/mw
PY=/home/ubuntu/research/venv/bin/python
R=$HOME/research/runs
until [ "$(wc -l < mw_fb.jsonl)" -ge 43200 ]; do sleep 600; done
echo "$(date -u +%T) сутки записи — промежуточный разбор"
bash ../run_probe.sh mw_r3b_fb_day1 $PY mw_r3b_fb.py mw_fb.jsonl
until ls "$R"/mw_fb_rec_*/DONE >/dev/null 2>&1; do sleep 600; done
echo "$(date -u +%T) регистратор закончил — итоговый разбор"
bash ../run_probe.sh mw_r3b_fb_final $PY mw_r3b_fb.py mw_fb.jsonl
echo "$(date -u +%T) R3b готов"
