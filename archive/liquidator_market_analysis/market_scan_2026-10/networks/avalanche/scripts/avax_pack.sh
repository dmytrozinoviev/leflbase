#!/usr/bin/env bash
# Пакет Avalanche (09.10): A4 книга → A3 триггер последовательно (Tenderly-гейтвей режет параллельные пробы — 429).
# Каждый шаг — свой каталог runs/ и своё TG-сообщение (run_probe.sh). Запуск: setsid bash avax_pack.sh &
cd "$HOME/research/ms/avalanche" || exit 1
PY=/home/ubuntu/research/venv/bin/python
export PROBE_CWD=$HOME/research/ms/avalanche
bash ../run_probe.sh avax_a4b $PY a4_book.py --chains ../chains.json --a1 a1_census.json --users-cache a4_users.json --out @DIR@/a4_book.json.gz
bash ../run_probe.sh avax_a3c $PY a3_trigger.py --chains ../chains.json --events ../out/43114.json.gz --bonus ../out/bonus.json --feeds a3_feeds.json --upd-cache a3_upd.json.gz --out @DIR@/a3_trigger.json.gz --min 100
