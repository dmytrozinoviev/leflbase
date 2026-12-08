#!/usr/bin/env bash
# N0 (ИТОГ §0.4): Flare + Monad — где производители блоков. Hetzner ~/research/ms, раннер + TG на каждую пробу.
#   nohup bash ms_n0_pack.sh > ~/research/n0_pack.log 2>&1 &
set -u
cd "$HOME/research/ms" || exit 1
PY=$HOME/research/venv/bin/python
D=$HOME/research/ms/n0; mkdir -p "$D"
RUN="bash $HOME/research/bin/run_probe.sh"
$RUN n0_flare $PY $HOME/research/ms/ms_n0_flare.py --rounds 6 --json $D/n0_flare.json.gz
$RUN n0_monad $PY $HOME/research/ms/ms_n0_monad.py --data $D/monad_data --hours 24 --step 80 --json $D/n0_monad.json.gz
